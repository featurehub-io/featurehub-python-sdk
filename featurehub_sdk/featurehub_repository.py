import copy
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Optional, List, Dict, Set, Tuple

from featurehub_sdk.client_context import InternalFeatureRepository, ClientContext, Applied, RolloutStrategy, \
    Readiness, map_evaluation_context
from featurehub_sdk.feature_snapshot import FeatureSnapshot, are_strategies, features_sha, is_version, \
    snapshot_sha, etag_for
from featurehub_sdk.client_context import x_featurehub_header
from featurehub_sdk.feature_store import SOURCE_FEATUREHUB, SOURCE_LOCAL_YAML_STORE, SOURCE_REDIS_STORE, \
    is_store, FeaturesReceived, FeatureReceived, FeatureDeleted, RawFeatureUpdate
from featurehub_sdk.fh_state_base_holder import FeatureStateHolder
from featurehub_sdk.interceptors import ValueInterceptor, InterceptorValue
from featurehub_sdk.listener_thread import ListenerThread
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


# whether a feature is no change to the one held with its key and version: a server evaluated one changes its value
# without a new version when the context changes, and a store's can differ in anything. absent, null and no strategies
# are the same, as are absent, null and false for l
def _is_same(held: dict, incoming: dict) -> bool:
    return all(held.get(f) == incoming.get(f) for f in ('version', 'value', 'v', 'id', 'type')) and \
        bool(held.get('l')) == bool(incoming.get('l')) and \
        (held.get('strategies') or []) == (incoming.get('strategies') or [])


# whether a feature that replaces another with its key can have another value, or lock, for some context. percentages are
# worked out from the id, so with strategies that alone can change it (featurehub-protocol.yaml
# repository.feature_changes)
def _has_another_value(held: dict, incoming: dict) -> bool:
    strategies = incoming.get('strategies') or []
    return bool(held.get('l')) != bool(incoming.get('l')) or held.get('value') != incoming.get('value') or \
        (held.get('strategies') or []) != strategies or (bool(strategies) and held.get('id') != incoming.get('id'))


# where each feature goes: before is what is held, by key, and data the features arriving, one for each key. returns what
# is held afterwards, and the keys the features account for, which a full set doesn't remove
def _arrange(before: Dict[str, dict], data: List[dict], replaces: Replaces,
             late: bool) -> Tuple[Dict[str, dict], Set[str]]:
    keys_by_id = {f['id']: key for key, f in before.items() if f.get('id') is not None}
    refused: Set[Any] = set()  # the ids of renamed features whose new key another feature keeps
    while True:
        after, kept = dict(before), set()
        taken: Set[str] = set()  # keys that features have been renamed to, which a store doesn't know of
        arriving: List[Tuple[dict, Optional[str]]] = []
        # a feature whose id is held under another key has been renamed, and leaves that key. all of them do before any
        # is given its new key, as they may have swapped
        for feature in data:
            key, feature_id = feature['key'], feature.get('id')
            holds_it = feature_id is not None and before.get(key, {}).get('id') == feature_id
            held_key = key if holds_it else keys_by_id.get(feature_id) if feature_id is not None else None
            held = before.get(held_key) if held_key is not None else None
            if late and held is not None and held['version'] == feature['version'] and \
                    (held_key != key or held.get('type') != feature['type']):
                kept.add(held_key)  # the store's copy is from before FeatureHub's
                if held_key != key:
                    taken.add(held_key)
                continue
            old_key = held_key if held_key != key else None
            if old_key is not None:
                if feature_id in refused or (held['version'] > feature['version'] and replaces is _never):
                    kept.add(old_key)  # the second is a late update, from before it was renamed
                    if late and feature_id not in refused:  # and what the store has under the new key is too
                        taken.add(old_key)
                    continue
                after.pop(old_key, None)
            arriving.append((feature, old_key))

        for feature, old_key in arriving:
            key = feature['key']
            held = after.get(key)
            if key in taken or (held is not None and held['version'] > feature['version'] and
                                not replaces(held, feature)):
                if old_key is not None:  # its new key isn't free, so neither key changes: arrange them again without it
                    refused.add(feature['id'])
                    break
            elif held is None or not _is_same(held, feature):
                after[key] = feature
            kept.add(key)
        else:
            return after, kept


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


