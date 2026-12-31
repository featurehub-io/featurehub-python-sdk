from typing import Dict, Optional
from typing import List

import sseclient
import urllib3
import json
import threading
import logging
import sys
import time

from featurehub_sdk.client_context import InternalFeatureRepository
from featurehub_sdk.edge_service import EdgeService, PROTOCOL_SDK_VERSION, _edge_url, _env_number, _env_seconds, \
    _error_kind, _error_trace, _loggable_url, _no_retries, _pool_manager, _request, _request_headers, \
    _without_secrets
from featurehub_sdk.featurehub_repository import _mark_current_stale, _notify_current
from featurehub_sdk.version import sdk_version

log = logging.getLogger('featurehub_sdk')

# no wait before reconnecting is shorter than this, whatever is configured, so there is never a tight reconnect loop
_MIN_RECONNECT_DELAY = 0.1

# events that show the stream works, so the reconnect delay goes back to the initial one. bye is one: Edge sends it when
# it closes a connection itself, including a quiet one that delivered nothing else (Last-Event-ID was current)
_CONNECTION_WORKS_EVENTS = ('ack', 'features', 'feature', 'delete_feature', 'deleteFeature', 'config', 'bye')

# events that carry features, and what their data must be
_FEATURE_EVENTS = {'features': list, 'feature': dict, 'delete_feature': dict, 'deleteFeature': dict}

# Edge may hold a connection open, sending nothing, for up to this long before its bye
_QUIET_CONNECTION = 5 * 60.0

# sseclient logs the events it reads, with their data. this logs nothing
_SILENT = logging.Logger('featurehub_sdk.sseclient', logging.CRITICAL + 1)

# after this many short connections in a row, warn that something in front of Edge is ending its streams early
_SHORT_CONNECTION_WARNING = 3


# a stream that isn't sent in chunks (by an HTTP/1.0 proxy, say), as it arrives: urllib3 would wait for 64KB of it
class _Unchunked:
    def __init__(self, response: urllib3.BaseHTTPResponse):
        self._response = response

    def __iter__(self):
        while data := self._response.read1(65536):
            yield data

    def close(self):
        self._response.close()


