# A feature store in Redis (featurehub-sdk-docs specs/feature-store.yaml redis_store): several processes share one copy
# of an environment's features. Each starts with them, and receives the updates other processes write even if its own
# FeatureHub connection fails. The keys and format are shared with the other FeatureHub SDKs (TypeScript, Dart):
#   <prefix>_<environmentId>      a JSON array of the features
#   <prefix>_<environmentId>_sha  their SHA
# Redis Cluster is not supported. Needs redis-py: install featurehub-sdk[redis].
from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import AbstractSet, Deque, Dict, List, Mapping, Optional, Tuple

try:
    import redis
except ImportError as e:  # pragma: no cover - only without the extra
    raise ImportError("featurehub_sdk.redis_store needs redis-py: install featurehub-sdk[redis]") from e

from featurehub_sdk.edge_service import _error_kind, _error_trace, _without_secrets
from featurehub_sdk.feature_snapshot import features_sha, is_version
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStore, FeatureStoreTarget, SOURCE_REDIS_STORE, is_store, \
    FeaturesReceived, FeatureReceived, FeatureDeleted, RawFeatureUpdate

log = logging.getLogger('featurehub_sdk')

# for a client the store creates, so an unreachable Redis can't hold up init() (a value in the url wins)
_SOCKET_TIMEOUT = 5.0

# seconds between checks for other processes' writes, unless given: when FeatureHub sends this process its features too,
# and when they only come from Redis (feature-store.yaml read_only.refresh.interval)
_REFRESH_INTERVAL = 300.0
_READ_ONLY_REFRESH_INTERVAL = 5.0

# how soon to look again for features a starting process still needs, while FeatureHub's update is being delivered
_SOON = 0.05

_STOP = object()
_REFRESH = object()


# the codes of Redis errors that redis-py has no class for
_ERROR_CODES = ('WRONGTYPE', 'MISCONF', 'NOREPLICAS', 'BUSY', 'UNKILLABLE', 'NOTBUSY', 'UNBLOCKED')


# what may be logged of an error: its kind and, for one that Redis answered with, its code. the text can repeat the
# command Redis was sent, password included (featurehub-protocol.yaml featurehub_edge.request_url.in_logs). redis-py
# leaves the code out of the text if it is ERR
def _redis_error(err: Optional[BaseException]) -> str:
    if type(err) is not redis.ResponseError:
        return _error_kind(err)
    code = str(err).split(' ')[0]
    return f"{_error_kind(err)} {code if code in _ERROR_CODES else 'ERR'}"


def _version(feature: dict) -> int:
    version = feature.get('version')
    return version if isinstance(version, (int, float)) and not isinstance(version, bool) else -1


# whether the repository would accept it: one without these can't be merged, or have a SHA
def _is_feature(feature) -> bool:
    return isinstance(feature, dict) and bool(feature.get('id')) and bool(feature.get('key')) and \
        bool(feature.get('type')) and is_version(feature.get('version'))


# by id if there is one: a feature made again with the same key has a new id, and is another feature
def _is_same(feature: dict, deleted: dict) -> bool:
    if deleted.get('id') is not None:
        return feature.get('id') == deleted.get('id')
    return feature.get('key') == deleted.get('key')


# stored (what Redis holds) with incoming applied (feature-store.yaml redis_store.write.merge): the features with an id
# in removed are dropped, then each incoming feature replaces an older copy (or is added), winning only if strictly
# newer. a feature only in Redis, which another process wrote, is kept
def _merge(incoming: List[dict], stored: List[dict], removed: AbstractSet[str] = frozenset()) -> List[dict]:
    merged = {f.get('id'): f for f in stored if f.get('id') not in removed}
    for f in incoming:
        held = merged.get(f.get('id'))
        if held is None or _version(f) > _version(held):
            merged[f.get('id')] = f
    return list(merged.values())


