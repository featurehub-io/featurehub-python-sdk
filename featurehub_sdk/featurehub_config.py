from __future__ import annotations  # so we can reference ourselves

import typing
import os
import logging
from urllib.parse import urlsplit, urlunsplit

import asyncio
import threading
from contextlib import nullcontext
import time

from featurehub_sdk.client_context import ClientContext, ClientEvalFeatureContext, ServerEvalFeatureContext, \
    InternalFeatureRepository, Readiness
from featurehub_sdk.edge_service import EdgeService, parse_duration, _check_host_name, _error_trace, \
    _UserContext, _without_secrets
from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStore, FeatureStoreTarget, environment_id_of
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from typing import Dict, List, Callable, Optional, Tuple
from featurehub_sdk.polling_edge_service import PollingEdgeService, validate_poll_interval
from featurehub_sdk.snapshot_request import SnapshotRequest
from featurehub_sdk.streaming_edge_service import StreamingEdgeClient

log = logging.getLogger('featurehub_sdk')

EDGE_URL_ENV = "FEATUREHUB_EDGE_URL"
CLIENT_API_KEY_ENV = "FEATUREHUB_CLIENT_API_KEY"
SERVER_API_KEY_ENV = "FEATUREHUB_SERVER_API_KEY"
CONNECT_TYPE_ENV = "FEATUREHUB_CONNECT_TYPE"
CONNECT_INTERVAL_ENV = "FEATUREHUB_CONNECT_INTERVAL"
# the 1.x polling interval, a number of seconds with no unit. read only by use_polling_edge_service(), as 1.x did, and
# only when neither FEATUREHUB_CONNECT_TYPE nor FEATUREHUB_CONNECT_INTERVAL is set
LEGACY_POLL_INTERVAL_ENV = "FEATUREHUB_POLL_INTERVAL"

# a store that an init() is attaching, or has attached
class _Attachment:
    # closing: it stands for the store being closed, so that nothing attaches it until that is done
    def __init__(self, store: FeatureStore, closing: bool = False):
        self.store = store
        self.closing = closing
        # its attach() has ended, whichever way
        self._ended = threading.Condition()
        self._has_ended = False
        # it was cancelled, or ran out of time, before it had finished
        self.interrupted = False

    def end(self, interrupted: bool = False):
        with self._ended:
            self.interrupted = interrupted
            self._has_ended = True
            self._ended.notify_all()

    # waits on another thread, which is let go if this is cancelled
    async def wait(self):
        abandoned = False

        def wait():
            with self._ended:
                self._ended.wait_for(lambda: self._has_ended or abandoned)
        try:
            await asyncio.to_thread(wait)
        except asyncio.CancelledError:
            with self._ended:
                abandoned = True
                self._ended.notify_all()
            raise


# how long (in seconds) a connection waits for its edge service to have been closed, if it is being closed for an earlier one
_CLOSING_LIMIT = 1.0

_CONNECT_TYPES = ('active', 'passive', 'streaming')


# an environment variable, trimmed, or None if it is absent or empty (featurehub-protocol.yaml
# providers.environment_variables.set)
def _env(name: str) -> Optional[str]:
    value = (os.environ.get(name) or '').strip()
    return value or None


# FEATUREHUB_CONNECT_TYPE, lowercased, or None if not set. raises ValueError for anything but active, passive or streaming
def _env_connect_type() -> Optional[str]:
    value = _env(CONNECT_TYPE_ENV)
    if value is None:
        return None
    if value.lower() not in _CONNECT_TYPES:
        raise ValueError(f"{CONNECT_TYPE_ENV} must be active, passive or streaming, not {value!r}")
    return value.lower()


# FEATUREHUB_CONNECT_INTERVAL in seconds, or None if not set. it is 0 (connect once and stop) or at least 5 seconds, with
# a unit (30s, 5000ms, 1.5m, 1h); raises ValueError otherwise
def _env_connect_interval() -> Optional[float]:
    value = _env(CONNECT_INTERVAL_ENV)
    if value is None:
        return None
    try:
        seconds = parse_duration(value)
    except ValueError:
        raise ValueError(f"{CONNECT_INTERVAL_ENV} must be a number and a unit (ms, s, m or h), such as 30s or 1m, "
                         f"or 0, not {value!r}")
    seconds = int(seconds) if seconds.is_integer() else seconds
    try:
        validate_poll_interval(seconds)
    except ValueError as e:
        raise ValueError(f"{CONNECT_INTERVAL_ENV}={value!r}: {e}")
    return seconds