class _StreamingThread(threading.Thread):
    _cancel: bool
    _http: urllib3.PoolManager
    _client: Optional[sseclient.SSEClient] = None
    _response: Optional[urllib3.BaseHTTPResponse] = None
    _repository: InternalFeatureRepository
    _stopped: bool
    _failed: bool
    _url: str
    _wakeup: threading.Event
    _initial_retry_delay: float
    _max_retry_delay: float
    _backoff_multiplier: float
    _timeout: urllib3.Timeout
    _headers: Dict[str, str]

    # delay (in seconds) before reconnecting after a failure, multiplied on each consecutive failure up to the max.
    # overridden by FEATUREHUB_SSE_INITIAL_RETRY_DELAY, FEATUREHUB_SSE_BACKOFF_MULTIPLIER and
    # FEATUREHUB_SSE_MAX_RETRY_DELAY. after a response with a status that is retried (a 5xx, 1xx or 3xx: FeatureHub, or
    # something in front of it, is failing) the delay starts at STATUS_RETRY_DELAY instead, overridden by
    # FEATUREHUB_SSE_STATUS_RETRY_DELAY, so a failing server isn't hammered
    INITIAL_RETRY_DELAY = 1.0
    STATUS_RETRY_DELAY = 10.0
    BACKOFF_MULTIPLIER = 2.0
    MAX_RETRY_DELAY = 30.0
    # how long (in seconds) to wait to connect, and for the next data on an open stream, before reconnecting - so a
    # dropped or half-open connection doesn't block forever. overridden by FEATUREHUB_SSE_CONNECT_TIMEOUT and
    # FEATUREHUB_SSE_READ_TIMEOUT. the read timeout must be longer than the server keeps a quiet stream open
    CONNECT_TIMEOUT = 12.0
    READ_TIMEOUT = 6 * 60.0
    # a connection that ends sooner than this after it opened, with a bye or without, did not come from Edge working
    # normally (e.g. a cache replaying a closed stream), so it is a failure and earns no reset. only tests change it
    SHORT_CONNECTION_THRESHOLD = 10.0

    def __init__(self, edge_url: str, api_keys: List[str],
                 repository: InternalFeatureRepository,
                 headers: Optional[Dict[str, str]] = None):
        super().__init__(daemon=True, name="streaming-featurehub")
        # contextSha is always 0: only client evaluated keys stream, and they send no context
        self._url = _edge_url(edge_url, f"/{api_keys[0]}",
                              [('contextSha', '0'), ('sdk_version', PROTOCOL_SDK_VERSION)])
        self._repository = repository
        self._headers = dict(headers) if headers else {}
        self._cancel = False
        # the edge service it is for, which may have been replaced before it is closed
        self._edge: Optional[EdgeService] = None
        self._stopped = False
        self._failed = False
        self._wakeup = threading.Event()
        self._initial_retry_delay = max(_env_seconds('FEATUREHUB_SSE_INITIAL_RETRY_DELAY',
                                                     self.INITIAL_RETRY_DELAY), _MIN_RECONNECT_DELAY)
        self._max_retry_delay = max(_env_seconds('FEATUREHUB_SSE_MAX_RETRY_DELAY', self.MAX_RETRY_DELAY),
                                    self._initial_retry_delay)
        self._status_retry_delay = max(_env_seconds('FEATUREHUB_SSE_STATUS_RETRY_DELAY', self.STATUS_RETRY_DELAY),
                                       _MIN_RECONNECT_DELAY)
        self._backoff_multiplier = _env_number('FEATUREHUB_SSE_BACKOFF_MULTIPLIER', self.BACKOFF_MULTIPLIER)
        if self._backoff_multiplier < 1:  # it must back off, so the delay never shrinks
            log.warning("ignoring FEATUREHUB_SSE_BACKOFF_MULTIPLIER below 1, using %s", self.BACKOFF_MULTIPLIER)
            self._backoff_multiplier = self.BACKOFF_MULTIPLIER
        read_timeout = _env_seconds('FEATUREHUB_SSE_READ_TIMEOUT', self.READ_TIMEOUT)
        if read_timeout <= _QUIET_CONNECTION:
            log.warning("FEATUREHUB_SSE_READ_TIMEOUT should be more than 5 minutes: FeatureHub may send nothing for that "
                        "long, and every quiet connection would end as a failure")
        self._timeout = urllib3.Timeout(connect=_env_seconds('FEATUREHUB_SSE_CONNECT_TIMEOUT', self.CONNECT_TIMEOUT),
                                        read=read_timeout)
        self._clock = time.monotonic
        self._short_connections = 0
        self._http = _pool_manager(retries=_no_retries())

    # the wait before the next attempt, after `failures` consecutive failed ones (1 after a connection that worked):
    # the base delay grown by the multiplier for each failure after the first, up to the maximum
    def _retry_delay(self, failures: int, base: float) -> float:
        try:
            delay = base * (self._backoff_multiplier ** max(failures - 1, 0))
        except OverflowError:  # a very long outage: far past the maximum
            delay = self._max_retry_delay
        return max(min(delay, self._max_retry_delay), _MIN_RECONNECT_DELAY)

    def run(self):
        last_event_id = None
        # a change was lost, so no id is kept until a full set has been applied: the next connection must get everything
        lost_change = False
        failures = 0  # consecutive failed attempts
        status_failure = False  # the last failure was a status that is retried (a 5xx, 1xx or 3xx)
        while not self._cancel and not self._stopped and not self._failed:
            resp = None
            opened = False  # the event stream opened
            reset_earned = False
            retried_status = False
            # short connections are timed from when the request is sent, not when its response arrives, so a slow
            # server or proxy doesn't make a long connection look short
            requested = self._clock()
            try:
                log.debug("featurehub starting a stream from %s", _loggable_url(self._url))
                sdk_headers = {'Accept': 'text/event-stream', 'X-SDK': 'Python', 'X-SDK-Version': sdk_version}
                if last_event_id:
                    sdk_headers['Last-Event-ID'] = last_event_id
                headers = _request_headers(self._headers, sdk_headers)
                resp = _request(self._http, 'GET', self._url, headers=headers, timeout=self._timeout)
                if self._cancel:  # closed while connecting, before there was a client for close() to close
                    break
                if 400 <= resp.status < 500:
                    # the key or environment is rejected (any 4xx, 429 included), so stop for good
                    log.error("featurehub rejected the API key with status %s, stopped streaming", resp.status)
                    self._fail()
                elif resp.status != 200:
                    # a 5xx, or a 1xx or 3xx (not a valid response to an SSE request) is temporary
                    log.error("featurehub returned unexpected status %s", resp.status)
                    retried_status = True
                elif not self._is_event_stream(resp):
                    # e.g. an HTML page from a gateway, proxy or captive portal: a failed connection, not a stream
                    log.error("featurehub returned something other than an event stream")
                else:
                    opened = True
                    self._response = resp
                    self._client = sseclient.SSEClient(resp if resp.chunked else _Unchunked(resp))
                    self._client._logger = _SILENT
                    if self._cancel:  # closed before there was a client for close() to close
                        break
                    for event in self._client.events():
                        if self._cancel or self._stopped or self._failed:  # no events once closed or stopped
                            break
                        # only a stream that delivers FeatureHub events counts as recovered - a server or proxy that
                        # accepts and drops the connection without them keeps backing off. the reset is only made
                        # if the connection turns out not to be short
                        if event.event in _CONNECTION_WORKS_EVENTS:
                            reset_earned = True
                        # sseclient creates a fresh Event per message with id=None unless the message
                        # carries an id: field, but per the SSE spec the last event id persists until
                        # the server sends a new one (an empty id resets it)
                        if event.id is not None and not lost_change:
                            last_event_id = event.id
                        log.debug("received a featurehub event, %s bytes", len(event.data or ''))

                        try:
                            if event.event == 'config':
                                self._process_config(event.data)
                            elif event.event == 'failure':
                                log.error("featurehub reported a failure, stopped streaming")
                                self._fail()
                            elif event.event not in ('ack', 'error'):
                                _notify_current(self._repository, self._is_closed, event.event,
                                                self._check_data(event.event, event.data))
                                if event.event == 'features' and lost_change:
                                    lost_change = False
                                    last_event_id = event.id
                        except Exception as err:
                            # a bad event or a failing repository listener shouldn't drop the stream
                            if event.event in _FEATURE_EVENTS:
                                lost_change = True
                                last_event_id = None
                            log.error("failed to process a featurehub event: %s", _error_trace(err))

                        if self._cancel or self._stopped or self._failed:
                            break
                    log.debug("featurehub stream ended")
            except (ValueError, urllib3.exceptions.HTTPError) as err:
                # HTTPError is the base of all urllib3 errors, including failing to connect at all
                if not self._cancel:  # close() interrupting the stream is expected
                    log.error("failed to communicate with featurehub: %s", _error_kind(err))
            except Exception as err:
                # anything else must not kill the thread, or updates would stop for good
                if not self._cancel:
                    log.error("unexpected failure streaming from featurehub: %s", _error_trace(err))
            finally:
                self._client = self._response = None  # so close() can't close a stream from an earlier connection
                # with preload_content=False the connection only goes back to the pool once released. it is closed
                # first, as a stream that was cancelled or failed may still have unread data on it
                if resp is not None:
                    resp.close()
                    resp.release_conn()

            # however the stream ended (bye, the server closing it, an error), the reset its events earned is made only
            # if it was not a short connection
            if opened and self._connection_ended(requested) and reset_earned:
                # the count starts again, this connection's end being the first attempt: the client reconnects after
                # the first-attempt delay
                failures = 1
                status_failure = False
            else:
                failures += 1
                status_failure = retried_status

            if self._cancel or self._stopped or self._failed:
                break

            # the connection was lost and is being re-established: the features held are still the latest known
            try:
                self._repository.notify("bye", None)
            except Exception as err:
                log.error("failed to notify featurehub repository of the lost connection: %s", _error_trace(err))

            # always wait before reconnecting so an unreachable server isn't hammered, waking early if cancelled
            retry_delay = self._retry_delay(failures,
                                            self._status_retry_delay if status_failure else self._initial_retry_delay)
            log.debug("featurehub reconnecting in %ss", retry_delay)
            self._wakeup.wait(retry_delay)

    # whether a connection whose request was sent at `requested` lasted long enough to earn the reset its events asked
    # for. a short one is a failure whatever it delivered (a cache in front of Edge replaying a closed stream,
    # typically), and after a few in a row that is logged once, until a connection lasts past the threshold
    def _connection_ended(self, requested: float) -> bool:
        if self._clock() - requested >= self.SHORT_CONNECTION_THRESHOLD:
            self._short_connections = 0
            return True
        self._short_connections += 1
        if self._short_connections == _SHORT_CONNECTION_WARNING:
            log.warning("featurehub event streams keep ending within %ss of opening: something in front of FeatureHub "
                        "(a CDN, cache or proxy) is ending them early. SSE responses must not be cached",
                        self.SHORT_CONNECTION_THRESHOLD)
        return False

    # a permanent failure: the repository is told, and nothing reconnects
    def _fail(self):
        self._failed = True
        _notify_current(self._repository, self._is_closed, "failed")

    # nothing it still brings is used once it is closed, as another connection may have replaced it
    def _is_closed(self) -> bool:
        return self._cancel or (self._edge is not None and self._edge._replaced)

    # a 200 with no Content-Type is the stream; only one with another type (an HTML page from a gateway, say) is not
    @staticmethod
    def _is_event_stream(resp) -> bool:
        content_type = (resp.headers.get('content-type') or '').split(';')[0].strip().lower()
        return content_type in ('', 'text/event-stream')

    def _process_config(self, data):
        try:
            payload = json.loads(data)
        except (TypeError, ValueError):
            return  # a config that isn't a JSON object is not a stale signal: it is ignored
        # the edge.stale key alone means stale, whatever its value
        if isinstance(payload, dict) and 'edge.stale' in payload:
            log.warning("environment is stale, stopped requesting updates")
            self._stopped = True
            _mark_current_stale(self._repository, self._is_closed)

    # raises ValueError if the event should have features and they can't be read
    def _check_data(self, event, data):
        expected = _FEATURE_EVENTS.get(event)
        if expected is not None:
            features = json.loads(data)
            if not isinstance(features, expected):
                raise ValueError(f"not a JSON {'array' if expected is list else 'object'}")
            return features
        if data and (data.startswith('{') or data.startswith('[')):
            return json.loads(data)

        return data

    @property
    def stopped(self):
        return self._stopped

    # stopped for good by a rejected key (any 4xx) or a failure event from FeatureHub
    @property
    def failed(self):
        return self._failed

    @property
    def invalid_key(self):
        return self._failed

    @property
    def cancelled(self):
        return self._cancel

    def cancel(self):
        self._cancel = True
        self._wakeup.set()

    def close(self):
        self._cancel = True
        self._wakeup.set()
        # read once, as the streaming thread clears them when a connection ends
        client, response = self._client, self._response
        if response is not None:
            try:
                # wakes the streaming thread, which then closes the connection. closing it here would wait for the read
                # in progress, and a quiet stream may have nothing to read for minutes
                response.shutdown()
                return
            except Exception:  # it has just ended
                log.debug("could not interrupt the featurehub stream")
        if client:
            client.close()