# known with one of FeatureHub's updates applied. a full set can be out of date for a feature (from a cache, say): the
# repository then keeps the newer version it holds, and so does this (feature-store.yaml
# redis_store.on_update.full_set_with_older). one with another key has been renamed, and is taken from the set
def _with_update(known: Optional[List[dict]], update: RawFeatureUpdate) -> Optional[List[dict]]:
    if isinstance(update, FeaturesReceived):
        held = {(f['id'], f['key']): f for f in known or []}
        features = [f for f in update.features if _is_feature(f)]
        # the set's comes first, so it is the one used if the versions are the same
        return [max(f, held.get((f['id'], f['key']), f), key=_version) for f in features]
    if known is None:
        return None
    if isinstance(update, FeatureReceived):
        if not _is_feature(update.feature):
            return known
        # as in a full set, what FeatureHub sent last is used if the versions are the same
        feature = update.feature
        return _merge([feature], [f for f in known if f['id'] != feature['id'] or _version(f) > _version(feature)])
    return [f for f in known if not _is_same(f, update.feature)]


class RedisFeatureStore(FeatureStore):
    """keeps the repository's features in Redis, and loads the features other processes write there.

    It refuses to attach (logging an error) without an API key, as the keys are named by the environment, and with a
    server evaluated key, as features evaluated for one context must not be shared. After attaching, every Redis
    operation runs on the store's own thread, one at a time and in order. Writes use optimistic locking (WATCH/MULTI),
    tried up to retry_update_count times, backoff seconds apart. Every refresh_interval seconds (300 unless given) it
    checks for other processes' writes. In a read-only config (FeatureHubConfig.read_only) that is all it does, every 5
    seconds unless given: it never writes, and only sends commands that read. If Redis can't be reached it logs that and
    carries on, trying again with each update and refresh. Its thread doesn't survive a fork: create the store in the process that uses it."""

    @_without_secrets
    def __init__(self, client: Optional[redis.Redis] = None, url: Optional[str] = None, prefix: str = 'featurehub',
                 backoff: float = 0.5, retry_update_count: int = 10, refresh_interval: Optional[float] = None):
        if refresh_interval is not None and not 0 < refresh_interval < float('inf'):
            raise ValueError(f"refresh_interval must be more than 0 seconds, not {refresh_interval!r}")
        self._owns_client = client is None
        if client is None:
            try:
                client = redis.Redis.from_url(url or 'redis://localhost:6379', socket_connect_timeout=_SOCKET_TIMEOUT,
                                              socket_timeout=_SOCKET_TIMEOUT)
            except ValueError:  # its error can have the URL in it, and so its password
                raise ValueError("the redis url is not valid") from None
        self._client = client
        self._prefix = prefix
        self._backoff = backoff
        self._retry_update_count = retry_update_count
        self._refresh_interval = refresh_interval if refresh_interval is not None else _REFRESH_INTERVAL
        self._given_refresh_interval = refresh_interval
        self._read_only = False
        self._queue: queue.Queue = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._remove_listener = None
        self._repository = None
        self._features_key = ''
        self._sha_key = ''
        # held during every Redis operation, so they run one at a time even if refresh() is called on another thread
        self._operation = threading.RLock()
        # what to log once it is released, as a logger may wait for another thread that uses this store
        self._problems: Deque[tuple] = deque()
        # of the features last read from Redis or written there; None while the repository lacks something Redis has,
        # so that the next refresh gives it that (feature-store.yaml redis_store.write.undelivered)
        self._last_sha: Optional[str] = None
        # the features this store last read from Redis or wrote there: what a full set's missing features are judged
        # against (feature-store.yaml redis_store.last_features). None before there are any
        self._last_features: Optional[List[dict]] = None
        # the features found by the last write that failed, while none had been read before that. if Redis is emptied they
        # are not written back at older versions (never_filled)
        self._seen: Optional[List[dict]] = None
        # counts the reads and writes: features that were read before the last one are not given to the repository. changed
        # holding self._updates
        self._latest = 0
        # how many read-only refreshes are giving the repository what they read, and whether any were at the same time
        self._giving = 0
        self._overlapped = False
        # whether this process has ever read features from Redis, even if the write that read them then failed
        # (feature-store.yaml redis_store.attach.on_error.never_filled)
        self._found = False
        # the stored features the write in progress has found and would remove, which may be newer than any seen before
        self._removing: List[dict] = []

        # the rest changes as FeatureHub's updates arrive, on the thread that delivers them
        self._updates = threading.Lock()
        # the features this process has, whether or not they reached Redis: None until there is a full set, from
        # FeatureHub or loaded from Redis (feature-store.yaml redis_store.known_features)
        self._known: Optional[List[dict]] = None
        # known has been a full set from FeatureHub, not only one loaded from Redis
        self._known_from_featurehub = False
        # FeatureHub's updates that are waiting to be written, the one being written included
        self._waiting: Deque[RawFeatureUpdate] = deque()
        # the features as FeatureHub last sent them, by id: a stored copy at the same version may be from before a rename
        # or a change of type (feature-store.yaml redis_store.refresh_keeps_renames)
        self._sent: Dict[str, dict] = {}
        # what FeatureHub sent whose write was given up, which a refresh must not undo (feature-store.yaml
        # redis_store.write_given_up): features, and the ids of removed ones with the version last seen
        self._unwritten: List[dict] = []
        self._unremoved: Dict[str, float] = {}
        # features read before there was a full set were not given to the repository, as an update was on its way
        self._refresh_soon = False
        # what Redis holds has been read, and compared with what FeatureHub had sent before that
        # (feature-store.yaml redis_store.attach.like_attaching)
        self._caught_up = False
        # the first of _waiting is being written
        self._applying = False

        self._attached = False
        self._reachable = False
        self._closing = threading.Event()
        # the first read of Redis has finished, whether or not it worked. guards _thread too
        self._loading = threading.Condition()
        self._loaded = False
        self._starting = False

    @property
    def features_key(self) -> str:
        return self._features_key

    @property
    def sha_key(self) -> str:
        return self._sha_key

    @property
    def connected(self) -> bool:
        return self._attached and self._reachable

    def check_read_only(self) -> None:
        pass  # it can be the only source

    async def attach(self, target: FeatureStoreTarget) -> None:
        if self._closing.is_set():
            raise FeatureStoreRefusedError("a closed redis feature store can't be attached again: create a new one")
        if not target.api_key:
            raise FeatureStoreRefusedError("the redis feature store needs an API key, as its keys are named by the "
                                           "environment: not attached")
        if not target.client_evaluated:
            raise FeatureStoreRefusedError("the redis feature store can't share the features of a server evaluated key "
                                           "(evaluated for one context): not attached")
        if target.several_api_keys:
            raise FeatureStoreRefusedError("the redis feature store holds one environment's features, so it can't be "
                                           "used with several API keys: not attached")
        with self._loading:
            started, self._starting = self._starting, True
            if not started:
                self._repository = target.repository
        if self._repository is not target.repository:
            raise FeatureStoreRefusedError("the redis feature store is another config's: create one for each config. not "
                                           "attached")
        if not started:
            self._begin(target)
        await self._first_read()

    # starts the store's thread, which reads the features first. it carries on if attach() is cancelled, and a second
    # attach() waits for the same read
    def _begin(self, target: FeatureStoreTarget):
        self._features_key = f"{self._prefix}_{target.environment_id}"
        self._sha_key = f"{self._features_key}_sha"
        if target.read_only:
            self._read_only = True
            if self._given_refresh_interval is None:
                self._refresh_interval = _READ_ONLY_REFRESH_INTERVAL
        else:
            self._follow()
        thread = threading.Thread(target=self._run, name='featurehub-redis-store', daemon=True)
        with self._loading:
            if self._closing.is_set():
                return
            try:
                thread.start()
                self._thread = thread
            except Exception:  # no more threads: another attach() can try again
                self._starting = False
                if self._remove_listener is not None:
                    self._remove_listener()
                    self._remove_listener = None
                raise

    # waits on another thread, which is let go if this is cancelled
    async def _first_read(self):
        abandoned = False

        def wait():
            with self._loading:
                self._loading.wait_for(lambda: self._loaded or abandoned or self._closing.is_set())
        try:
            await asyncio.to_thread(wait)
        except asyncio.CancelledError:
            with self._loading:
                abandoned = True
                self._loading.notify_all()
            raise

    def _follow(self):
        # before reading from Redis: FeatureHub may answer first and, when streaming, sends its full set only once.
        # what arrives meanwhile is queued, and written once the thread starts
        self._remove_listener = self._repository.register_raw_update_listener(self._on_update)

    # loads the stored features. if a single update from FeatureHub came first, they are loaded once it is written
    def _start(self):
        self.refresh()
        while self._refresh_soon and not self._closing.is_set():
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return  # still being delivered: the store's thread looks again
            if item is _STOP:  # closed meanwhile: it is for _run()
                self._queue.put(item)
                self._queue.task_done()
                return
            self._handle(item)
            self.refresh()

    # stops following FeatureHub's updates. those already received are written first, without waiting between attempts
    def close(self) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        if self._remove_listener is not None:
            self._remove_listener()
            self._remove_listener = None
        self._attached = False
        with self._loading:
            thread, self._thread = self._thread, None
            loaded = self._loaded
            self._loading.notify_all()
        if thread is None:
            self._close_client()
            return
        self._queue.put(_STOP)
        # a listener told of a refresh may close the config. a Redis that hasn't answered yet isn't waited for
        if loaded and thread is not threading.current_thread():
            thread.join(timeout=5)

    def _close_client(self):
        if self._owns_client:
            self._client.close()

    # only FeatureHub's own features are shared: not those this store loaded, which would be written straight back, nor
    # another store's (a local YAML file, say)
    def _on_update(self, update: RawFeatureUpdate) -> None:
        if is_store(update.source):
            return
        with self._updates:
            if self._known is None and isinstance(update, FeaturesReceived):
                # single features that came before the first full set are this process's too (feature-store.yaml
                # redis_store.on_update.before_a_full_set)
                self._known = list(self._sent.values())
            before = self._known or []
            if isinstance(update, FeatureReceived) and not _is_feature(update.feature):
                return
            self._known = _with_update(self._known, update)
            if isinstance(update, FeaturesReceived):
                update = FeaturesReceived(self._known, update.source)
                self._known_from_featurehub = True
                self._unwritten = []
                self._sent = {f['id']: f for f in self._known}
                self._sent_again(self._known)
            elif isinstance(update, FeatureReceived):
                if _version(update.feature) >= _version(self._sent.get(update.feature['id'], {})):
                    self._sent[update.feature['id']] = update.feature
                self._sent_again([update.feature])
            elif isinstance(update, FeatureDeleted):
                self._unwritten = [f for f in self._unwritten if not _is_same(f, update.feature)]
                self._sent = {i: f for i, f in self._sent.items() if not _is_same(f, update.feature)}
            held = {f['id'] for f in self._known or []}
            self._waiting.append(update)
            # with what this process had that the update removes, which may be newer than what Redis has
            self._queue.put((update, [f for f in before if f['id'] not in held]))

    _on_update._quick = True  # called at once, never after an application's listeners

    # must be called holding self._updates
    def _sent_again(self, features: List[dict]):
        for f in features:
            self._unremoved.pop(f['id'], None)

    # the store's thread: every Redis operation after attaching is made here, in order
    def _run(self):
        try:
            self._start()
        except Exception as err:
            log.error("failed to read features from redis, carrying on without them: %s", _redis_error(err))
        with self._loading:
            self._loaded = True
            self._attached = not self._closing.is_set()
            self._loading.notify_all()
        next_refresh = time.monotonic() + self._refresh_interval
        while True:
            if self._refresh_soon:
                next_refresh = min(next_refresh, time.monotonic() + _SOON)
            try:
                item = self._queue.get(timeout=max(next_refresh - time.monotonic(), 0))
            except queue.Empty:
                item = _REFRESH
            if item is _STOP:
                self._close_client()
                return
            if item is _REFRESH:
                next_refresh = time.monotonic() + self._refresh_interval
                try:
                    self.refresh()
                except Exception as err:
                    log.error("failed to refresh features from redis: %s", _redis_error(err))
                continue
            self._handle(item)

    def _handle(self, item):
        try:
            self._apply(*item)
        except Exception as err:
            log.error("featurehub redis store failed: %s", _error_trace(err))
        finally:
            self._queue.task_done()

    # waits until every update given to the store so far has been written, or given up (for tests, and before shutting
    # down)
    def flush(self) -> None:
        if self._thread is not None:
            self._queue.join()

    @staticmethod
    def _text(value) -> Optional[str]:
        return value.decode('utf-8') if isinstance(value, bytes) else value

    def _get(self, key: str) -> Optional[str]:
        return self._text(self._client.get(key))

    # the features Redis holds, or None if there are none (or they can't be read)
    def _read_features(self, client=None) -> Optional[List[dict]]:
        return self._decode((client or self._client).get(self._features_key))

    def _decode(self, data) -> Optional[List[dict]]:
        if not data:
            return None
        try:
            features = json.loads(data)
        except ValueError:
            features = None
        if isinstance(features, list):
            valid = [f for f in features if _is_feature(f)]
            # entries with nothing valid among them are damage, not an empty set (feature-store.yaml repository_rules
            # store-set-with-nothing-valid)
            if valid or not features:
                self._found = True
                return valid
        self._problems.append(("ignoring unreadable features in redis key %s", self._features_key))
        return None

    # the sha and features in Redis, or None if there are none or they are the ones last seen
    def _read_if_new(self) -> Optional[Tuple[str, List[dict]]]:
        sha = self._get(self._sha_key)
        if not sha or sha == self._last_sha:
            return None
        # together, so that they belong together: another process may have written since
        stored = self._client.mget(self._sha_key, self._features_key)
        sha, features = self._text(stored[0]), self._decode(stored[1])
        return None if not sha or features is None else (sha, features)

    # loads the features another process wrote, if any. it only reads: what Redis has lost is written by FeatureHub's
    # next update, as a process that has been disconnected may hold features that have since been deleted. only a set that
    # Redis has never had, as far as this process knows, is written
    def refresh(self):
        if self._read_only:
            while self._refresh_read_only():
                pass
            return
        # once more after a write that found that another process had stored something
        while self._refresh_once():
            pass

    # one Redis operation at a time. never used inside another
    @contextmanager
    def _operating(self):
        try:
            with self._operation:
                yield
        finally:
            while True:
                try:
                    problem = self._problems.popleft()
                except IndexError:
                    break
                log.error(*problem)

    # returns whether to refresh again, for what a write found
    def _refresh_once(self) -> bool:
        with self._operating():
            self._refresh_soon = False
            try:
                stored = self._read_if_new()
            except redis.RedisError:
                self._reachable = False
                raise
            self._reachable = True
            if self._closing.is_set():
                return False
            if not self._caught_up:
                with self._updates:
                    if not self._known_from_featurehub:
                        self._caught_up = True
                    behind = self._known_from_featurehub and not self._waiting
                # a first read that found nothing is one too: what is there by the next try is another process's, and
                # isn't removed
                if self._last_features is None and (stored is not None or not self._caught_up):
                    self._last_features = stored[1] if stored is not None else []
                # attaching couldn't read Redis, or write, and FeatureHub's full set has come. until that is written
                # nothing is loaded (feature-store.yaml redis_store.attach.on_error.first_write_given_up)
                if behind:
                    return self._write([]) and self._last_sha is None  # with what other processes have added
            if stored is None:
                return self._write_never_filled()
            sha, features = stored
            if self._caught_up:
                self._last_features = features
            with self._updates:
                current = self._as_sent(_merge(self._unwritten, self._without_unremoved(features)))
                self._latest += 1
                this = self._latest
            # until the repository has them. another thread that finds Redis as it was before them has to read it too, so that
            # these don't replace that
            self._last_sha = None
        # without holding self._operation, as it tells listeners.
        # not if FeatureHub has sent something since, which these would replace. writing that finds whether these
        # have anything the repository doesn't
        if self._repository.notify_stored_features(current, SOURCE_REDIS_STORE, lambda: self._is_waiting(current, this)):
            with self._operating():
                if self._latest == this:
                    self._last_sha = sha
        else:
            # with no full set yet, a starting process is waiting for these
            with self._updates:
                self._refresh_soon = self._known is None
        return False

    # Redis was empty when it was first read, and writing the full set FeatureHub has sent since was given up: tries again,
    # with what is known by now. never once this process has seen features there, which may have been deleted since
    # (feature-store.yaml redis_store.attach.on_error.never_filled). returns whether another process stored its own first
    def _write_never_filled(self) -> bool:
        with self._updates:
            if self._found or self._last_features is not None or not self._known_from_featurehub or self._waiting:
                return False
            features = list(self._known)
        return self._write(features) and self._last_sha is None

    # feature-store.yaml read_only.refresh. Redis failing, or having lost its features, leaves those held as they are
    # returns whether to refresh again, as an older read may have replaced a newer one
    def _refresh_read_only(self) -> bool:
        with self._operating():
            try:
                stored = self._read_if_new()
            except redis.RedisError:
                self._reachable = False
                raise
            self._reachable = True
            if stored is None or self._closing.is_set():
                return False
            sha, features = stored
            self._latest += 1
            this = self._latest
            self._last_sha = None  # as _refresh_once() does
            self._giving += 1
            self._overlapped = self._overlapped or self._giving > 1
        # the only source, so it replaces what is held, whatever the versions. not if another thread has read it since
        try:
            if isinstance(self._repository, FeatureHubRepository):
                self._repository.replace_features(features, SOURCE_REDIS_STORE, lambda: self._latest != this)
            else:  # a repository of your own
                replace = getattr(self._repository, 'replace_features', None) or \
                    (lambda *given: self._repository.notify('features', *given))
                replace(features, SOURCE_REDIS_STORE)
        finally:
            with self._operating():
                self._giving -= 1
                last = self._giving == 0
                overlapped = self._overlapped and not isinstance(self._repository, FeatureHubRepository)
                if last:
                    self._overlapped = False
        with self._operating():
            if overlapped:  # one of your own can't check that: any of them may have been the last to give it its features
                return last
            if self._latest == this:
                self._last_sha = sha
        return False

    # whether FeatureHub's updates are waiting to be written. if not, the repository is about to be given features, so
    # they are known: changed here, as no update can reach the repository in between
    # number is that of the read that found them
    def _is_waiting(self, features: List[dict], number: int) -> bool:
        with self._updates:
            if self._waiting or self._latest != number:
                return True
            self._known = features
            return False

    # must be called holding self._updates. a copy newer than the one that was removed has been made again
    def _without_unremoved(self, features: List[dict]) -> List[dict]:
        return [f for f in features if f['id'] not in self._unremoved or _version(f) > self._unremoved[f['id']]]

    # must be called holding self._updates. what FeatureHub has sent this process stays as it was sent, unless the stored
    # copy is newer
    def _as_sent(self, features: List[dict]) -> List[dict]:
        return [self._sent[f['id']] if f['id'] in self._sent and _version(self._sent[f['id']]) == _version(f) else f
                for f in features]

    # gone: the features this process had before the update which it removes
    def _apply(self, update: RawFeatureUpdate, gone: List[dict]):
        incoming: List[dict] = []
        removed: List[dict] = []  # as last seen
        deleted: Optional[dict] = None
        # what this process had of FeatureHub's that a full set leaves out, by id: it goes even if another process stored
        # it since, unless that one is newer, as it has then been made again
        received: Dict[str, float] = {}
        with self._operating():
            last = self._last_features or []
            if isinstance(update, FeaturesReceived):
                # the features this process last saw in Redis that the set leaves out no longer exist; one another
                # process added since is not among them, so it is kept
                incoming = [f for f in update.features if _is_feature(f)]
                ids = {f['id'] for f in incoming}
                removed = [f for f in last if f['id'] not in ids]
                in_last = {f['id'] for f in last}
                received = {f['id']: _version(f) for f in gone if f['id'] not in in_last}
            elif isinstance(update, FeatureReceived):
                incoming = [update.feature]
            else:
                deleted = update.feature
                # by id as well, if this process had it: another's copy may have the key it had before it was renamed
                removed = [f for f in last if _is_same(f, deleted)] + gone
                if deleted.get('id') is not None:
                    removed.append(deleted)
            self._removing = []
            self._applying = True
            written = False
            try:
                written = self._write(incoming, {f['id'] for f in removed}, deleted, received)
            finally:
                self._applying = False
                with self._updates:
                    self._waiting.popleft()
                    if not written:
                        self._latest += 1  # what a refresh has read, and not yet given the repository, is without it
                        self._remember_given_up(incoming, removed + gone + self._removing)

    # must be called holding self._updates. leaves out what a later update has already changed back
    def _remember_given_up(self, incoming: List[dict], removed: List[dict]):
        known = None if self._known is None else {f['id'] for f in self._known}
        self._unwritten = _merge([f for f in incoming if known is None or f['id'] in known], self._unwritten)
        kept = {f['id'] for f in self._unwritten} | (known or set())
        for f in removed:
            if f['id'] not in kept:
                self._unremoved[f['id']] = max(_version(f), self._unremoved.get(f['id'], -1))

    # tries until it succeeds: another process may write at the same time, or the connection drop. returns whether it
    # did: if not, a refresh must not undo the update (feature-store.yaml redis_store.write)
    def _write(self, incoming: List[dict], removed: AbstractSet[str] = frozenset(),
               deleted: Optional[dict] = None, received: Mapping[str, float] = {}) -> bool:
        error: Optional[Exception] = None
        for attempt in range(self._retry_update_count):
            if attempt > 0:
                self._closing.wait(self._backoff)
            try:
                written = self._write_once(incoming, removed, deleted, received)
                self._reachable = True
                return written
            except redis.WatchError as err:  # another process wrote in between
                error = err
            except redis.RedisError as err:
                self._reachable = False
                error = err
                if self._closing.is_set():
                    break
        self._problems.append(("gave up writing features to redis: %s", _redis_error(error)))
        return False

    # merges incoming into what Redis holds, without the removed ids or the deleted feature. returns False if there is
    # nothing to merge it into yet, when it is not written
    def _write_once(self, incoming: List[dict], removed: AbstractSet[str], deleted: Optional[dict],
                    received: Mapping[str, float]) -> bool:
        with self._client.pipeline() as pipe:
            pipe.watch(self._sha_key)
            current = pipe.get(self._sha_key)
            current = current.decode('utf-8') if isinstance(current, bytes) else current
            stored = self._read_features(pipe) if current else None
            with self._updates:
                if not self._caught_up and self._known_from_featurehub:
                    # the first write: as attaching does, with everything FeatureHub has sent. what it leaves out is
                    # judged from the first read, as other processes may have added features since
                    if self._last_features is None:
                        self._last_features = stored or []
                    incoming = _merge(incoming, self._known)
                    known = {f['id'] for f in self._known}
                    removed = removed | {f['id'] for f in self._last_features if f['id'] not in known}
            removed = removed | {f['id'] for f in stored or [] if _version(f) <= received.get(f['id'], -1)}
            self._removing += [f for f in stored or []
                               if f['id'] in removed or (deleted is not None and _is_same(f, deleted))]
            if stored is not None and self._last_features is None:
                self._seen = stored
            with self._updates:
                base = stored
                if base is None:  # Redis has nothing, or has lost it (the sha can outlive its features)
                    base = self._known if self._known is not None else self._last_features
                    if self._known is not None and self._last_features is None and self._seen is not None:
                        # what a full set leaves out isn't there either, unless it has been made again
                        seen = [f for f in self._seen if _version(f) > received.get(f['id'], -1)]
                        base = self._as_sent(_merge(self._known, seen))
                if base is not None:
                    base = self._without_unremoved(base)
            if base is None:
                # never a lone feature as the whole set: a process that starts later would take it for every feature
                pipe.unwatch()
                return False
            if deleted is not None:
                removed = removed | {f['id'] for f in base if _is_same(f, deleted)}
            to_write = _merge(incoming, base, removed)
            sha = features_sha(to_write)
            if stored is not None and current == sha:  # nothing changes: ours are the same, or all older
                pipe.unwatch()
            else:
                pipe.multi()
                pipe.set(self._sha_key, sha)
                pipe.set(self._features_key, json.dumps(to_write))
                pipe.execute()
        # merged with what another process wrote, it may have features the repository has not been given
        self._last_sha = sha if self._repository.features_sha == sha else None
        self._last_features = to_write
        versions = {f['id']: _version(f) for f in to_write}
        with self._updates:
            self._unwritten = [f for f in self._unwritten if versions.get(f['id'], -1) < _version(f)]
            self._unremoved = {}
            self._caught_up = True
            self._latest += 1
            # what to write if Redis loses it: without what other processes removed, and with what they added. what
            # FeatureHub has sent since still counts (feature-store.yaml redis_store.write.known_after_a_write)
            known = self._as_sent(_merge(self._unwritten, to_write))
            for update in list(self._waiting)[1 if self._applying else 0:]:
                known = _with_update(known, update)
            self._known = known
        return True
