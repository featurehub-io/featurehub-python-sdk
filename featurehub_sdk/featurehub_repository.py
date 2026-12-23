import copy
import logging
import threading
from typing import Any, Callable, Optional, List, Dict, Tuple

from featurehub_sdk.client_context import InternalFeatureRepository, ClientContext, Applied, RolloutStrategy, \
    Readiness, map_evaluation_context
from featurehub_sdk.feature_snapshot import FeatureSnapshot, are_strategies, features_sha, is_version, \
    snapshot_sha, etag_for
from featurehub_sdk.client_context import x_featurehub_header
from featurehub_sdk.feature_store import SOURCE_FEATUREHUB, SOURCE_REDIS_STORE, STORE_SOURCES, FeaturesReceived, FeatureReceived, FeatureDeleted, \
    RawFeatureUpdate
from featurehub_sdk.fh_state_base_holder import FeatureStateHolder
from featurehub_sdk.interceptors import ValueInterceptor, InterceptorValue
from featurehub_sdk.strategy_matchers import ApplyFeature

log = logging.getLogger('featurehub_sdk')

ReadinessListener = Callable[[Readiness], None]
EventListener = Callable[[], None]
RawUpdateListener = Callable[[RawFeatureUpdate], None]
# (held, incoming): whether an incoming feature replaces the held one with its key even if its version is lower
Replaces = Callable[[dict, dict], bool]


def _never(held: dict, incoming: dict) -> bool:
    return False


def _always(held: dict, incoming: dict) -> bool:
    return True


def _another_feature(held: dict, incoming: dict) -> bool:
    ids = held.get('id'), incoming.get('id')
    return None not in ids and ids[0] != ids[1]

# the fields a feature evaluated for a context keeps (feature-snapshot-protocol.yaml server.evaluation.with_context)
_EVALUATED_FIELDS = ('id', 'key', 'l', 'version', 'type', 'fp', 'environmentId')


# whether it has what a feature must have: without a key, a version and a type it isn't one, and with strategies that
# aren't any it can't be evaluated
def _is_valid(feature: Any) -> bool:
    if not isinstance(feature, dict) or not feature.get('key') or not feature.get('type'):
        return False
    return is_version(feature.get('version')) and are_strategies(feature.get('strategies'))


# the valid features of a full set, one for each key. a key is there twice, with different ids, if several API keys'
# environments both have it: the highest version is taken (the last of equal ones), or each would replace the other on
# every poll. a shared store has one environment's features, and appends what it adds, so there the last is the one that
# was made again (featurehub-protocol.yaml repository.update_rule_other_feature)
def _one_for_each_key(features: List[Any], shared_store: bool) -> List[dict]:
    chosen: Dict[str, dict] = {}
    for feature in features:
        if _is_valid(feature):
            other = chosen.get(feature['key'])
            if other is None or feature['version'] >= other['version'] or \
                    (shared_store and _another_feature(other, feature)):
                chosen[feature['key']] = feature
    return list(chosen.values())