# the 1.x FEATUREHUB_POLL_INTERVAL in seconds, if set and neither FEATUREHUB_CONNECT_TYPE nor
# FEATUREHUB_CONNECT_INTERVAL is (then it isn't consulted at all), else None
def _env_legacy_poll_interval() -> Optional[float]:
    value = _env(LEGACY_POLL_INTERVAL_ENV)
    if value is None or _env(CONNECT_TYPE_ENV) is not None or _env(CONNECT_INTERVAL_ENV) is not None:
        return None
    log.warning("%s is deprecated, use %s instead (with a unit, e.g. %ss)", LEGACY_POLL_INTERVAL_ENV,
                CONNECT_INTERVAL_ENV, value)
    try:
        seconds = int(value)
    except ValueError:
        raise ValueError(f"{LEGACY_POLL_INTERVAL_ENV} must be a whole number of seconds, not {value!r}")
    validate_poll_interval(seconds)
    return seconds


# the validation error for polling without an interval, naming FEATUREHUB_POLL_INTERVAL if it was set but ignored
def _no_interval_error(what: str) -> ValueError:
    message = f"{what} needs a polling interval: pass one, or set {CONNECT_INTERVAL_ENV} (such as 30s, or 0 to poll once)"
    if _env(LEGACY_POLL_INTERVAL_ENV) is not None:
        message += f". {LEGACY_POLL_INTERVAL_ENV} is ignored, as {CONNECT_TYPE_ENV} or {CONNECT_INTERVAL_ENV} is set"
    return ValueError(message)


class FeatureHubNotReadyError(Exception):
    """init(wait_for_ready=...) did not get features in time (readiness NotReady), or the connection was rejected
    before any arrived (readiness Failed)"""

    def __init__(self, message: str, readiness: Readiness):
        super().__init__(message)
        self.readiness = readiness


# a read-only config has no connection (its features come from its store: feature-store.yaml read_only), nor does a
# closed one
class _NoEdgeService(EdgeService):
    def client_evaluated(self):
        return True


