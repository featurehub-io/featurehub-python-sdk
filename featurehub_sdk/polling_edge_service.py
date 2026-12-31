import asyncio
import logging
import threading
import time
from typing import Dict, List, Optional, Set

from featurehub_sdk import edge_service
from featurehub_sdk.edge_service import EdgeService, _error_trace, _without_secrets
from featurehub_sdk.featurehub_repository import FeatureHubRepository, _change_context, _mark_current_stale, \
    _notify_current
from featurehub_sdk.polling_request import FetchOutcome, FetchResult, PollingRequest

log = logging.getLogger('featurehub_sdk')

# no polling interval other than 0 (poll once) may be shorter than edge_service.MIN_POLLING_INTERVAL, so no
# configuration polls the server too often (except in test mode)
def validate_poll_interval(interval) -> None:
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValueError(f"polling interval must be a number of seconds, not {interval!r}")
    if interval < 0:
        raise ValueError(f"polling interval must not be negative ({interval})")
    if not interval < float('inf'):  # infinite, or not a number
        raise ValueError(f"polling interval must be finite ({interval})")
    if edge_service.test_polling():
        return
    _MIN_POLLING_INTERVAL = edge_service.MIN_POLLING_INTERVAL
    if 0 < interval < _MIN_POLLING_INTERVAL:
        raise ValueError(f"polling interval must be 0 (poll once) or at least {_MIN_POLLING_INTERVAL} seconds "
                         f"({interval})")


