import functools
import logging
import math
import os
import re
import socket
import threading
import time
import traceback
from typing import Any, Container, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote_plus, urlsplit

import urllib3
import urllib3.connection

log = logging.getLogger('featurehub_sdk')


# what may be logged (featurehub-protocol.yaml featurehub_edge.request_url.in_logs): never a URL's query, user or
# password, an API key, a user's context or a feature's value, nor the text of an error that could quote one. an error
# from urllib3, a JSON decoder or redis-py can, so only its kind is logged


# where a URL points: its scheme, host and port
def _loggable_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        port = f":{parts.port}" if parts.port is not None else ''
    except ValueError:
        return '(an invalid URL)'
    if parts.scheme not in ('http', 'https') or not re.fullmatch(r'[A-Za-z0-9._:-]+', host):
        return '(an invalid URL)'
    return f"{parts.scheme}://{host}{port}"


# an error's kind, with those of what caused it: "MaxRetryError: NewConnectionError"
def _error_kind(err: Optional[BaseException]) -> str:
    kinds: List[str] = []
    while isinstance(err, BaseException) and len(kinds) < 5:
        if not kinds or kinds[-1] != type(err).__name__:
            kinds.append(type(err).__name__)
        reason = getattr(err, 'reason', None)
        err = reason if isinstance(reason, BaseException) else err.__cause__
    return ': '.join(kinds)


# the same, with where it was raised, for one that isn't expected
def _error_trace(err: BaseException) -> str:
    return f"{_error_kind(err)}\n{''.join(traceback.format_tb(err.__traceback__))}"


# for what is given an API key, a URL or headers. an error's frames keep their local variables, which error reporters send,
# and what it was caused by has frames of its own, so an error raised from here has only this frame, without them
# (featurehub-protocol.yaml featurehub_edge.request_url.in_logs)
def _without_secrets(function):
    @functools.wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except Exception as err:
            error = err.with_traceback(None)
        args = kwargs = None
        error.__cause__ = error.__context__ = None
        try:
            raise error
        finally:
            del error  # its traceback has this frame
    return call


# a feature's key, if it could be one: a damaged answer can have a URL there
def _loggable_key(key: Any) -> str:
    return key if isinstance(key, str) and re.fullmatch(r'[A-Za-z0-9_.-]+', key) else '(not a usual key)'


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


# the request this thread is making in _request(): its url until that has been sent, and until, its deadline
# (time.monotonic()) if it has one
_this_request = threading.local()


