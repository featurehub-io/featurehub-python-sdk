import logging
import math
import os
import re
import socket
import threading
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit, urlunsplit

import urllib3
import urllib3.connection

log = logging.getLogger('featurehub_sdk')


# the one duration grammar every SDK shares: a single number and a lowercase unit, or 0 (featurehub-protocol.yaml
# providers.environment_variables.durations). deliberately not Go's time.ParseDuration: no compound values, no signs
_DURATION = re.compile(r'0|(?P<number>[0-9]+(\.[0-9]+)?)(?P<unit>ms|s|m|h)')
_DURATION_UNITS = {'ms': 1e-3, 's': 1.0, 'm': 60.0, 'h': 3600.0}
# FEATUREHUB_SSE_BACKOFF_MULTIPLIER is a number, not a duration
_NUMBER = re.compile(r'[0-9]+(\.[0-9]+)?')

# the shortest polling interval (seconds) other than 0. only the SDK's own tests change it
MIN_POLLING_INTERVAL = 5

_TEST_POLLING_ENV = 'FEATUREHUB_TEST_POLLING'
_test_polling: Optional[bool] = None


# test mode: FEATUREHUB_TEST_POLLING=true, for test processes only (featurehub-protocol.yaml
# polling_transport.interval.test_mode), allows any polling interval above 0. read once
def test_polling() -> bool:
    global _test_polling
    if _test_polling is None:
        _test_polling = (os.environ.get(_TEST_POLLING_ENV) or '').strip().lower() == 'true'
        if _test_polling:
            log.warning("%s is on: the minimum polling interval is off. never use it in production", _TEST_POLLING_ENV)
    return _test_polling


# the smallest pollInterval from FeatureHub that is used: the minimum interval, or 1 second in test mode
def minimum_server_poll_interval() -> int:
    return 1 if test_polling() else MIN_POLLING_INTERVAL


# the protocol generation this SDK speaks to Edge (featurehub-protocol.yaml spec.sdk_version), sent as the sdk_version
# query parameter on every request. it changes only when the wire protocol changes, not with the SDK's own version
PROTOCOL_SDK_VERSION = "2"


# a duration in seconds, such as "30s", "500ms", "1.5m" or "1h" (the unit is required, except for "0"), after trimming.
# raises ValueError otherwise
def parse_duration(value: str) -> float:
    match = _DURATION.fullmatch(value.strip())
    if not match:
        raise ValueError(f"not a duration: {value!r}")
    if match.group('unit') is None:  # "0"
        return 0.0
    return float(match.group('number')) * _DURATION_UNITS[match.group('unit')]


# one attempt for each request: when to try again is the SDK's decision (the polling interval, or streaming's backoff).
# urllib3 would otherwise make 4, each with the whole timeout, and wait as long as a Retry-After says. redirects are
# still followed, up to 3
def _no_retries() -> urllib3.Retry:
    return urllib3.Retry(total=None, connect=0, read=0, status=0, other=0, redirect=3,
                         respect_retry_after_header=False)


# the deadline (time.monotonic()) of the request this thread is making in _request_within()
_request_deadline = threading.local()


# ends reading a response's headers at the request's deadline: urllib3 has no response to interrupt until they are all in
class _HeadersWithin:
    def getresponse(self):
        until = getattr(_request_deadline, 'until', None)
        sock = self.sock
        if until is None or sock is None:
            return super().getresponse()
        lock = threading.Lock()
        done = expired = False

        def expire():
            nonlocal expired
            with lock:  # never once the headers are in, as the connection may be another request's by then
                if done:
                    return
                expired = True
                try:
                    sock.shutdown(socket.SHUT_RD)
                except OSError:  # it has just been closed
                    log.debug("could not interrupt a request that took too long", exc_info=True)

        timer = threading.Timer(max(until - time.monotonic(), 0), expire)
        timer.daemon = True
        timer.start()
        try:
            resp = super().getresponse()
        except Exception as err:
            if expired:
                raise TimeoutError("the response's headers took too long") from err
            raise
        finally:
            with lock:
                done = True
            timer.cancel()
        if expired:  # headers that were cut short look like ones that ended
            resp.close()
            raise TimeoutError("the response's headers took too long")
        return resp


class _HTTPConnection(_HeadersWithin, urllib3.connection.HTTPConnection):
    pass


class _HTTPSConnection(_HeadersWithin, urllib3.connection.HTTPSConnection):
    pass


class _HTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


# the pool to give _request_within()
def _pool_manager(**kwargs) -> urllib3.PoolManager:
    http = urllib3.PoolManager(**kwargs)
    http.pool_classes_by_scheme = {'http': _HTTPConnectionPool, 'https': _HTTPSConnectionPool}
    return http