# when to fetch the features: the single worker thread that makes every request, the schedule (active or passive), and
# what each fetch's outcome does to polling. the request itself - URL, headers, ETag, context and the meaning of each
# response - is PollingRequest
class PollingEdgeService(EdgeService):
    # how long (in seconds) a request to the server may take before it is abandoned, overridden by
    # FEATUREHUB_POLLING_REQ_TIMEOUT
    TIMEOUT = PollingRequest.TIMEOUT
    # the longest a context change waits for its features, in seconds from when it was asked for
    CONTEXT_CHANGE_LIMIT = 10.0

    _interval: int
    _repository: FeatureHubRepository
    _request: PollingRequest
    _cancel: bool
    _worker: Optional[threading.Thread]
    _cond: threading.Condition
    _wakeup: threading.Event
    _requested: int
    _completed: int
    _client_eval: bool
    _stopped: bool
    _invalid_key: bool
    _started: bool
    _single_fetch: bool
    _passive: bool
    _last_fetch: Optional[float]
    _makes_repository_stale = True

    # headers are extra headers sent with every request (e.g. for an API gateway); the SDK's own headers win over
    # any of the same name.
    # active polling (the default) fetches every interval. passive polling doesn't use a timer: after the first fetch,
    # it fetches again only when features are read (refresh_if_stale) and the last fetch is older than the interval;
    # with an interval of 0 it never fetches again
    @_without_secrets
    def __init__(self, edge_url: str, api_keys: List[str],
                 repository: FeatureHubRepository,
                 interval: int,
                 headers: Optional[Dict[str, str]] = None,
                 passive: bool = False,
                 request=None):
        validate_poll_interval(interval)
        self._interval = interval
        # the interval the application chose; FeatureHub's pollInterval replaces _interval while it sends one
        self._configured_interval = interval
        self._passive = passive
        # when the last fetch finished (successful or not), so passive polling knows how old the features are
        self._last_fetch = None
        self._repository = repository
        # what each fetch is: FeatureHub's polling API by default, or another source with the same interface (the
        # snapshot client, SnapshotRequest)
        self._request = request if request is not None else PollingRequest(edge_url, api_keys, repository, headers)
        self._cancel = False
        self._stopped = False
        self._invalid_key = False
        # all requests to the server are made by a single worker thread, so there is only ever one in flight.
        # poll() and context_change() ask the worker for a fetch (bumping _requested) and wait until a fetch that
        # started after their request has finished (_completed catches up). _cond guards all of this state.
        self._worker = None
        # the workers of its earlier connections that are still waiting for an answer, which is no longer wanted
        self._given_up: Set[threading.Thread] = set()
        self._cond = threading.Condition()
        self._wakeup = threading.Event()
        self._requested = 0
        self._completed = 0
        # the first request made for the current context, and the last one that succeeded: the features held are that
        # context's once a request at least as late as its first has succeeded
        self._context_request = 1
        self._succeeded = 0
        self._client_eval = bool(api_keys) and '*' in api_keys[0]
        # poll() (or a context change) has started polling, so update_interval() may start it again
        self._started = False
        # reading a feature starts it, if it is passive, as the connection it replaces had been started
        self._carries_on = False
        # start() has been called
        self._connected = False
        # closed, but fetching once for a context change: once that is done it is closed again
        self._single_fetch = False
        log.debug("polling %s", self._request.loggable_url)

    # allow us to update the interval of the current polling edge service
    def update_interval(self, interval: int):
        validate_poll_interval(interval)
        with self._cond:
            self._interval = interval
            self._configured_interval = interval
            # polling stopped by a rejected key or a stale environment stays stopped, and polling that hasn't been
            # started yet (by poll() or init()) isn't started by changing its interval
            if self._invalid_key or self._stopped or not self._started:
                return
            if self._passive:  # nothing is scheduled: the next read uses the new interval
                self._cancel = False
                self._single_fetch = False
                return
            if self._cancel or self._single_fetch:  # close() stopped polling, so start it again
                self._cancel = False
                self._single_fetch = False
                self._request_fetch()
            elif self._worker is not None:
                self._wakeup.set()  # so the worker waits for the new interval instead of the old one
            elif interval > 0:
                self._request_fetch()

    # fetches once and acts on the outcome. only the worker thread calls it
    def _get_updates(self) -> FetchResult:
        result = self._request.fetch(self._still_wanted)
        with self._cond:  # which context_change() holds too, so whether it is for the current context can't change
            if result.context_number != self._request.context_number:
                # nothing that a request for an earlier context brings is used, a rejection included: the new context's
                # finds out for itself (featurehub-protocol.yaml providers.context_change.requests.superseded)
                return FetchResult(FetchOutcome.DISCARDED, status=result.status, context_number=result.context_number)
            if self._is_closed():  # closed meanwhile, and another connection may have replaced it
                return FetchResult(FetchOutcome.DISCARDED, status=result.status, context_number=result.context_number)
            if result.outcome in (FetchOutcome.FEATURES, FetchOutcome.STALE):  # only a 200 or 236 body changes it
                self._apply_poll_interval(result.poll_interval)
            if result.outcome == FetchOutcome.STALE:  # the environment will never change, so stop for good
                self._stopped = True
            elif result.outcome == FetchOutcome.REJECTED:  # the key or environment is rejected, so stop for good
                self._invalid_key = True

        if result.outcome == FetchOutcome.STALE:
            log.warning("environment is stale, stopped requesting updates")
            _mark_current_stale(self._repository, self._is_closed)
        elif result.outcome == FetchOutcome.REJECTED:
            try:
                _notify_current(self._repository, self._is_closed, "failed")
            except Exception as err:  # a repository of your own: the key is rejected all the same
                log.error("failed to tell the repository that featurehub rejected the API key: %s", _error_trace(err))
            with self._cond:
                if not self._is_closed():  # a listener may have started it again
                    self._cancel = True
            log.error("featurehub rejected the API key with status %s, stopped polling %s", result.status,
                      self._request.loggable_url)
        return result

    # whether it was closed while the request was in flight, so the response is no longer wanted. without self._cond, as
    # the repository asks holding its own lock. only the worker asks, and one that has been given up stays closed
    def _is_closed(self) -> bool:
        return self._cancel or self._replaced or threading.current_thread() in self._given_up

    def _still_wanted(self) -> bool:
        return not self._is_closed()

    # FeatureHub's pollInterval replaces the interval, shorter or longer; with none the configured one applies again.
    # it never starts polling again when the configured interval is 0 (poll once)
    def _apply_poll_interval(self, poll_interval: Optional[int]):
        with self._cond:  # update_interval() can change it from another thread
            if self._configured_interval > 0:
                self._interval = poll_interval if poll_interval else self._configured_interval

    # the worker: fetch, then wait for the interval (or until a fetch is asked for), and repeat. it stops when
    # cancelled, when the server says the environment is stale, or - with an interval of 0 - once nothing is waiting
    def _run(self):
        try:
            while True:
                with self._cond:
                    if threading.current_thread() in self._given_up or self._finished():
                        return
                    # cleared before reading _requested, so a request made from here on causes another fetch
                    self._wakeup.clear()
                    covers = self._requested

                result = self._get_updates()

                with self._cond:
                    if threading.current_thread() in self._given_up:  # the rest is another worker's
                        return
                    # the context changed after this fetch was asked for, but before it was sent, so it was sent for the
                    # new one and is that one's request too (featurehub-protocol.yaml transport.one_connection)
                    if self._context_request is not None and result.context_number == self._request.context_number:
                        covers = max(covers, self._context_request)
                    if result.outcome in (FetchOutcome.FEATURES, FetchOutcome.STALE, FetchOutcome.UNCHANGED):
                        self._succeeded = covers
                    self._completed = covers
                    self._last_fetch = time.monotonic()
                    self._cond.notify_all()
                    if self._finished():
                        return

                self._wait_for_next_fetch()
        finally:
            with self._cond:
                self._given_up.discard(threading.current_thread())
                # only still set if the worker died unexpectedly, so waiters aren't left waiting on it
                if self._worker is threading.current_thread():
                    self._worker = None
                self._cond.notify_all()

    # must be called holding self._cond. decides whether the worker should stop, and if so clears _worker in the same
    # locked block, so a request can't slip in between and find a worker that is about to exit and never serves it.
    # a stale environment requests nothing more, not even fetches already asked for. passive polling schedules nothing,
    # so its worker stops once the fetches asked for are done
    def _finished(self) -> bool:
        pending = self._requested > self._completed
        if self._cancel or self._stopped or \
                (not pending and (self._interval <= 0 or self._single_fetch or self._passive)):
            if self._single_fetch:  # the context change's fetch after close() is done, so it is closed again
                self._single_fetch = False
                self._cancel = True
            self._worker = None
            self._cond.notify_all()
            return True
        return False

    # waits out the interval from now, waking early for a fetch request, a close or a change to the interval
    def _wait_for_next_fetch(self):
        started = time.monotonic()
        while True:
            with self._cond:
                if self._cancel or self._stopped or self._requested > self._completed or self._interval <= 0 or \
                        threading.current_thread() in self._given_up:  # what wakes it is another worker's by then
                    return
                remaining = started + self._interval - time.monotonic()
                if remaining <= 0:
                    return
                self._wakeup.clear()
            self._wakeup.wait(min(remaining, threading.TIMEOUT_MAX))

    # must be called holding self._cond. threads don't survive a fork, so in a forked process the worker is only the
    # parent's: what it had been asked for will never be fetched, and polling needs a new one. returns whether it was so
    def _forget_dead_worker(self) -> bool:
        if self._worker is None or self._worker.is_alive():
            return False
        self._worker = None
        self._completed = self._requested
        return True

    # must be called holding self._cond. returns the request number to wait for, or None if polling has stopped
    def _request_fetch(self) -> Optional[int]:
        self._forget_dead_worker()
        if self._cancel or self._stopped:
            return None
        self._requested += 1
        self._wakeup.set()
        if self._worker is None:
            self._worker = threading.Thread(target=self._run, name="polling-featurehub", daemon=True)
            try:
                self._worker.start()
            except Exception:  # no more threads: forget the request, or later ones would wait for this worker for ever
                self._worker = None
                self._requested -= 1
                raise
        return self._requested

    # waits on another thread, so a running event loop isn't blocked. if the wait is cancelled (init() has run out of
    # time) the thread is let go, and the fetch carries on. deadline (time.monotonic()) is only for a context change
    async def _fetched(self, request: Optional[int], deadline: Optional[float] = None):
        # a listener on the worker's own thread would wait for what only that thread can fetch
        if request is None or threading.current_thread() is self._worker:
            return
        abandoned = threading.Event()
        try:
            await asyncio.to_thread(self._wait_for_fetch, request, abandoned, deadline)
        except asyncio.CancelledError:
            with self._cond:
                abandoned.set()
                self._cond.notify_all()
            raise

    def _wait_for_fetch(self, request: int, abandoned: threading.Event, deadline: Optional[float] = None):
        def finished() -> bool:
            wanted = request
            if deadline is not None and self._context_request is not None:
                # changed again meanwhile: this one's features are discarded, so it waits for the newest one's
                # (featurehub-protocol.yaml providers.context_change.single_context.used_directly.overtaken)
                wanted = max(request, self._context_request)
            return self._completed >= wanted or self._worker is None or self._cancel or abandoned.is_set()

        with self._cond:
            in_time = self._cond.wait_for(finished, None if deadline is None else max(deadline - time.monotonic(), 0))
        if not in_time:
            log.warning("the new context's features have not arrived within %s seconds: they are used when they do",
                        self.CONTEXT_CHANGE_LIMIT)

    # must be called holding self._cond. passive polling: whether the features are older than the interval (or have
    # never been fetched) and nothing is being fetched. a failed fetch counts too, so it isn't retried before the
    # interval is up
    def _needs_refresh(self) -> bool:
        if self._cancel or self._stopped or self._invalid_key or self._requested > self._completed:
            return False
        if self._last_fetch is None:
            return True
        return self._interval > 0 and time.monotonic() - self._last_fetch >= self._interval

    # passive polling: called as features are read. fetches in the background if the features are older than the
    # interval, without waiting for it. does nothing for active polling, or before polling has been started
    def refresh_if_stale(self):
        if not self._passive:
            return
        with self._cond:
            self._forget_dead_worker()
            if self._carries_on and not self._started:
                self._poll()
            elif self._started and self._needs_refresh():
                self._request_fetch()

    # as it was when it was made. the worker, if a request is in flight, is given up, and a new one makes the next
    def _start_afresh(self):
        with self._cond:
            if self._worker is not None and self._worker.is_alive():
                self._given_up.add(self._worker)
            self._worker = None
            self._completed = self._requested
            self._context_request = self._requested + 1
            self._last_fetch = None
            self._interval = self._configured_interval
            self._cancel = self._stopped = self._invalid_key = False
            self._started = self._carries_on = self._connected = self._single_fetch = False
            forget_etag = getattr(self._request, 'forget_etag', None)
            if forget_etag is not None:
                forget_etag()
            self._replaced = False
            self._wakeup.set()
            self._cond.notify_all()

    def carry_on(self, header: Optional[str], attributes: Optional[Dict[str, List[str]]], started: bool):
        with self._cond:
            self._carries_on = started
            if header is not None and self._request.change_context(header, attributes):
                # if it is one that is used again, what it has fetched was for an earlier context
                self._context_request = self._requested + 1
                self._last_fetch = None

    @property
    def was_started(self) -> bool:
        return self._started or self._carries_on

    # fetches the features (on the worker thread) and waits for them, starting polling if it isn't running.
    # if the interval is zero, this will just issue a get updates and stop. passive polling only fetches the first
    # time, and then whenever the features are older than the interval
    async def poll(self):
        with self._cond:
            request = self._poll()
        await self._fetched(request)  # None if the environment is stale, so the server told us to stop asking

    # must be called holding self._cond. an interval of 0 only asks once, so passive polling asks again when the config is
    # started again (starting), though never when features are read
    def _poll(self, starting: bool = False) -> Optional[int]:
        if self._invalid_key or self._replaced:  # don't try again with a key the server rejected (404)
            return None
        self._forget_dead_worker()
        self._cancel = False
        self._single_fetch = False
        again = starting and self._interval <= 0 and self._requested <= self._completed
        if self._passive and self._started and not again and not self._needs_refresh():
            # a fetch in flight is only waited for while there are no features to use meanwhile
            if self._requested <= self._completed or self._repository.is_ready():
                return None
            return self._requested
        self._started = True
        return self._request_fetch()

    # poll(), for a config that is starting: a request that is in flight, or that a context change has already had
    # answered, is the one it would make (featurehub-protocol.yaml transport.one_connection)
    async def start(self):
        with self._cond:
            first, self._connected = not self._connected, True
            request = None
            if self._forget_dead_worker():
                request = self._poll(starting=True)
            elif self._started and not self._cancel and not self._single_fetch and self._requested > self._completed:
                request = self._requested
            elif not (self._started and not self._cancel and self._succeeded >= self._context_request and
                      (first or self._interval > 0)):
                request = self._poll(starting=True)
        await self._fetched(request)

    def client_evaluated(self):
        return self._client_eval

    def close(self):
        with self._cond:
            self._cancel = True
            self._single_fetch = False
            self._wakeup.set()
            self._cond.notify_all()

    # fetches the features for a new context, or reports the failure for a rejected key. if polling was closed it
    # fetches once and stays closed. once the environment is stale nothing more can be fetched, so the last features
    # are kept. it returns once the features have arrived, the request has failed, or CONTEXT_CHANGE_LIMIT has passed
    async def context_change(self, header: str, attributes: Optional[Dict[str, List[str]]] = None):
        deadline = time.monotonic() + self.CONTEXT_CHANGE_LIMIT
        tell_listeners = None
        try:
            with self._cond:
                if self._replaced:
                    return
                invalid_key = self._invalid_key
                if self._stopped or invalid_key:  # nothing more comes
                    changed = self._request.change_context(header, attributes)
                else:
                    tell_listeners = _change_context(self._repository, lambda: not self._replaced and
                                                     self._request.change_context(header, attributes))
                    changed = tell_listeners is not None
                if self._stopped:
                    return
                if not changed:
                    # another thread has just asked for it: its request is this one's too, even if it has failed
                    request = None if invalid_key else self._context_request
                    invalid_key = False
                elif not invalid_key:
                    request = self._fetch_context()
                    self._context_request = request
        finally:
            if tell_listeners is not None:  # not holding self._cond. they are only told it if it is still so
                tell_listeners()
        if invalid_key:  # don't try again with a key the server rejected (the repository already knows it failed)
            self._repository.notify("failed", None)
            return
        await self._fetched(request, deadline)

    # must be called holding self._cond
    def _fetch_context(self) -> Optional[int]:
        if self._cancel:
            self._cancel = False
            self._single_fetch = True
        elif not self._single_fetch:
            self._started = True
        return self._request_fetch()

    def same_attributes(self, attributes: Optional[Dict[str, List[str]]]) -> bool:
        same = getattr(self._request, 'same_attributes', None)
        return True if same is None else same(attributes)

    async def same_context(self):
        deadline = time.monotonic() + self.CONTEXT_CHANGE_LIMIT
        with self._cond:
            if self._stopped or self._invalid_key or self._replaced or self._succeeded >= self._context_request:
                return
            self._forget_dead_worker()
            in_flight = self._requested > self._completed and self._worker is not None and not self._cancel
            request = self._requested if in_flight else self._fetch_context()
        await self._fetched(request, deadline)

    @property
    def context_header(self) -> Optional[str]:
        return self._request.context

    @context_header.setter
    def context_header(self, header: Optional[str]):
        pass  # set by context_change(), on the request

    # with an interval of 0, whether the last request has failed, as nothing asks again
    @property
    def only_request_failed(self) -> bool:
        with self._cond:
            return self._started and self._interval <= 0 and self._requested <= self._completed and \
                self._context_request is not None and self._succeeded < self._context_request

    @property
    def _stopped_for_good(self) -> bool:
        return self._stopped or self._invalid_key

    @property
    def cancelled(self):
        return self._cancel

    @property
    def stopped(self):
        return self._stopped

    @property
    def passive(self):
        return self._passive

    @property
    def interval(self):
        return self._interval