class FeatureHubRepository(InternalFeatureRepository):
    features: Dict[str, FeatureStateHolder] # do we need this to be private and expose it as a getter method?
    _readiness: Readiness
    _environment_stale: bool
    _connection_failed: bool
    _had_features: bool
    _lock: threading.RLock
    _readiness_listeners: List[ReadinessListener]
    _connection_failed_listeners: List[EventListener]
    _environment_stale_listeners: List[EventListener]
    _interceptors: List[Tuple[ValueInterceptor, bool]]
    _raw_update_listeners: List[RawUpdateListener]
    _strategy_matcher: ApplyFeature

    def __init__(self, apply_features: Optional[ApplyFeature] = None):
        self._strategy_matcher = apply_features if apply_features is not None else ApplyFeature()
        self._interceptors = []
        self.features = {}
        self._readiness = Readiness.NotReady
        self._environment_stale = False
        # the connection updating the repository has permanently failed (separate from readiness)
        self._connection_failed = False
        # a full set of features has been received, so a failure can no longer make readiness Failed
        self._had_features = False
        # notifications come from the edge service's thread while the application reads and listens on others
        self._lock = threading.RLock()
        self._readiness_listeners = []
        self._connection_failed_listeners = []
        self._environment_stale_listeners = []
        self._raw_update_listeners = []
        # FeatureHub's updates that have been applied, but whose raw update listeners have not all been told yet
        self._raw_updates_in_flight = 0
        self._features_changed_listeners: List[Callable[[List[str]], None]] = []
        self._feature_listeners: Dict[str, list] = {}
        # while a notification is applied: (key, whether its value or lock changed) for each feature it changed
        self._changes: List[Tuple[str, bool]] = []

    def apply(self, strategies: List[RolloutStrategy], key: str, feature_id: str, context: ClientContext) -> Applied:
        return self._strategy_matcher.apply(strategies, key, feature_id, context)

    # source says where the features came from (feature_store.SOURCE_*), so a feature store can ignore its own
    def notify(self, status: str, data: Optional, source: str = SOURCE_FEATUREHUB):
        # a feature's id never changes, so in a full set from the source one with a held feature's key and another id is
        # another feature: the held one was deleted, and one made again starts from a low version. a store's set may be
        # out of date, and a single feature may be a late update to the old one, so there the versions decide
        # (featurehub-protocol.yaml repository.update_rule_other_feature)
        replaces = _another_feature if source not in STORE_SOURCES else _never
        self.__notify(status, data, source, replaces=replaces)

    # for a store that is the only source (a read-only config): its full set replaces what is held, whatever the
    # versions and ids (feature-store.yaml read_only.repository.full_sets)
    def replace_features(self, features: List[dict], source: str) -> None:
        self.__notify('features', features, source, replaces=_always)

    # for a feature store: applies its full set unless FeatureHub has sent something the store has not handled yet,
    # which the set could undo (feature-store.yaml refresh_must_not_replace_newer): an update whose listeners are still
    # being told, or one the store says is waiting. checked and applied in one step. returns whether it was applied
    def notify_stored_features(self, features: List[dict], source: str, waiting: Callable[[], bool]) -> bool:
        return self.__notify('features', features, source, lambda: self._raw_updates_in_flight > 0 or waiting())

    def __notify(self, status: str, data: Optional, source: str, unless: Optional[Callable[[], bool]] = None,
                 replaces: Replaces = _never) -> bool:
        raw = self.__raw_update(status, data, source)
        in_flight = 1 if raw is not None and source == SOURCE_FEATUREHUB else 0
        with self._lock:
            if unless is not None and unless():
                return False
            before = self._readiness
            had_features = self._had_features
            events = []
            self._changes = []
            broadcast = self.__apply_notification(status, data, events, replaces, source)
            after = self._readiness
            changes, self._changes = self._changes, []
            self._raw_updates_in_flight += in_flight
            # those told are the ones there now: one added later is given the readiness as it is by then
            readiness_listeners = list(self._readiness_listeners) if broadcast or after != before else []
        try:
            # listeners are called once the change is complete, outside the lock, so they see a consistent repository.
            # readiness first: a listener told the connection failed can rely on readiness already being Stale or Failed
            self.__call_listeners(readiness_listeners, after)
            for listeners in events:
                self.__call_listeners(listeners)
            self.__tell_changes(changes, status != 'features' or had_features)
            if raw is not None:
                self.__call_listeners(self._raw_update_listeners, raw)
        finally:
            with self._lock:
                self._raw_updates_in_flight -= in_flight
        return True

    # feature listeners for each feature whose value or lock changed; repository listeners with every key that changed,
    # except for the first full set (readiness tells that)
    def __tell_changes(self, changes: List[Tuple[str, bool]], tell_repository: bool):
        if not changes:
            return
        with self._lock:
            per_feature = [(self.features[key], list(self._feature_listeners.get(key, ())))
                           for key, value_changed in changes if value_changed and key in self._feature_listeners]
        for holder, listeners in per_feature:
            for listener in listeners:
                self.__call_listener(listener, holder)
        if tell_repository:
            keys = list(dict.fromkeys(key for key, _ in changes))
            self.__call_listeners(self._features_changed_listeners, keys)

    # listener(feature) is called when that feature's value or lock changes: from a full set, a single feature, a
    # delete or a context change (and when it first arrives). returns a function that removes it
    def register_feature_listener(self, key: str, listener: Callable[[Any], None]) -> Callable[[], None]:
        with self._lock:
            listeners = self._feature_listeners.setdefault(key, [])
        self.feature(key)
        return self.__add_listener(listeners, listener)

    # listener(keys) is called with the keys of the features that changed (added, removed, or a new version, value,
    # lock, strategy or type) whenever a full set after the first, a single feature or a delete changes anything.
    # readiness is not a change notification: a poll that changes nothing broadcasts nothing
    def register_features_changed_listener(self, listener: Callable[[List[str]], None]) -> Callable[[], None]:
        return self.__add_listener(self._features_changed_listeners, listener)

    @staticmethod
    def __raw_update(status: str, data, source: str) -> Optional[RawFeatureUpdate]:
        if status == 'features' and isinstance(data, list):
            return FeaturesReceived([f for f in data if isinstance(f, dict)], source)
        if status == 'feature' and isinstance(data, dict):
            return FeatureReceived(data, source)
        if status in ('delete_feature', 'deleteFeature') and isinstance(data, dict):
            return FeatureDeleted(data, source)
        return None

    # must be called holding self._lock. returns True if readiness is to be broadcast even if it hasn't changed, and
    # adds the listener lists for any events raised to events
    def __apply_notification(self, status: str, data: Optional, events: list, replaces: Replaces,
                             source: str) -> bool:
        if status in ('failed', 'failure'):
            # the connection has permanently failed. before any features readiness is Failed; after them it is Stale
            # and the last features keep being served
            if self._connection_failed:
                return False
            self._connection_failed = True
            events.append(list(self._connection_failed_listeners))
            if not self._had_features:
                if self._readiness == Readiness.NotReady:
                    self._readiness = Readiness.Failed
            elif self._readiness == Readiness.Ready:
                self._readiness = Readiness.Stale
            return False

        if data is None:  # includes bye: the connection is being re-established, nothing changes
            return False

        if status == 'features':
            if not isinstance(data, list):  # not a full set, so nothing is removed and readiness doesn't change
                log.error("ignoring featurehub features that are not a list: %r", data)
                return False
            self.__update_features(_one_for_each_key(data, source == SOURCE_REDIS_STORE), replaces)
            self._had_features = True
            if self._readiness == Readiness.NotReady:
                self._readiness = Readiness.Ready
            elif self._readiness == Readiness.Stale and not (self._connection_failed or self._environment_stale):
                # e.g. a context change's features have arrived. once the connection has failed or the environment
                # is stale nothing will bring the features up to date, so it stays Stale
                self._readiness = Readiness.Ready
            # readiness is broadcast only when it changes (the first Ready, and Stale -> Ready): it is not a change
            # notification (see register_features_changed_listener)
            return False
        elif status == 'feature':
            self.__update_feature_state(data)
        elif status in ('delete_feature', 'deleteFeature'):
            self._delete_feature(data)
        return False

    def mark_environment_stale(self):
        with self._lock:
            if self._environment_stale:
                return
            self._environment_stale = True
            changed = self._readiness == Readiness.Ready
            if changed:
                self._readiness = Readiness.Stale
            readiness_listeners = list(self._readiness_listeners) if changed else []
            listeners = list(self._environment_stale_listeners)
        self.__call_listeners(readiness_listeners, Readiness.Stale)
        self.__call_listeners(listeners)

    # for a config that is started again after it was closed: its new connection hasn't failed, nor said that the
    # environment is stale, so features from it can make the repository Ready again. the features held stay. returns
    # what tells the listeners, if readiness changed
    def new_connection(self) -> Callable[[], None]:
        with self._lock:
            self._connection_failed = self._environment_stale = False
            changed = self._readiness == Readiness.Failed
            if changed:
                self._readiness = Readiness.NotReady
            listeners = list(self._readiness_listeners) if changed else []
        return lambda: self.__call_listeners(listeners, Readiness.NotReady)

    # listener is called with the new readiness whenever it changes, and each time a full set of features leaves it
    # Ready. it is called at once with the current readiness. returns a function that removes the listener
    def register_readiness_listener(self, listener: ReadinessListener) -> Callable[[], None]:
        with self._lock:  # in one step, so no change is missed in between
            remove = self.__add_listener(self._readiness_listeners, listener)
            told = self._readiness
        self.__call_listener(listener, told)
        while told != self._readiness:  # it changed meanwhile, and may have been told of that first
            told = self._readiness
            self.__call_listener(listener, told)
        return remove

    # listener is called once, when the connection updating the repository permanently fails (e.g. the API key was
    # rejected); at once if it already has. returns a function that removes the listener
    def register_connection_failed_listener(self, listener: EventListener) -> Callable[[], None]:
        return self.__add_event_listener(self._connection_failed_listeners, listener, lambda: self._connection_failed)

    # listener is called once, when FeatureHub says the environment is stale and will send no more updates; at once if
    # it already has. returns a function that removes the listener
    def register_environment_stale_listener(self, listener: EventListener) -> Callable[[], None]:
        return self.__add_event_listener(self._environment_stale_listeners, listener, lambda: self._environment_stale)

    # listener is called with every feature change as it arrives (FeaturesReceived, FeatureReceived or FeatureDeleted,
    # with its source), after the repository has applied it. feature stores follow these. it is called on the thread
    # that delivered the change, so it must return quickly. returns a function that removes the listener
    def register_raw_update_listener(self, listener: RawUpdateListener) -> Callable[[], None]:
        return self.__add_listener(self._raw_update_listeners, listener)

    # waits (blocking) until features have been received or the connection has failed before any, for up to timeout
    # seconds (None waits for ever), and returns the readiness then
    def wait_for_ready(self, timeout: Optional[float] = None) -> Readiness:
        arrived = threading.Event()
        remove = self.register_readiness_listener(
            lambda readiness: arrived.set() if readiness != Readiness.NotReady else None)
        try:
            arrived.wait(timeout)
        finally:
            remove()
        return self._readiness

    def __add_event_listener(self, listeners: list, listener: EventListener, happened: Callable[[], bool]):
        with self._lock:  # in one step, so it is told exactly once
            already = happened()
            remove = self.__add_listener(listeners, listener)
        if already:
            self.__call_listener(listener)
        return remove

    def __add_listener(self, listeners: list, listener) -> Callable[[], None]:
        with self._lock:
            listeners.append(listener)

        def remove():
            with self._lock:
                if listener in listeners:
                    listeners.remove(listener)

        return remove

    def __call_listeners(self, listeners: list, *args):
        with self._lock:
            listeners = list(listeners)  # a listener may add or remove listeners
        for listener in listeners:
            self.__call_listener(listener, *args)

    @staticmethod
    def __call_listener(listener, *args):
        try:
            listener(*args)
        except Exception:
            # one failing listener mustn't stop the others, or the edge service delivering the change
            log.exception("featurehub repository listener failed")

    @property
    def environment_stale(self) -> bool:
        return self._environment_stale

    @property
    def connection_failed(self) -> bool:
        return self._connection_failed

    @property
    def readiness(self) -> Readiness:
        return self._readiness

    def _delete_feature(self, data: dict):
        if not isinstance(data, dict):
            return
        feat = self.__deleted(data)
        if feat:
            feat.set_feature_state(None)
            self._changes.append((feat.key, True))

    # the feature held that a delete is for: the one with its id, or its key if either has no id. the same key with
    # another id is a feature made again since, which a late delete of the old one must not remove
    # (featurehub-protocol.yaml repository.notifications.deleteFeature.which)
    def __deleted(self, data: dict) -> Optional[FeatureStateHolder]:
        feat = self.features.get(data.get('key'))
        if feat and feat.exists and not _another_feature(feat.internal_feature_state, data):
            return feat
        if data.get('id') is None:
            return None
        return next((h for h in list(self.features.values()) if h.exists and h.id == data['id']), None)

    def __update_features(self, data: List[dict], replaces: Replaces):
        keys = set()
        for feature_state in data:
            if self.__update_feature_state(feature_state, replaces):
                keys.add(feature_state['key'])

        # a full set: features not in it have gone. their holders are kept (empty), as code and contexts may refer
        # to them
        for key, holder in list(self.features.items()):
            if key not in keys and holder.exists:
                holder.set_feature_state(None)
                self._changes.append((key, True))

    # applies the feature if it should replace the one held, returns False if the feature is invalid. replaces says
    # whether it does so even with a lower version
    def __update_feature_state(self, feature_state, replaces: Replaces = _never) -> bool:
        if not _is_valid(feature_state):
            return False
        version = feature_state['version']
        if not isinstance(version, int):  # a JSON number is accepted and truncated
            feature_state['version'] = int(version)

        key = feature_state['key']
        holder = self.features.get(key)
        if not holder:
            self.features[key] = FeatureStateHolder(key, self, feature_state, None, None)
            self._changes.append((key, True))
            return True

        held = holder.internal_feature_state
        if not held:  # a key code had asked for, or one removed, now has a feature
            self._changes.append((key, True))
        else:
            held_version = held.get('version')
            if held_version > feature_state['version'] and not replaces(held, feature_state):
                return True
            # l is optional: absent or null is false
            lock_changed = bool(held.get('l')) != bool(feature_state.get('l'))
            # the same version is only replaced if something that matters differs: a server evaluated feature
            # changes its value without a version change when the context changes
            if held_version == feature_state['version'] and \
                    all(held.get(f) == feature_state.get(f) for f in ('value', 'v', 'id', 'type')) and \
                    not lock_changed:
                return True
            value_changed = lock_changed or \
                any(held.get(f) != feature_state.get(f) for f in ('value', 'strategies'))
            if value_changed or any(held.get(f) != feature_state.get(f) for f in ('version', 'v', 'id', 'type')):
                self._changes.append((key, value_changed))

        holder.set_feature_state(feature_state)
        return True

    # True once features have been received and are being served (Ready, or Stale: they may not be current, because a
    # context change is being fetched or the source has stopped for good). see readiness, connection_failed and
    # environment_stale for which
    def is_ready(self):
        return self._readiness in (Readiness.Ready, Readiness.Stale)

    def feature(self, key) -> FeatureStateHolder:
        # we follow the standard as per other SDKs, if the key doesn't exist, we create it so the
        # chain of repository.feature(X).get_flag() for example works but returns None and doesn't explode

        fs = self.features.get(key)

        if fs is None:
            with self._lock:  # a full set of features may be being applied on another thread
                fs = self.features.get(key)
                if fs is None:
                    fs = FeatureStateHolder(key, self, None, None, None)
                    self.features[key] = fs

        return fs

    # called before a server evaluated context change is fetched: Ready -> Stale. any other readiness stays as it is
    def not_ready(self):
        # the old features are still held and served while the new context's are fetched, so this is Stale (never
        # NotReady) until they arrive
        with self._lock:
            changed = self._readiness == Readiness.Ready
            if changed:
                self._readiness = Readiness.Stale
            listeners = list(self._readiness_listeners) if changed else []
        self.__call_listeners(listeners, Readiness.Stale)

    # interceptors are consulted in the order they were registered. one registered with allow_lock_override=False is
    # skipped for a locked feature
    def register_interceptor(self, interceptor: ValueInterceptor, allow_lock_override: bool = True):
        self._interceptors.append((interceptor, allow_lock_override))

    def find_interceptor(self, feature_value: str, locked: bool = False) -> Optional[InterceptorValue]:
        for interceptor, allow_lock_override in self._interceptors:
            if locked and not allow_lock_override:
                continue
            found = interceptor.intercepted_value(feature_value)
            if found is not None:
                return found

    # the features held, as their FeatureState dicts (the repository's own: copy them before changing them)
    def _held_features(self) -> List[dict]:
        with self._lock:
            return [h.internal_feature_state for h in list(self.features.values()) if h.internal_feature_state]

    # the SHA of the features held: their ids and versions (featurehub-protocol.yaml encoding.sha). it changes whenever
    # a change is applied. a transport can send it as an ETag, or compare it with a snapshot's
    @property
    def features_sha(self) -> str:
        return features_sha(self._held_features())

    # loads a feature snapshot - a FeatureSnapshot, its JSON (text or decoded) or a bare array of features - as a full
    # set of features, the same as notify('features', ...), and returns it. raises FeatureSnapshotFormatError (a
    # ValueError) if it is not one, and then nothing changes
    def load_feature_snapshot(self, data: Any, source: str = SOURCE_FEATUREHUB) -> FeatureSnapshot:
        snapshot = FeatureSnapshot.decode(data)
        self.notify('features', snapshot.features, source)
        return snapshot

    # a snapshot of the features held, for your own server to re-serve to its clients
    # (feature-snapshot-protocol.yaml server.snapshot_api). context is an evaluation context in map form (for example
    # a request's query parameters: {'userkey': 'fred', 'tags': ['a', 'b']}); None and {} both mean none.
    # - with a context, every feature is evaluated for it, whatever include_strategies says: each gets the value of the
    #   strategy that matched (and its id as `v`), or its own value, and no strategies
    # - with no context, and include_strategies False (the default), they are evaluated as for an empty context
    # - with no context, and include_strategies True, they are given as they were delivered, strategies included: for
    #   clients that evaluate locally (a snapshot client with send_context=False sends no context, and from a server
    #   that leaves the default it gets every feature's default value). this exposes every strategy and its values,
    #   so only serve it to clients you trust
    # value interceptors are not applied, and the sha is the repository's whichever form is given. raises
    # InvalidContextError (a ValueError) for an invalid context, so a server can answer 400
    def feature_snapshot(self, context: Optional[Dict[str, Any]] = None,
                         include_strategies: bool = False) -> FeatureSnapshot:
        attributes = map_evaluation_context(context)
        with self._lock:
            held = [copy.deepcopy(f) for f in self._held_features()]
        evaluated = bool(attributes) or not include_strategies
        sha = snapshot_sha(held, evaluated, x_featurehub_header(attributes) if attributes else None)
        etag = etag_for(sha)
        if not evaluated:
            return FeatureSnapshot(held, sha, etag)

        ctx = ClientContext(self)
        for name, values in attributes.items():
            ctx.attribute_values(name, values)
        return FeatureSnapshot([self.__evaluate(feature, ctx) for feature in held], sha, etag)

    # the ETag feature_snapshot() would give, without evaluating anything, for an If-None-Match check
    def feature_snapshot_etag(self, context: Optional[Dict[str, Any]] = None, include_strategies: bool = False) -> str:
        attributes = map_evaluation_context(context)
        held = self._held_features()
        evaluated = bool(attributes) or not include_strategies
        sha = snapshot_sha(held, evaluated, x_featurehub_header(attributes) if attributes else None)
        return etag_for(sha)

    def __evaluate(self, feature: dict, ctx: ClientContext) -> dict:
        strategies = feature.get('strategies')
        if not strategies:
            feature.pop('strategies', None)
            return feature
        applied = self.apply([RolloutStrategy(s) for s in strategies], feature['key'], feature.get('id'), ctx)
        evaluated = {f: feature[f] for f in _EVALUATED_FIELDS if feature.get(f) is not None}
        evaluated.setdefault('l', False)
        value = applied.value if applied.matched else feature.get('value')
        if value is not None:
            evaluated['value'] = value
        if applied.matched and applied.strategy_id is not None:
            evaluated['v'] = applied.strategy_id
        return evaluated

    def extract_feature_state(self) -> list:
        # allows you to extract the internal state of value features out and store it outside the repository
        # if you wish
        feats = []

        for k, v in self.features.items():
            data = v.internal_feature_state
            if data:
                feats.append(data)

        return feats