class StreamingEdgeClient(EdgeService):
    _client_evaluated: bool
    _streaming_thread: _StreamingThread
    _edge_url: str
    _api_keys: List[str]
    _repository: InternalFeatureRepository

    _headers: Optional[Dict[str, str]]

    # headers are extra headers sent with every connection and reconnection (e.g. for an API gateway); the SDK's own
    # headers win over any of the same name.
    # only client evaluated keys can stream: this SDK doesn't send the context over streaming, so FeatureHub would
    # evaluate a server evaluated key without it and give wrong values. use PollingEdgeService for those
    @_without_secrets
    def __init__(self, edge_url: str, api_keys: List[str],
                 repository: InternalFeatureRepository,
                 headers: Optional[Dict[str, str]] = None):
        if '*' not in api_keys[0]:
            raise ValueError("streaming is only supported for client evaluated API keys (containing '*'), "
                             "use polling for a server evaluated key")
        if len(api_keys) > 1:
            raise ValueError("streaming takes a single API key: use polling for several, as one poll fetches the "
                             "features of every key")
        self._edge_url = edge_url
        self._api_keys = api_keys
        self._repository = repository
        self._headers = headers
        self._streaming_thread = _StreamingThread(edge_url, api_keys, repository, headers)
        self._streaming_thread._edge = self
        # several threads may start it at once, and only one of them may open a stream
        self._lock = threading.Lock()

        self._client_evaluated = True

    async def poll(self):
        with self._lock:
            self._start()

    def _start_afresh(self):
        with self._lock:
            last = self._streaming_thread
            if last.ident is not None:
                last.cancel()  # its close() may be yet to come
                self._streaming_thread = _StreamingThread(self._edge_url, self._api_keys, self._repository,
                                                          self._headers)
                self._streaming_thread._edge = self
            self._replaced = False

    # must be called holding self._lock
    def _start(self):
        thread = self._streaming_thread
        # streaming stopped by a rejected key (4xx), a failure or a stale environment stays stopped
        if thread.stopped or thread.failed or self._replaced:
            return
        if thread.is_alive() and not thread.cancelled:
            return

        # a closed thread may still be shutting down, and a thread can only be started once, so use a new one
        if thread.ident is not None:
            thread = self._streaming_thread = _StreamingThread(self._edge_url, self._api_keys, self._repository,
                                                               self._headers)
            thread._edge = self
        thread.start()

    def close(self):
        with self._lock:
            thread = self._streaming_thread
        if thread.is_alive():
            thread.close()

    @property
    def _stopped_for_good(self) -> bool:
        return self._streaming_thread.stopped or self._streaming_thread.failed

    @property
    def was_started(self) -> bool:
        return self._streaming_thread.ident is not None

    def client_evaluated(self):
        return self._client_evaluated

    @property
    def stopped(self):
        return self._streaming_thread.stopped

    # not needed: only client evaluated keys stream, and they evaluate each context locally
    async def context_change(self, header: str):
        pass