# urllib3 logs the URL of each request, so what it logs about this SDK's is dropped. an application's own are not touched
class _NotThisRequest(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not getattr(_this_request, 'active', False)


for _name in ('connectionpool', 'poolmanager', 'connection', 'util.retry'):
    logging.getLogger(f'urllib3.{_name}').addFilter(_NotThisRequest())


class _Connection:
    # sends the URL as _request() was given it: what reaches the network is what a CDN keys on, and urllib3 rewrites
    # some of it, such as %7e as %7E (featurehub-protocol.yaml featurehub_edge.request_url.sent_as_built). a redirect's
    # is urllib3's
    def request(self, method, url, *args, **kwargs):
        given, _this_request.url = getattr(_this_request, 'url', None), None
        return super().request(method, url if given is None else _request_target(given), *args, **kwargs)

    # ends reading the headers at the request's deadline: urllib3 has no response to interrupt until they are all in
    def getresponse(self):
        until = getattr(_this_request, 'until', None)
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
                    log.debug("could not interrupt a request that took too long")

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


class _HTTPConnection(_Connection, urllib3.connection.HTTPConnection):
    pass


class _HTTPSConnection(_Connection, urllib3.connection.HTTPSConnection):
    pass


class _HTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _HTTPConnection


class _HTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _HTTPSConnection


# the pool to give _request() and _request_within()
def _pool_manager(**kwargs) -> urllib3.PoolManager:
    http = urllib3.PoolManager(**kwargs)
    http.process = os.getpid()
    http.pool_classes_by_scheme = {'http': _HTTPConnectionPool, 'https': _HTTPSConnectionPool}
    return http


# one request, whose response's body has yet to be read. until is the deadline for its headers. http is from
# _pool_manager()
def _request(http: urllib3.PoolManager, method: str, url: str, until: Optional[float] = None,
             **kwargs) -> urllib3.BaseHTTPResponse:
    if getattr(http, 'process', None) != os.getpid():  # forked: its connections are still the parent's too
        http.clear()
        http.process = os.getpid()
    _this_request.url, _this_request.until, _this_request.active = url, until, True
    try:
        return http.request(method=method, url=url, preload_content=False, **kwargs)
    finally:
        _this_request.url = _this_request.until = None
        _this_request.active = False


# one request, with its whole response read, in at most `timeout` seconds from when it is sent. urllib3's own timeout is
# only for each read, so a response that keeps sending a little would never end. http is from _pool_manager()
def _request_within(http: urllib3.PoolManager, timeout: float, method: str, url: str,
                    **kwargs) -> urllib3.BaseHTTPResponse:
    until = time.monotonic() + timeout
    resp = _request(http, method, url, until, timeout=timeout, **kwargs)
    expired = threading.Event()

    def expire():
        expired.set()
        try:
            resp.shutdown()  # ends the read in progress
        except Exception:  # it has just finished
            log.debug("could not interrupt a request that took too long")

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


# the query parameters that are the SDK's to send: any in the host's own query string are dropped
_SDK_PARAMETERS = ('apiKey', 'contextSha', 'sdk_version', 'xfeaturehub')
_NOT_IN_A_PATH = re.compile('[^!-~]+')
_NOT_IN_A_QUERY = re.compile(r'[^A-Za-z0-9._~!$()*+,;=:@/?&%-]+|%(?![0-9A-Fa-f]{2})')


# as JavaScript's encodeURIComponent does: / is %2F, a space is %20, and * is as it is
def _encode_component(value: str) -> str:
    return quote(value, safe="-_.!~*'()")


# for a query: the same, and ' is %27, as JavaScript's fetch always sends it
# (featurehub-protocol.yaml featurehub_edge.request_url.query_encode)
def _encode_query(value: str) -> str:
    return _encode_component(value).replace("'", '%27')


def _encode_matches(pattern: re.Pattern, text: str) -> str:
    return pattern.sub(lambda match: quote(match.group(), safe=''), text)


# a URL as (the part before the query, the query), without its fragment. what a query can't have is encoded, a % that
# starts no escape included, and nothing else is changed (featurehub_edge.request_url.invalid_characters)
# raises ValueError for a URL whose host name has a % in it: most likely a mistyped password, which some parsers would
# decode, and others quote in an error (featurehub-protocol.yaml featurehub_edge.request_url.host_name_escapes). an IPv6
# address can have one, as can a user name and a password. it has no scheme if that was left out
def _check_host_name(url: str) -> None:
    url = re.sub(r'^[\x00-\x20\s]+', '', re.sub('[\t\r\n]', '', url))  # which parsers ignore there
    # any number of slashes, as many parsers take them, and a backslash for one
    host = re.sub(r'^([^/\\?#]*:)?[/\\]+', '', url)
    host = re.split(r'[/?#]', host, maxsplit=1)[0].rpartition('@')[2]
    if '%' in host and not host.startswith('['):
        raise ValueError('the URL is not valid')


def _split_url(url: str) -> Tuple[str, str]:
    _check_host_name(url)
    base, _, query = url.split('#', 1)[0].partition('?')
    return base, _encode_matches(_NOT_IN_A_QUERY, re.sub('[\t\r\n]', '', query))


# a query string's parameters, each exactly as written, less empty ones and any with one of these names
def _parameters_without(query: str, names: Container[str]) -> List[str]:
    def name(parameter: str) -> str:
        written = parameter.split('=', 1)[0]
        try:
            return unquote_plus(written, errors='strict')
        except UnicodeDecodeError:
            return written
    return [p for p in query.split('&') if p and name(p) not in names]


# the path and query to ask a server for
def _request_target(url: str) -> str:
    base, query = _split_url(url)
    path = _encode_matches(_NOT_IN_A_PATH, base.partition('://')[2].partition('/')[2])
    return f"/{path}?{query}" if '?' in url.split('#', 1)[0] else f"/{path}"


# a request URL to Edge, built by the steps of featurehub-protocol.yaml featurehub_edge.request_url: every SDK sends
# exactly the same one, so that they share a CDN's cache. path is what follows /features, and params the SDK's own
# parameters, which follow the host's
def _edge_url(host: str, path: str, params: List[Tuple[str, str]]) -> str:
    base, query = _split_url(host)
    base = base.rstrip('/')
    # a host may be given with it, but http://features is a server of that name
    if base.endswith('/features') and not base.endswith('://features'):
        base = base[:-len('/features')].rstrip('/')
    parameters = _parameters_without(query, _SDK_PARAMETERS) + \
        [f"{name}={_encode_query(value)}" for name, value in params]
    return f"{base}/features{path}" + ('?' + '&'.join(parameters) if parameters else '')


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


# the one user of a config with a server evaluated key (or send_context), and the context last built for them. the config
# keeps it, so that a connection that replaces another starts with it (featurehub-protocol.yaml
# transport.replaced_connection.carry_on)
class _UserContext:
    def __init__(self):
        self._lock = threading.Lock()
        # the user key, '' for an anonymous user, or None until a context is built
        self._user: Optional[str] = None
        # the x-featurehub header, or None until a context is built, and the same attributes as name -> values
        self.header: Optional[str] = None
        self.attributes: Optional[Dict[str, List[str]]] = None
        # how many times the context has changed, and the last of those that the repository is known to be Stale for
        # (or to have had the features of since)
        self._number = 0
        self._marked = 0

    # features evaluated for a context are for one user, ever: the first context built says who that is, and another
    # user's is refused (featurehub-protocol.yaml providers.context_change.single_context.one_user_enforced). returns
    # whether user is that user
    def is_the_user(self, user: str) -> bool:
        with self._lock:
            if self._user is None:
                self._user = user
            return self._user == user

    # returns the number of the context, which is a new one if it is another than the last
    def change(self, header: str, attributes: Dict[str, List[str]]) -> int:
        with self._lock:
            if header != (self.header or '') or attributes != (self.attributes or {}):
                self._number += 1
            self.header, self.attributes = header, attributes
            return self._number

    # how many times it has changed
    @property
    def number(self) -> int:
        return self._number

    # whether the repository is known to be Stale for the context with this number, or to have had its features since
    def is_marked(self, number: int) -> bool:
        with self._lock:
            return self._marked >= number

    # returns whether the repository has yet to be made Stale for the context with this number (the current one if
    # None), which the caller then does
    def mark(self, number: Optional[int] = None) -> bool:
        with self._lock:
            number = self._number if number is None else number
            unmarked = self._marked < number
            self._marked = max(self._marked, number)
            return unmarked

    # a config that sends the context to your own server may be for another user once it is closed and started again
    def new_connection(self) -> None:
        with self._lock:
            self._user = None


class EdgeService:
    # the x-featurehub header of the context last sent (see context_header)
    _context_header: Optional[str] = None
    # whether context_change() makes the repository Stale itself, in step with its own change of context. a context does
    # it before calling the others
    _makes_repository_stale = False
    # its config has closed it for good: it was replaced, or the config was closed. a context change that was about to
    # use it must not start it again
    _replaced = False
    # how many times it has been given again, for a connection that replaces its own last one
    _times_reused = 0
    # FeatureHub has rejected the key, or said that the environment is stale, so a change of context fetches nothing and
    # the features held stay an earlier context's
    _stopped_for_good = False

    # it replaces a connection that was closed, and is for the same user: called before anything is fetched, with the
    # context last built (as context_change() is given it), or None if there has been none. its first request should have
    # that context. a context_header set here tells contexts that it is being fetched for, so nothing asks again. one of
    # your own takes the repository's receiver_for_context(header) here too, which makes it the current context.
    # started: the one it replaces had been started, so reading a feature may start this one, if it polls passively
    def carry_on(self, header: Optional[str], attributes: Optional[Dict[str, List[str]]], started: bool):
        pass

    # an edge_provider has given it again, for a connection that replaces its own last one: called before carry_on(). what
    # that one had left (a rejected key, a stale environment, a request in flight) is not the new one's
    def _start_afresh(self):
        self._replaced = False

    # whether anything has asked it to fetch
    @property
    def was_started(self) -> bool:
        return True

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