class FeatureHubConfig:
    _api_keys: List[str]
    _edge_url: str
    _client_eval: bool
    _repository: InternalFeatureRepository
    _edge_service: typing.Optional[EdgeService]
    _edge_service_provider: Callable[[InternalFeatureRepository, List[str], str], EdgeService]
    _headers: Dict[str, str]

    # headers are extra headers the built-in edge services send with every request to FeatureHub (e.g. for an API
    # gateway or a proxy in front of it). the SDK's own headers win over any of the same name.
    # edge_url defaults to FEATUREHUB_EDGE_URL, and api_keys to FEATUREHUB_CLIENT_API_KEY or else
    # FEATUREHUB_SERVER_API_KEY: what is given here always wins.
    # features_url, instead of edge_url and api_keys, gets the features from your own server's feature snapshots
    # (feature-snapshot-protocol.yaml) rather than FeatureHub. it is polled (use_polling_edge_service(), or
    # FEATUREHUB_CONNECT_TYPE and FEATUREHUB_CONNECT_INTERVAL), never streamed. with send_context it sends each context
    # as query parameters, and the server evaluates the features for it (only ever one user and context, as with a server
    # evaluated key); without it (the default) the features come with their strategies and are evaluated locally
    @_without_secrets
    def __init__(self, edge_url: Optional[str] = None, api_keys: Optional[List[str]] = None,
                 repository: typing.Optional[InternalFeatureRepository] = None,
                 edge_provider: typing.Optional[Callable[[InternalFeatureRepository, List[str], str], EdgeService]] = None,
                 headers: Optional[Dict[str, str]] = None,
                 features_url: Optional[str] = None,
                 send_context: bool = False):
        self._setup(repository, headers)
        self._features_url = features_url or None
        if self._features_url:
            if edge_url or api_keys:
                raise TypeError('features_url gets the features from your own server: give it without edge_url and '
                                'api_keys')
            _check_host_name(self._features_url)
            self._edge_url = self._features_url
            self._api_keys = []
            self._client_eval = not send_context
            self._edge_service_provider = edge_provider if edge_provider else self._create_default_provider
            return

        if not edge_url:
            edge_url = _env(EDGE_URL_ENV)
        if not api_keys:
            env_key = _env(CLIENT_API_KEY_ENV) or _env(SERVER_API_KEY_ENV)
            api_keys = [env_key] if env_key else None

        if not edge_url or not api_keys:
            raise TypeError(f'api_keys and edge_url must be given, or set in {EDGE_URL_ENV} and {CLIENT_API_KEY_ENV} '
                            f'or {SERVER_API_KEY_ENV}')
        self._edge_url = edge_url
        self._api_keys = list(api_keys)

        if any("*" in key for key in api_keys):
            if not all("*" in key for key in api_keys):
                raise TypeError('all api keys provided must be of the same type - all keys client or all keys eval')

        self._client_eval = '*' in self._api_keys[0]

        # the path ends with a slash, so features can be added to it (a query string in the host is kept after it)
        try:
            _check_host_name(self._edge_url)
            parts = urlsplit(self._edge_url)
        except ValueError:  # its error can have the URL in it
            raise ValueError('edge_url is not a valid URL') from None
        if not parts.path.endswith('/'):
            self._edge_url = urlunsplit(parts._replace(path=parts.path + '/'))

        # this is the function we use to create our edge service if no other is specified
        self._edge_service_provider = edge_provider if edge_provider else self._create_default_provider

    def _setup(self, repository: Optional[InternalFeatureRepository], headers: Optional[Dict[str, str]] = None):
        self._edge_service = None
        # one has been made, so the next replaces it
        self._had_connection = False
        # guards the edge service, the stores attached and whether the config is closed, so that threads starting it at
        # once make one connection, and nothing makes one after close() (featurehub-protocol.yaml
        # transport.one_connection)
        self._lock = threading.RLock()
        self._closed = False
        # the one user, and their context, of a server evaluated key (or send_context)
        self._user_context = _UserContext()
        # the last edge service had been started, so the one that replaces it carries on
        self._was_started = False
        self._headers = dict(headers) if headers else {}
        self._repository = repository if repository is not None else FeatureHubRepository()
        # how many times the edge service has been taken away, to be replaced or closed, and which thread is making the one
        # for each of those that has not been made yet
        self._replacements = 0
        self._making: Dict[int, int] = {}
        self._made = threading.Condition(self._lock)
        # the edge services being closed, with the thread that closes each, and those a provider has given for a connection
        # that is still being made, with its number
        self._closing_edges: List[Tuple[int, EdgeService]] = []
        self._claimed: List[Tuple[int, EdgeService]] = []
        self._stores: List[FeatureStore] = []
        self._attachments: List[_Attachment] = []
        # the stores close() closes: those that attached, or may still. one that refused, or failed, may be another
        # config's (feature-store.yaml store.provider_lifecycle)
        self._own_stores: List[FeatureStore] = []
        # the store that supplies a read-only config's features, else None
        self._read_only_store: Optional[FeatureStore] = None

    # a config whose features only come from a store that processes share (RedisFeatureStore): it never connects to
    # FeatureHub and never writes to the store, which it reads when init() is called and then every refresh_interval
    # (the store's, 5 seconds unless given). another process, with a FeatureHub connection and the same store, has to
    # keep it up to date. api_key is the environment's client evaluated key, or FEATUREHUB_CLIENT_API_KEY: it only names
    # the environment. the other environment variables, FEATUREHUB_EDGE_URL included, are not used
    @classmethod
    @_without_secrets
    def read_only(cls, store: FeatureStore, api_key: Optional[str] = None,
                  repository: Optional[InternalFeatureRepository] = None) -> FeatureHubConfig:
        if not isinstance(store, FeatureStore):
            raise TypeError('a read-only config needs a store that processes share, such as RedisFeatureStore')
        store.check_read_only()
        api_key = api_key or _env(CLIENT_API_KEY_ENV)
        if not api_key:
            raise TypeError(f'a read-only config needs api_key, or {CLIENT_API_KEY_ENV}, to name the environment')
        if '*' not in api_key:
            raise ValueError("a read-only config needs a client evaluated API key (containing '*'): features evaluated "
                             "for one context can't be shared")
        if not environment_id_of(api_key):
            raise ValueError("a read-only config needs an API key with an environment id (environment/key, or "
                             "portfolio/environment/key): nothing writes to the store without one")
        config = cls.__new__(cls)
        config._setup(repository)
        config._read_only_store = store
        config._features_url = None
        config._edge_url = ''
        config._api_keys = [api_key]
        config._client_eval = True
        config._edge_service_provider = lambda repository, api_keys, edge_url: _NoEdgeService()
        return config

    # whether this config only reads its features from a shared store (see read_only())
    @property
    def is_read_only(self) -> bool:
        return self._read_only_store is not None

    def client_evaluated(self) -> bool:
        return self._client_eval  # is this correct?

    def get_api_keys(self) -> List[str]:
        return self._api_keys.copy()

    def get_host(self) -> str:
        return self._edge_url

    def repository(self, repository: typing.Optional[FeatureHubRepository] = None) -> InternalFeatureRepository:
        if repository:
            self._repository = repository

        return self._repository

    # the connection updating the repository has permanently failed (e.g. FeatureHub rejected the API key)
    @property
    def connection_failed(self) -> bool:
        return self._repository.connection_failed

    # FeatureHub says the environment is stale: no more updates will arrive
    @property
    def environment_stale(self) -> bool:
        return self._repository.environment_stale

    # listener() is called once, when the connection permanently fails; at once if it already has. these two events
    # are the only reliable signal that the source has stopped for good (readiness may already be Stale, during a
    # context change, so no readiness change follows). returns a function that removes the listener
    def register_connection_failed_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        return self._repository.register_connection_failed_listener(listener)

    # listener() is called once, when the environment goes stale; at once if it already has
    def register_environment_stale_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        return self._repository.register_environment_stale_listener(listener)

    # the URL of your own server's feature snapshots, if the features come from there rather than FeatureHub
    def get_features_url(self) -> Optional[str]:
        return self._features_url

    # adds a feature store (featurehub_sdk.redis_store, featurehub_sdk.yaml_store). stores are attached, in the order
    # added, by init(), before the connection starts, so the features they hold are available at once. close()
    # closes them
    def add_store(self, store: FeatureStore) -> FeatureHubConfig:
        self._stores.append(store)
        return self

    # the stores in the order they are attached. a read-only config's own is last, as the full set of any other would
    # remove its features
    def _ordered_stores(self) -> List[FeatureStore]:
        if self._read_only_store is None:
            return list(self._stores)
        return [s for s in self._stores if s is not self._read_only_store] + [self._read_only_store]

    def _store_target(self) -> FeatureStoreTarget:
        if self.is_read_only:
            return FeatureStoreTarget(self._repository, api_key=self._api_keys[0], read_only=True)
        if self._features_url:
            return FeatureStoreTarget(self._repository, features_url=self._features_url)
        return FeatureStoreTarget(self._repository, host=self._edge_url, api_key=self._api_keys[0],
                                  several_api_keys=len(self._api_keys) > 1)

    # a FeatureUpdater, to change features in this environment through FeatureHub Edge (for tests and test tools),
    # using the first API key and the extra headers
    def feature_updater(self) -> FeatureUpdater:
        if self.is_read_only:
            raise ValueError("a read-only config has no connection to FeatureHub, so it can't update features")
        if self._features_url:
            raise ValueError("features come from your own server (features_url): there is no FeatureHub to update")
        return FeatureUpdater(self._edge_url, self._api_keys[0], self._headers)

    # attaches the stores, then starts getting features. with polling it waits for the first request; streaming
    # returns once the stream has been started. with wait_for_ready (seconds) it then waits until features have
    # arrived, for up to that long, and raises FeatureHubNotReadyError if they haven't, or if FeatureHub rejected the API
    # key first. features that came just before the connection stopped for good (a 236, or a rejection after them) count
    # as arrived; a context change still in progress does not.
    # a config that isn't ready in time is not closed: its connection and stores go on trying, so it becomes ready when
    # features arrive (featurehub-protocol.yaml providers.initialisation.after_a_timeout). call close() to give up. one
    # whose key was rejected, or whose connection could not be started, is closed.
    # calling it again after close() starts again: nothing else does
    async def init(self, wait_for_ready: Optional[float] = None) -> FeatureHubConfig:
        log.info("Init request made")
        # ensure the repository exists
        self.repository()

        # the time includes attaching the stores, and starting: a Redis that doesn't answer, or a server that accepts the
        # first request and never answers it, can't hold it up
        started = time.monotonic()

        def remaining() -> Optional[float]:
            return None if wait_for_ready is None else max(started + wait_for_ready - time.monotonic(), 0)

        with self._lock:
            if self._closed:
                # with a server evaluated key it is still for the same one user (featurehub-protocol.yaml
                # providers.context_change.single_context.one_user_enforced.afterwards)
                if self._features_url:
                    self._user_context.new_connection()
            self._closed = False
        try:
            # before the stores are attached, so that what they hold isn't taken for a stopped connection's
            self.get_or_create_edge_service()
        except Exception:
            self.close()
            raise

        target = self._store_target()
        for store in self._ordered_stores():
            await self._attach(store, target, remaining)

        try:
            await self._start(remaining())
        except Exception:
            self.close()
            raise

        if wait_for_ready is not None:
            if self._only_request_failed():  # nothing more is coming, so there is nothing to wait for
                wait_for_ready = time.monotonic() - started
            readiness = await asyncio.to_thread(self._wait_for_ready, remaining())
            stopped = self._repository.connection_failed or self._repository.environment_stale
            if readiness != Readiness.Ready and not (readiness == Readiness.Stale and stopped):
                if readiness == Readiness.Failed:
                    self.close()
                    raise FeatureHubNotReadyError("FeatureHub rejected the connection before any features arrived",
                                                  readiness)
                raise FeatureHubNotReadyError(
                    f"no features were found in the store within {wait_for_ready}s, still looking" if self.is_read_only
                    else "FeatureHub's features could not be fetched, and with a polling interval of 0 nothing asks "
                         "again until init() is called again" if self._only_request_failed()
                    else f"FeatureHub did not become ready within {wait_for_ready}s, still trying", readiness)

        return self

    # attaches a store, or waits for another init() that is doing so, or for it to be closed: the stores' features come
    # before the connection's. only waits for as long as is left
    async def _attach(self, store: FeatureStore, target: FeatureStoreTarget,
                      remaining: Callable[[], Optional[float]]):
        while True:
            with self._lock:
                other = next((a for a in self._attachments if a.store is store), None)
                if other is None:
                    attachment = _Attachment(store)
                    self._attachments.append(attachment)
            if other is None:
                await self._attach_store(attachment, target, remaining())
                return
            try:
                async with asyncio.timeout(remaining()):
                    await other.wait()
            except TimeoutError:
                return
            if not other.interrupted:
                return

    async def _attach_store(self, attachment: _Attachment, target: FeatureStoreTarget, timeout: Optional[float]):
        name = type(attachment.store).__name__
        attached = interrupted = False
        with self._lock:
            if not any(s is attachment.store for s in self._own_stores):
                self._own_stores.append(attachment.store)
        try:
            async with asyncio.timeout(timeout) as limit:
                await attachment.store.attach(target)
            attached = True
        except asyncio.CancelledError:
            interrupted = True
            raise
        except Exception as err:
            if isinstance(err, TimeoutError) and limit.expired():
                interrupted = True
                log.warning("feature store %s has not answered yet, carrying on without waiting for it", name)
            elif isinstance(err, FeatureStoreRefusedError):
                log.error("carrying on without feature store %s: %s", name, err)
            else:
                log.error("failed to attach feature store %s, carrying on without it: %s", name, _error_trace(err))
        finally:
            with self._lock:
                closed = attachment not in self._attachments
                if not attached and not interrupted:
                    self._own_stores = [s for s in self._own_stores if s is not attachment.store]
                    closed = False
                if not attached and attachment in self._attachments:  # so the next init() tries again
                    self._attachments.remove(attachment)
                # closed meanwhile, unless it has been started again and that is attaching it
                closing = []
                if closed and not any(a.store is attachment.store and not a.closing for a in self._attachments):
                    closing.append(_Attachment(attachment.store, closing=True))
                    self._attachments.extend(closing)
            attachment.end(interrupted)
            self._close_stores(closing)

    # starts getting features, giving up waiting (but not the request) after `timeout` seconds
    async def _start(self, timeout: Optional[float]):
        edge = self.get_or_create_edge_service()
        try:
            async with asyncio.timeout(timeout) as limit:
                # polling joins a request that is already being made
                await (edge.start() if isinstance(edge, PollingEdgeService) else edge.poll())
        except TimeoutError:
            if not limit.expired():  # the edge service's own
                raise
        finally:
            # closed meanwhile, and poll() may have started it again
            if self._edge_service is not edge and not isinstance(edge, _NoEdgeService):
                edge.close()

    # with a polling interval of 0 nothing asks again after a request that failed (featurehub-protocol.yaml
    # providers.initialisation.only_request_failed)
    def _only_request_failed(self) -> bool:
        edge = self._edge_service
        return isinstance(edge, PollingEdgeService) and edge.only_request_failed

    # with passive polling nothing reads a feature while this waits, so it asks for them again itself, once an interval
    # (polling_transport.passive_polling.awaiting_features)
    def _wait_for_ready(self, timeout: float) -> Readiness:
        wait = getattr(self._repository, 'wait_for_ready', None)
        edge = self._edge_service
        if wait is not None:
            deadline = time.monotonic() + timeout
            if isinstance(edge, PollingEdgeService) and edge.passive:
                while wait(min(max(deadline - time.monotonic(), 0), 0.1)) == Readiness.NotReady \
                        and time.monotonic() < deadline and not self._closed:
                    edge.refresh_if_stale()
            readiness = wait(max(deadline - time.monotonic(), 0))
            # Stale only because a context change is in progress: wait for its features too, until the deadline
            while readiness == Readiness.Stale and not (self._repository.connection_failed or
                                                        self._repository.environment_stale) \
                    and time.monotonic() < deadline and not self._only_request_failed():
                time.sleep(0.05)
                if edge is not None:
                    edge.refresh_if_stale()
                readiness = self._repository.readiness
            return readiness
        # a repository of your own: check it until it is ready, or the time is up
        deadline = time.monotonic() + timeout
        while not self._repository.is_ready() and time.monotonic() < deadline:
            time.sleep(0.05)
        return self._repository.readiness

    # tells an edge service the provider has just given which user it is for, unless it has already been replaced. returns
    # the number of the context it was told
    def _carry_on(self, edge: Optional[EdgeService], number: int) -> int:
        with self._lock:
            user, context = self._user_context, self._user_context.number
            header, attributes, started = user.header, user.attributes, self._was_started
            if self._replacements != number:
                return context
            if edge is None:  # one of your own: it isn't asked again (transport.replaced_connection.own_transport)
                raise ValueError("the edge_provider returned nothing: it must return an edge service")
            if isinstance(edge, EdgeService) and edge._replaced:  # a provider of your own may give the same one again
                edge._times_reused += 1
                edge._start_afresh()
        carry_on = getattr(edge, 'carry_on', None)
        if carry_on is not None:
            carry_on(header, attributes, started)
        return context

    # must be called holding self._lock. returns the edge service to give to _close_edge(), if there is one
    def _take_edge_service(self) -> Optional[EdgeService]:
        edge, self._edge_service = self._edge_service, None
        self._replacements += 1
        self._made.notify_all()  # nobody waits any longer for one that is still being made
        if edge is not None and getattr(edge, 'was_started', True):
            self._was_started = True
        if isinstance(edge, EdgeService):
            edge._replaced = True
        if edge is not None:
            self._closing_edges.append((threading.get_ident(), edge))
        return edge

    # checks to see if we already have an edge service, and if we don't, ask the provider to create
    # one for us. once the config is closed it is one that never connects, until init() is called again.
    # it is made without holding self._lock, as what it reports meanwhile is told to listeners, and one may close or replace
    # it (featurehub-protocol.yaml repository.connection_events.no_locks). other threads wait for it to be made, which a
    # listener doesn't hold up for long
    def get_or_create_edge_service(self) -> EdgeService:
        with self._lock:
            while self._edge_service is None and not self._closed and self._replacements in self._making:
                if self._making[self._replacements] == threading.get_ident():  # the provider uses this config itself
                    return _NoEdgeService()
                self._made.wait()
            if self._closed:
                return _NoEdgeService()
            if self._edge_service is not None:
                return self._edge_service
            number = self._replacements
            self._making[number] = threading.get_ident()
            # a rejected key, or a stale environment, was the last connection's, and what is reported from here on is
            # the new one's. one that can't be made changes nothing, nor does one of your own that is used again and
            # has stopped, as it is still the last one
            made, undo = None, None  # a repository of your own keeps its flags
            if self._had_connection and isinstance(self._repository, FeatureHubRepository):
                made, undo = self._repository.new_connection()
            self._had_connection = True

        edge: Optional[EdgeService] = None
        error: Optional[BaseException] = None
        tell_listeners = []
        try:
            with self._reporting(number):
                edge = self._edge_service_provider(self._repository, self._api_keys, self._edge_url)
            self._claim(edge, number)
            with self._reporting(number, edge):
                context = self._carry_on(edge, number)
        except BaseException as err:
            error = err
        while True:
            with self._lock:
                # what it reported while it was being made made a listener replace it, or close the config
                superseded = self._replacements != number
                if error is not None or superseded or context == self._user_context.number:
                    self._making.pop(number, None)
                    self._claimed = [e for e in self._claimed if e[0] != number]
                    # before another thread makes the next one
                    if undo is not None and (error is not None or getattr(edge, '_stopped_for_good', False) is True):
                        tell_listeners.append(undo())
                    elif made is not None:
                        tell_listeners.append(made())
                    if error is None and not superseded:
                        self._edge_service = edge
                        # it asks for the current context, and what is held is an earlier one's
                        if self._user_context.mark():
                            own = getattr(self._repository, '_change_context_with', None)
                            tell_listeners.append(own(lambda: True) if own is not None else self._repository.not_ready)
                    self._made.notify_all()
                    break
            try:
                with self._reporting(number, edge):
                    context = self._carry_on(edge, number)  # it was changed meanwhile
            except BaseException as err:
                error = err
        for tell in tell_listeners:
            tell()
        if error is not None and not (superseded and isinstance(error, Exception)):
            try:
                if superseded:
                    self._close_older(edge)
                raise error
            finally:
                error = None  # or it and this frame would keep each other
        if superseded:
            return self._newest_instead_of(edge)
        if tell_listeners and self._edge_service is not edge:  # a listener has replaced it, or closed the config
            return self.get_or_create_edge_service()
        return edge

    # only one connection stays open: closes one that was replaced while it was being made, unless it is the newest too
    # (featurehub-protocol.yaml transport.replaced_connection.starts_afresh)
    def _newest_instead_of(self, older: Optional[EdgeService]) -> EdgeService:
        try:
            return self.get_or_create_edge_service()
        finally:
            self._close_older(older)

    # closes one that has been replaced, unless it has been given again and is in use, or is about to be
    def _close_older(self, older: Optional[EdgeService]):
        with self._lock:
            if older is None or older is self._edge_service or any(e is older for _, e in self._claimed):
                return
            if isinstance(older, EdgeService):
                older._replaced = True
            self._closing_edges.append((threading.get_ident(), older))
        self._close_edge(older, lambda: True)

    # without holding self._lock, as it may be one of your own. it is in self._closing_edges. ignored: whether what it
    # reports as it is closed is another connection's by now
    def _close_edge(self, edge: EdgeService, ignored: Callable[[], bool]):
        try:
            with self._repository.making(ignored) if isinstance(self._repository, FeatureHubRepository) \
                    else nullcontext():
                edge.close()
        finally:
            with self._lock:
                # by identity, as one of your own may be equal to another
                thread = threading.get_ident()
                self._closing_edges.pop(next(i for i, (by, e) in enumerate(self._closing_edges)
                                             if e is edge and by == thread))
                self._made.notify_all()

    # an edge service that the provider has given for the connection with this number: it isn't closed for an earlier one
    # from here on. if another thread is closing it, this waits until it has, though not for long
    def _claim(self, edge: Optional[EdgeService], number: int):
        with self._lock:
            self._made.wait_for(lambda: not any(e is edge and thread != threading.get_ident()
                                                for thread, e in self._closing_edges), _CLOSING_LIMIT)
            self._claimed.append((number, edge))

    def _is_replaced(self) -> bool:
        return self._edge_service is not None or self._replacements in self._making

    # around what makes the connection with this number: what it reports on this thread is ignored once another has replaced
    # it, unless that one is the same object
    def _reporting(self, number: int, edge: Optional[EdgeService] = None):
        if not isinstance(self._repository, FeatureHubRepository):
            return nullcontext()
        return self._repository.making(lambda: self._replacements != number and
                                       (edge is None or self._edge_service is not edge))

    # what contexts fetch with: None once the config is closed
    def _current_edge_service(self) -> Optional[EdgeService]:
        edge = self.get_or_create_edge_service()
        return None if isinstance(edge, _NoEdgeService) else edge

    # this returns a function pointer that we call to get the actual edge service instance
    # it allows people to replace the way we create the edge service with a method of their own, e.g. with
    # a different provider or a customised provider creation
    def edge_service_provider(self,
                              edge_provider:
                              typing.Optional[Callable[[InternalFeatureRepository, List[str], str], EdgeService]] = None) \
            -> Callable[[InternalFeatureRepository, List[str], str], EdgeService]:
        # did the give us a new one? if not, return the default one we created on init
        if edge_provider is None:
            return self._edge_service_provider

        if self.is_read_only:
            log.warning("a read-only config makes no connection: the edge service provider is ignored")
            return self._edge_service_provider

        # they have changed the provider, so close the edge service made by the last one
        with self._lock:
            self._edge_service_provider = edge_provider
            edge = self._take_edge_service()
        if edge is not None:
            self._close_edge(edge, self._is_replaced)

        return self._edge_service_provider

    # this is just an internal function that creates the default edge service if the user hasn't provided one (which
    # will be 90% of the time), chosen from the environment (featurehub-protocol.yaml
    # providers.environment_variables.mode_selection):
    # - FEATUREHUB_CONNECT_TYPE=active or passive: polling at FEATUREHUB_CONNECT_INTERVAL, which must be set
    # - FEATUREHUB_CONNECT_TYPE=streaming: streaming (FEATUREHUB_CONNECT_INTERVAL isn't used)
    # - only FEATUREHUB_CONNECT_INTERVAL set: active polling at that interval
    # - neither: a client evaluated key streams. a server evaluated key has no default: this SDK doesn't send the
    #   context over streaming, so it must poll, chosen with use_polling_edge_service() or the variables above
    @_without_secrets
    def _create_default_provider(self, repository: InternalFeatureRepository, api_keys: List[str],
                                 edge_url: str) -> EdgeService:
        if self._features_url:
            return self._default_snapshot_provider(repository)
        connect_type = _env_connect_type()
        if connect_type is None and _env(CONNECT_INTERVAL_ENV) is not None:
            connect_type = 'active'

        if connect_type in ('active', 'passive'):
            interval = _env_connect_interval()
            if interval is None:
                raise _no_interval_error(f"{CONNECT_TYPE_ENV}={connect_type}")
            return self._polling_service(repository, api_keys, edge_url, interval, connect_type == 'passive')

        if connect_type == 'streaming' and _env(CONNECT_INTERVAL_ENV) is not None:
            log.warning("%s is not used when streaming (%s=streaming)", CONNECT_INTERVAL_ENV, CONNECT_TYPE_ENV)

        if self._client_eval:
            return StreamingEdgeClient(edge_url, api_keys, repository, self._headers)

        if connect_type == 'streaming':
            raise ValueError(f"{CONNECT_TYPE_ENV}=streaming needs a client evaluated API key (containing '*'): this "
                             "SDK can't stream a server evaluated key, so it must poll")
        raise ValueError("a server evaluated API key must poll: call use_polling_edge_service(), or set "
                         f"{CONNECT_TYPE_ENV} (active or passive) and {CONNECT_INTERVAL_ENV}")

    # your own server is only polled: FEATUREHUB_CONNECT_TYPE chooses active (the default) or passive, at the interval
    # from FEATUREHUB_CONNECT_INTERVAL, which must be set as there is no default
    def _default_snapshot_provider(self, repository: InternalFeatureRepository) -> EdgeService:
        connect_type = _env_connect_type()
        if connect_type == 'streaming':
            raise ValueError(f"{CONNECT_TYPE_ENV}=streaming: features from your own server (features_url) are polled, "
                             "never streamed")
        interval = _env_connect_interval()
        if interval is None:
            raise _no_interval_error("features_url")
        return self._polling_service(repository, [], self._features_url, interval, connect_type == 'passive')

    # polling FeatureHub, or your own server's snapshots with features_url
    @_without_secrets
    def _polling_service(self, repository: InternalFeatureRepository, api_keys: List[str], edge_url: str,
                         interval: float, passive: bool) -> PollingEdgeService:
        request = SnapshotRequest(self._features_url, repository, self._headers, send_context=not self._client_eval) \
            if self._features_url else None
        return PollingEdgeService(edge_url, api_keys, repository, interval, self._headers, passive=passive,
                                  request=request)

    # interval is in seconds: 0 polls once, otherwise it must be at least 5. if it isn't given it comes from
    # FEATUREHUB_CONNECT_INTERVAL (or the deprecated FEATUREHUB_POLL_INTERVAL, if neither FEATUREHUB_CONNECT_TYPE nor
    # FEATUREHUB_CONNECT_INTERVAL is set); with none of them it is an error, as there is no default interval.
    # passive polls only when features are read and are older than the interval, rather than on a timer
    def use_polling_edge_service(self, interval: Optional[float] = None, passive: bool = False):
        if self.is_read_only:
            log.warning("a read-only config makes no connection: polling is ignored. its store's refresh_interval is "
                        "how often it looks for changes")
            return
        if interval is None:
            interval = _env_connect_interval()
        if interval is None:
            interval = _env_legacy_poll_interval()
        if interval is None:
            raise _no_interval_error("use_polling_edge_service()")
        validate_poll_interval(interval)
        self.edge_service_provider(lambda repository, api_keys, edge_url:
                                   self._polling_service(repository, api_keys, edge_url, interval, passive))

    def new_context(self) -> ClientContext:
        repository = self.repository()
        edge_service = self.get_or_create_edge_service()

        return ClientEvalFeatureContext(repository, edge_service, self._current_edge_service) \
            if self._client_eval else \
            ServerEvalFeatureContext(repository, edge_service, self._current_edge_service, self._user_context)

    # closes the stores of these, which are in self._attachments until each is closed: an init() that is starting again
    # waits for that, or its new attachment would be closed instead
    def _close_stores(self, closing: List[_Attachment]):
        for attachment in closing:
            try:
                attachment.store.close()
            except Exception as err:
                log.error("failed to close feature store %s: %s", type(attachment.store).__name__, _error_trace(err))
            finally:
                with self._lock:
                    self._attachments = [a for a in self._attachments if a is not attachment]
                attachment.end(interrupted=True)

    # stops getting features and closes the stores. the last features can still be read, but nothing connects again (not a
    # read, nor building a context) unless init() is called
    def close(self):
        with self._lock:
            self._closed = True
            edge = self._take_edge_service()
        if edge is not None:
            self._close_edge(edge, self._is_replaced)
        with self._lock:
            closing = [_Attachment(store, closing=True) for store in self._ordered_stores()
                       if any(s is store for s in self._own_stores)]
            self._own_stores = []
            # another close() may still be closing them
            self._attachments = [a for a in self._attachments if a.closing] + closing
        self._close_stores(closing)