# for an edge service that is sent the context: what it notifies the repository through, so that nothing that arrives late,
# for an earlier context, is used (featurehub-protocol.yaml transport.context_of_features). from
# FeatureHubRepository.receiver_for_context(). each method returns whether the repository took the notification
class ContextReceiver:
    def __init__(self, repository: 'FeatureHubRepository', number: int):
        self._repository = repository
        self._number = number

    # must be called holding the repository's lock
    def _superseded(self) -> bool:
        return self._repository._context_number != self._number

    # as FeatureHubRepository.notify(): features, feature, delete_feature, bye or failed
    def notify(self, status: str, data: Any = None) -> bool:
        return self._repository._notify_unless(self._superseded, status, data)

    def mark_environment_stale(self) -> bool:
        return self._repository._mark_environment_stale(self._superseded)


# gives a repository what a connection has brought, unless superseded(): its context is no longer the current one, or the
# connection was closed, and another may have replaced it (featurehub-protocol.yaml transport.replaced_connection). for
# FeatureHub's own repository that is checked and applied in one step; one of your own, or one that overrides notify(),
# is only notified. returns whether it was still wanted. superseded() is called holding the repository's lock, so it must
# not wait for another
def _notify_current(repository: Any, superseded: Callable[[], bool], status: str, data: Any = None) -> bool:
    if getattr(repository.notify, '__func__', None) is FeatureHubRepository.notify:
        return repository._notify_unless(superseded, status, data)
    if status != 'features' and superseded():
        return False
    repository.notify(status, data)
    return not superseded()


# changes the context a connection fetches for, with change(), and makes the repository Stale if that returns True. for
# FeatureHub's own repository it is one step, so features for the new context can't come in between and then be taken for
# the old one's (featurehub-protocol.yaml providers.context_change.requests.early_answer). change() is called holding the
# repository's lock. returns what tells the listeners, to be called without holding a lock, or None if change() returned
# False. one of your own is told here, as it has to be before the features arrive
def _change_context(repository: Any, change: Callable[[], bool]) -> Optional[Callable[[], None]]:
    if getattr(repository.not_ready, '__func__', None) is FeatureHubRepository.not_ready:
        return repository._change_context_with(change)
    if not change():
        return None
    repository.not_ready()
    return lambda: None