# one request, with its whole response read, in at most `timeout` seconds from when it is sent. urllib3's own timeout is
# only for each read, so a response that keeps sending a little would never end. http is from _pool_manager()
def _request_within(http: urllib3.PoolManager, timeout: float, *args, **kwargs) -> urllib3.BaseHTTPResponse:
    until = _request_deadline.until = time.monotonic() + timeout
    try:
        resp = http.request(*args, preload_content=False, timeout=timeout, **kwargs)
    finally:
        _request_deadline.until = None
    expired = threading.Event()

    def expire():
        expired.set()
        try:
            resp.shutdown()  # ends the read in progress
        except Exception:  # it has just finished
            log.debug("could not interrupt a request that took too long", exc_info=True)

    timer = threading.Timer(max(until - time.monotonic(), 0), expire)
    timer.daemon = True
    try:
        timer.start()
        resp.data  # reads it, and keeps it
    except Exception:
        resp.close()
        if not expired.is_set():
            raise
    finally:
        timer.cancel()
    if expired.is_set():
        resp.close()
        raise urllib3.exceptions.TimeoutError(f"no complete response within {timeout}s")
    return resp


# reads a positive duration (parse_duration) from an environment variable, in seconds, falling back to the default if
# unset or invalid. capped at the longest timeout threading accepts, as waiting for longer raises OverflowError
def _env_seconds(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        seconds = parse_duration(value)
        if seconds > 0 and math.isfinite(seconds):
            return min(seconds, threading.TIMEOUT_MAX)
    except ValueError:
        pass
    log.warning("ignoring invalid %s=%r, using %ss", name, value, default)
    return default


# reads a positive number (not a duration) from an environment variable, falling back to the default if unset or invalid
def _env_number(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    if _NUMBER.fullmatch(value.strip()):
        number = float(value)
        if number > 0 and math.isfinite(number):
            return number
    log.warning("ignoring invalid %s=%r, using %s", name, value, default)
    return default


# a request URL to Edge: the host's path with `path` added, then the host's own query string (less any parameter the SDK
# sends itself, so each is sent once), then the SDK's parameters in the order given. the order is fixed
# (featurehub-protocol.yaml featurehub_edge.query_parameters) so equal requests have equal URLs for a CDN. values are
# sent as given, as API keys always have been
def _edge_url(host: str, path: str, params: List[Tuple[str, str]]) -> str:
    parts = urlsplit(host)
    base = parts.path if parts.path.endswith('/') else parts.path + '/'
    names = {name for name, _ in params}
    kept = [p for p in parts.query.split('&') if p and unquote(p.split('=', 1)[0]) not in names]
    query = '&'.join(kept + [f"{name}={value}" for name, value in params])
    return urlunsplit((parts.scheme, parts.netloc, base + path, query, ''))


# the SDK's own protocol headers to FeatureHub Edge: an extra header with one of these names (in any case) is never
# sent, whether or not the SDK sends its own on that request. an application's If-None-Match could pin every poll to a
# stale ETag, and its Last-Event-ID could tell Edge a new context has nothing new
EDGE_PROTOCOL_HEADERS = ('x-featurehub', 'if-none-match', 'last-event-id')


# the headers for a request: the application's extra headers (less any named in `protected`), then the SDK's own, which
# win over an extra header of the same name (header names are case-insensitive)
def _request_headers(extra: Optional[Dict[str, str]], sdk_headers: Dict[str, str],
                     protected=EDGE_PROTOCOL_HEADERS) -> urllib3.HTTPHeaderDict:
    headers = urllib3.HTTPHeaderDict({k: v for k, v in (extra or {}).items() if k.lower() not in protected})
    for name, value in sdk_headers.items():
        headers[name] = value
    return headers


class EdgeService:
    # the x-featurehub header of the context last sent (see context_header)
    _context_header: Optional[str] = None

    async def poll(self):
        pass

    def client_evaluated(self):
        pass

    def close(self):
        pass

    # the context has changed (server evaluated keys, or a snapshot client sending its context): fetch the features
    # for it. header is its x-featurehub header, and attributes the same attributes as name -> values (as strings),
    # for a source that takes the context another way (a snapshot server takes them as query parameters). it returns
    # once they have arrived, or the newest context's if it changes again meanwhile, and limits how long it waits
    async def context_change(self, header: str, attributes: Optional[Dict[str, List[str]]] = None):
        pass

    # a context was built that is already the current one. returns once its features have arrived: if they are being
    # fetched it waits for them, and if that failed it fetches them again (featurehub-protocol.yaml
    # polling_transport.context_changed.same_context). this default only makes sure it has started
    async def same_context(self):
        if self.context_header is None:
            await self.poll()

    # the x-featurehub header of the context this edge service is fetching for, '' for an empty one, or None if it has
    # never been given one. a context compares itself with it, so every context of a config shares this one
    @property
    def context_header(self) -> Optional[str]:
        return self._context_header

    @context_header.setter
    def context_header(self, header: Optional[str]):
        self._context_header = header

    # whether attributes are those of the last context_change(), for a source that is sent them rather than the header:
    # the header can't tell a list of values from one value with commas in it. asked when the headers are the same
    def same_attributes(self, attributes: Optional[Dict[str, List[str]]]) -> bool:
        return True

    # called as features are read: a passive poller fetches if its features are older than its interval. it must not
    # block. other edge services do nothing
    def refresh_if_stale(self):
        pass