# the same, for an environment that is stale
def _mark_current_stale(repository: Any, superseded: Callable[[], bool]) -> None:
    if getattr(repository.mark_environment_stale, '__func__', None) is FeatureHubRepository.mark_environment_stale:
        repository._mark_environment_stale(superseded)
    elif not superseded():
        repository.mark_environment_stale()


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
        # how many connections have replaced another: an event is about the one there was when it was raised
        self._connection_number = 0
        # the last number given to a connection: one that could not be made never gives its number to another
        self._last_connection = 0
        self._listener_thread = ListenerThread()
        # .superseded: on a thread that is making a connection, whether that one has been replaced meanwhile
        self._maker = threading.local()
        # how many connections are being made to replace another, and what tells the listeners that were not told of
        # something because of that: it is true again if the connection can't be made
        self._being_made = 0
        self._untold: List[Callable[[], None]] = []
        # a new connection has changed readiness, and the listeners are only told once it has been made. those added
        # meanwhile already know, so they are told if it goes back
        self._untold_readiness = False
        self._told_early: List[ReadinessListener] = []
        # what the first of the connections being made had found, until the newest one has been made, or can't be: the
        # number of the connection before it, whether that had failed or was stale, whether readiness was Failed, and how
        # many full sets had come
        self._before_making: Optional[Tuple[int, bool, bool, bool, int]] = None
        # how many full sets have come that aren't a store's
        self._sets_received = 0
        # a full set of features has been received, so a failure can no longer make readiness Failed
        self._had_features = False
        # notifications come from the edge service's thread while the application reads and listens on others
        self._lock = threading.RLock()
        self._readiness_changed = threading.Condition(self._lock)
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
        # FeatureHub has sent a full set: at all, and for the current context
        self._featurehub_sent = False
        # a read-only config's shared store, its only source, has given its features
        self._only_source_sent = False
        self._featurehub_current = False
        # the context has changed, and what is held is still the previous one's
        self._awaiting_context = False
        # the context of the last receiver_for_context(), and how many times it has changed
        self._context_header = ''
        self._context_number = 0

    def apply(self, strategies: List[RolloutStrategy], key: str, feature_id: str, context: ClientContext) -> Applied:
        return self._strategy_matcher.apply(strategies, key, feature_id, context)

    # source says where the features came from (feature_store.SOURCE_*), so a feature store can ignore its own
    def notify(self, status: str, data: Optional, source: str = SOURCE_FEATUREHUB):
        # a feature's id never changes, so in a full set from the source one with a held feature's key and another id is
        # another feature: the held one was deleted, and one made again starts from a low version. a store's set may be
        # out of date, and a single feature may be a late update to the old one, so there the versions decide
        # (featurehub-protocol.yaml repository.update_rule_other_feature)
        replaces = _another_feature if not is_store(source) else _never
        # a local file's features are for before FeatureHub's, or a read-only config's shared store's: as a full set they
        # would now remove all of those that are not in the file (feature-store.yaml yaml.store.after_featurehub)
        ignored = (lambda: self._featurehub_sent or self._only_source_sent) \
            if source == SOURCE_LOCAL_YAML_STORE else None
        if not self.__notify(status, data, source, ignored, replaces):
            log.warning("ignoring the local yaml file's features, as %s", "FeatureHub has sent its own"
                        if self._featurehub_sent else "the shared store's have been loaded")

    # as notify(), for FeatureHub's own notifications, unless superseded() says that they are no longer wanted: asked and
    # applied in one step. it is called holding the lock, so it must only look. returns whether it was applied
    def _notify_unless(self, superseded: Callable[[], bool], status: str, data: Optional) -> bool:
        return self.__notify(status, data, SOURCE_FEATUREHUB, superseded, _another_feature)

    # for an edge service of your own that is sent the context (EdgeService.context_change()): the context whose
    # x-featurehub header this is becomes the current one, the repository is Stale until its features arrive, and what
    # is given to a receiver of any earlier context is ignored from now on. call it in context_change() and carry_on()
    # (and with '' for what is fetched before there is a context), and have each request notify through the receiver of the context it
    # was sent for. notify() on the repository itself counts as for the current context, whichever that is
    def receiver_for_context(self, header: Optional[str]) -> ContextReceiver:
        with self._lock:
            changed = self._context_header != (header or '')
            if changed:
                self._context_header = header or ''
                self._context_number += 1
            receiver = ContextReceiver(self, self._context_number)
            listeners = self.__change_context() if changed else []
        if listeners:
            self.__tell(lambda: self.__tell_readiness(listeners, Readiness.Stale))
        return receiver

    # for a store that is the only source (a read-only config): its full set replaces what is held, whatever the
    # versions and ids (feature-store.yaml read_only.repository.full_sets)
    # unless: asked in the same step, whether they are no longer wanted. returns whether they were used
    def replace_features(self, features: List[dict], source: str, unless: Optional[Callable[[], bool]] = None) -> bool:
        return self.__notify('features', features, source, unless, replaces=_always)

    # for a feature store: applies its full set unless FeatureHub has sent something the store has not handled yet,
    # which the set could undo (feature-store.yaml refresh_must_not_replace_newer): an update whose listeners are still
    # being told, or one the store says is waiting. checked and applied in one step. returns whether it was applied
    def notify_stored_features(self, features: List[dict], source: str, waiting: Callable[[], bool]) -> bool:
        # the redis store has been told of an update by the time it has been applied (its listener is a quick one)
        return self.__notify('features', features, source, lambda: waiting() or (
            source != SOURCE_REDIS_STORE and self._raw_updates_in_flight > 0))

    def __notify(self, status: str, data: Optional, source: str, unless: Optional[Callable[[], bool]] = None,
                 replaces: Replaces = _never) -> bool:
        raw = self.__raw_update(status, data, source)
        in_flight = 1 if raw is not None and not is_store(source) else 0
        with self._lock:
            if self.__is_superseded() or (unless is not None and unless()):
                return False
            before = self._readiness
            had_features = self._had_features
            events = []
            self._changes = []
            broadcast = self.__apply_notification(status, data, events, replaces, source)
            after = self._readiness
            changes, self._changes = self._changes, []
            connection = self._connection_number
            # those told are the ones there now: one added later is given the readiness as it is by then
            readiness_listeners = list(self._readiness_listeners) if broadcast or after != before else []
            raw_listeners = list(self._raw_update_listeners) if raw is not None else []
            quick = [listener for listener in raw_listeners if getattr(listener, '_quick', False)]
            slow = [listener for listener in raw_listeners if listener not in quick]
            tells_changes = any(self._feature_listeners.get(key) for key, _ in changes) or \
                (bool(changes) and bool(self._features_changed_listeners))
            self._raw_updates_in_flight += in_flight

            def tell():
                try:
                    # listeners are called once the change is complete, so they see a consistent repository. readiness
                    # first: one told the connection failed can rely on readiness already being Stale or Failed
                    self.__tell_readiness(readiness_listeners, after)
                    for listeners in events:
                        self.__tell_event(listeners, connection)
                    self.__tell_changes(changes, status != 'features' or had_features)
                    for listener in slow:
                        self.__call_listener(listener, raw)
                finally:
                    with self._lock:
                        self._raw_updates_in_flight -= in_flight
            # the SDK's own listeners are told at once, in the order the changes are made, and before any of the
            # application's. they are marked _quick: they return at once, and call nothing of the repository's or the
            # application's, which is why this lock can be held
            errors = []
            for listener in quick:
                try:
                    listener(raw)
                except Exception as err:
                    errors.append(err)
            # in the order the changes were made, and only now, as the listeners' thread may tell them at once
            told = self._listener_thread.add(tell) if readiness_listeners or any(events) or tells_changes or slow \
                else None
            if told is None:
                self._raw_updates_in_flight -= in_flight
        for err in errors:  # not holding the lock, as a logger may wait for another thread that uses this
            log.error("featurehub repository listener failed", exc_info=err)
        if status == 'features' and data is not None and not isinstance(data, list):
            log.error("ignoring featurehub features that are not a list: %s", type(data).__name__)
        self.__wait(told)
        return True

    # tells listeners something on the listeners' own thread, and waits for them, though not for long: nothing else in the
    # SDK is left waiting for a listener to finish (featurehub-protocol.yaml repository.connection_events.no_locks)
    def __tell(self, tell: Callable[[], None]):
        self.__wait(self._listener_thread.add(tell))

    def __wait(self, told):
        if told is not None:
            self._listener_thread.wait(told)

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
                    self.__set_readiness(Readiness.Failed)
            elif self._readiness == Readiness.Ready:
                self.__set_readiness(Readiness.Stale)
            return False

        if data is None:  # includes bye: the connection is being re-established, nothing changes
            return False

        if status == 'features':
            if not isinstance(data, list):  # not a full set, so nothing is removed and readiness doesn't change
                return False
            # after a change of context the first full set replaces everything, whatever the versions: what is held was
            # for the attributes before it (featurehub-protocol.yaml repository.update_rule_new_context)
            replaces_now = _always if self._awaiting_context else replaces
            late, before_renames = self._is_late(source, replaces), []
            if is_store(source) and replaces_now is _never:
                data, before_renames = self.__without_renamed(data, late)
            self.__update_features(_one_for_each_key(data, is_store(source)) + before_renames,
                                   replaces_now, full_set=True, late=late)
            self._had_features = True
            self._awaiting_context = False
            if not is_store(source):
                self._featurehub_sent = self._featurehub_current = True
                self._sets_received += 1
            elif replaces is _always:
                self._only_source_sent = True
            if self._readiness == Readiness.NotReady:
                self.__set_readiness(Readiness.Ready)
            elif self._readiness == Readiness.Stale and not (self._connection_failed or self._environment_stale):
                # e.g. a context change's features have arrived. once the connection has failed or the environment
                # is stale nothing will bring the features up to date, so it stays Stale
                self.__set_readiness(Readiness.Ready)
            # readiness is broadcast only when it changes (the first Ready, and Stale -> Ready): it is not a change
            # notification (see register_features_changed_listener)
            return False
        elif self._awaiting_context and self._had_features:
            return False  # it would mix the new context's features with the previous one's, until its full set arrives
        elif status == 'feature':
            if _is_valid(data):
                self.__update_features([data], late=self._is_late(source, replaces))
        elif status in ('delete_feature', 'deleteFeature'):
            self._delete_feature(data)
        return False

    # whether a store's features may be older than ones held at the same version (repository.out_of_date_store). not for
    # the only source of a read-only config
    def _is_late(self, source: str, replaces: Replaces) -> bool:
        return self._featurehub_current and is_store(source) and replaces is _never

    def mark_environment_stale(self):
        self._mark_environment_stale()

    # returns False if superseded() says that it is no longer wanted
    def _mark_environment_stale(self, superseded: Optional[Callable[[], bool]] = None) -> bool:
        with self._lock:
            if self.__is_superseded() or (superseded is not None and superseded()):
                return False
            if self._environment_stale:
                return True
            self._environment_stale = True
            readiness_listeners = self.__make_stale()
            listeners = list(self._environment_stale_listeners)
            connection = self._connection_number

        def tell():
            self.__tell_readiness(readiness_listeners, Readiness.Stale)
            self.__tell_event(listeners, connection)
        if readiness_listeners or listeners:
            self.__tell(tell)
        return True

    # must be called holding self._lock. what is held is now the previous context's. returns the listeners to tell
    def __change_context(self) -> List[ReadinessListener]:
        self._awaiting_context = True
        self._featurehub_current = False
        return self.__make_stale()

    # must be called holding self._lock. Ready -> Stale, returning the listeners to tell
    def __make_stale(self) -> List[ReadinessListener]:
        if self._readiness != Readiness.Ready:
            return []
        self.__set_readiness(Readiness.Stale)
        return list(self._readiness_listeners)

    # for a connection that replaces another: it hasn't failed, nor been told that the environment is stale, so features
    # from it can make the repository Ready again (featurehub-protocol.yaml transport.replaced_connection.starts_afresh).
    # the features held stay. called before it is made, as it may report something while it is. returns what to call once it
    # has been made, in the same step as it is put to use, and what puts it all back if it could not be. one of the two has
    # to be called, and what that returns tells the listeners
    def new_connection(self) -> Tuple[Callable[[], Callable[[], None]], Callable[[], Callable[[], None]]]:
        with self._lock:
            previous = self._connection_number
            self._last_connection += 1
            self._connection_number = self._last_connection
            self._being_made += 1
            number, failed, stale = self._connection_number, self._connection_failed, self._environment_stale
            self._connection_failed = self._environment_stale = False
            now_failed = changed = self._readiness == Readiness.Failed
            received = self._sets_received
            if self._before_making is not None:  # it replaces one that was never used, so that one's changes go too
                previous, had_failed, was_stale, was_changed, received = self._before_making
                failed, stale, changed = failed or had_failed, stale or was_stale, changed or was_changed
            self._before_making = previous, failed, stale, changed, received
            # a store may have brought features since it failed
            waiting = Readiness.Stale if self._had_features else Readiness.NotReady
            if now_failed:
                self.__set_readiness(waiting)
                self._untold_readiness = True

        def made():
            with self._lock:
                self.__made()
                # one that has been replaced already changes nothing: the newest one tells them
                newest = self._connection_number == number
                if newest:
                    self._before_making = None
                listeners = list(self._readiness_listeners) if newest and self._untold_readiness else []
                readiness = self._readiness
            return lambda: self.__tell(lambda: self.__tell_readiness(listeners, readiness)) if listeners else None

        def undo():
            with self._lock:
                listeners, untold, told_early = [], [], []
                if self._connection_number == number:
                    self._connection_number = previous
                    self._before_making = None
                    self._connection_failed = self._connection_failed or failed
                    self._environment_stale = self._environment_stale or stale
                    if changed and self._readiness == waiting and self._sets_received == received:
                        self.__set_readiness(Readiness.Failed)
                        self._untold_readiness = False
                        told_early, self._told_early = self._told_early, []
                    elif failed or stale:  # it brought features, which nothing will bring up to date
                        listeners = self.__make_stale()
                    untold, self._untold = self._untold, []
                self.__made()

            def tell_again():
                self.__tell_readiness(listeners, Readiness.Stale)
                self.__tell_readiness(told_early, Readiness.Failed)
                for again in untold:
                    again()
            return lambda: self.__tell(tell_again) if listeners or told_early or untold else None
        return made, undo

    # around the making of a connection on this thread: what it reports is ignored once superseded() says that a newer one
    # has replaced it (featurehub-protocol.yaml repository.connection_events.superseded)
    @contextmanager
    def making(self, superseded: Callable[[], bool]):
        outer = getattr(self._maker, 'superseded', None)
        self._maker.superseded = superseded
        try:
            yield
        finally:
            self._maker.superseded = outer

    def __is_superseded(self) -> bool:
        superseded = getattr(self._maker, 'superseded', None)
        return superseded is not None and superseded()

    # must be called holding self._lock. a connection has been made, or could not be
    def __made(self):
        self._being_made -= 1
        if self._being_made == 0:
            self._untold, self._told_early = [], []

    # listener is called with the new readiness whenever it changes, and each time a full set of features leaves it
    # Ready. it is called at once with the current readiness. returns a function that removes the listener
    def register_readiness_listener(self, listener: ReadinessListener) -> Callable[[], None]:
        with self._lock:  # in one step, so no change is missed in between
            remove = self.__add_listener(self._readiness_listeners, listener)
            told = self._readiness
            if self._untold_readiness and self._being_made:
                self._told_early.append(listener)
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
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                self._readiness_changed.wait_for(lambda: self._readiness != Readiness.NotReady, None if deadline is None
                                                 else max(deadline - time.monotonic(), 0))
            self._listener_thread.settle()  # as a rule its listeners have been told by now too
            readiness = self._readiness  # one of them may have replaced a connection that failed
            if readiness != Readiness.NotReady or (deadline is not None and time.monotonic() >= deadline):
                return readiness

    # must be called holding self._lock
    def __set_readiness(self, readiness: Readiness):
        self._readiness = readiness
        self._readiness_changed.notify_all()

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

    # a listener may have changed it, or made a new connection, before the next one is told: that one is only told what
    # is still true (featurehub-protocol.yaml repository.connection_events.still_true). all have been told of a
    # readiness that has changed since
    def __tell_readiness(self, listeners: List[ReadinessListener], readiness: Readiness):
        if listeners:
            with self._lock:
                if self._readiness == readiness:
                    self._untold_readiness = False
        for i, listener in enumerate(listeners):
            with self._lock:
                still_true = self._readiness == readiness
                if not still_true and self._untold_readiness and self._being_made:
                    rest = listeners[i:]
                    self._untold.append(lambda: self.__tell_readiness(rest, readiness))
                    return
            if still_true:
                self.__call_listener(listener, readiness)

    def __tell_event(self, listeners: List[EventListener], connection: int):
        for i, listener in enumerate(listeners):
            with self._lock:
                if self._connection_number != connection:  # it has been replaced, and the new one's events are its own
                    if self._being_made:  # unless that can't be made
                        self._untold.append(lambda: self.__tell_event(listeners[i:], connection))
                    return
            self.__call_listener(listener)

    def __call_listeners(self, listeners: list, *args):
        with self._lock:
            listeners = list(listeners)  # a listener may add or remove listeners
        for listener in listeners:
            self.__call_listener(listener, *args)

    # never holding a lock that something a listener calls, or waits for another thread to call, needs
    # (featurehub-protocol.yaml repository.connection_events.no_locks)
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

    # applies one feature (or, with full_set, a set that everything else is removed for) by the update rules
    # (featurehub-protocol.yaml repository.update_rule and renamed_feature). what is held afterwards is worked out first,
    # so that each key is changed, and its listeners told, once. late says the features are a store's, and may be from
    # before what FeatureHub has sent (out_of_date_store)
    # a store's set can have a feature under its old key as well as the one that has taken that key since. it says nothing
    # of that key, so it is taken out before one feature is chosen for each: returns the others, and those. they still
    # count as there, so what is held is not removed (featurehub-protocol.yaml repository.out_of_date_store)
    def __without_renamed(self, data: List[Any], late: bool) -> Tuple[List[Any], List[dict]]:
        held = {f['id']: f for f in self._held_features() if f.get('id') is not None}
        others, renamed = [], []
        for feature in data:
            now = held.get(feature.get('id')) if _is_valid(feature) else None
            old = now is not None and now['key'] != feature['key'] and \
                (now['version'] > feature['version'] or (late and now['version'] == feature['version']))
            (renamed if old else others).append(feature)
        return others, renamed

    def __update_features(self, data: List[dict], replaces: Replaces = _never, full_set: bool = False,
                          late: bool = False):
        for feature in data:
            if not isinstance(feature['version'], int):  # a JSON number is accepted and truncated
                feature['version'] = int(feature['version'])
        before = {key: h.internal_feature_state for key, h in self.features.items() if h.internal_feature_state}
        after, kept = _arrange(before, data, replaces, late)

        # the holders of features that have gone are kept (empty), as code and contexts may refer to them
        for key in list(dict.fromkeys([*(f['key'] for f in data), *before])):
            old = before.get(key)
            new = after.get(key) if key in kept or not full_set else None
            if new is old or (new and old and _is_same(old, new)):
                continue
            self.feature(key).set_feature_state(new)
            self._changes.append((key, old is None or new is None or _has_another_value(old, new)))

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
        self._change_context_with(lambda: True)()

    # not_ready(), if change() returns True, in one step. returns what tells the listeners, or None if it didn't
    def _change_context_with(self, change: Callable[[], bool]) -> Optional[Callable[[], None]]:
        with self._lock:
            if not change():
                return None
            listeners = self.__change_context()
        return lambda: self.__tell(lambda: self.__tell_readiness(listeners, Readiness.Stale)) if listeners else None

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

    # allows you to extract the internal state of value features out and store it outside the repository if you wish
    def extract_feature_state(self) -> list:
        return self._held_features()
