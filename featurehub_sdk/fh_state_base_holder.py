import inspect
from decimal import Decimal
from functools import lru_cache
from typing import Any, Callable, Optional, Tuple, Union

from featurehub_sdk.client_context import ClientContext, FeatureState, InternalFeatureRepository, RolloutStrategy


# this represents one of 3 things:
# - a legtimate feature state set of data as it has come from the server
# - an empty holder because the user has asked for a feature state that does not exist and we need to
#   provide them with an API that doesn't explode
# - a single hierarchy tree of a feature. When a context is created it needs to hold onto the individual context
#   and teh feature state it refers to, as many different concurrent users could have an active context pointing to
#   that feature. so ctx1 and ctx2 will each get their own copy of a FeatureStateHolder but it stores no actual state,
#   only a reference to the parent holder, that means as new data comes in, the context needs to always refer to the
#   current state, we have no way of searching for all of the instances of context/features and updating them.
from featurehub_sdk.interceptors import InterceptorValue
from typing import List


# whether a repository's find_interceptor takes `locked`: a 1.x subclass may override it without. `bound` is 1 for a
# method, whose function also takes self
@lru_cache(maxsize=64)
def _takes_locked(function: Callable, bound: int) -> bool:
    try:
        inspect.signature(function).bind(*([None] * (bound + 2)))
        return True
    except TypeError:
        return False
    except ValueError:  # it has no signature to look at
        return True


def _find_interceptor(repo: InternalFeatureRepository, key: str, locked: bool) -> Optional[InterceptorValue]:
    find = repo.find_interceptor
    function = getattr(find, '__func__', None)
    if _takes_locked(find, 0) if function is None else _takes_locked(function, 1):
        return find(key, locked)
    return find(key)


class FeatureStateHolder(FeatureState):
    """Holder for features. Wraps raw response with features dictionary"""

    _key: Optional[str]
    _parent_state: "FeatureStateHolder"
    _ctx: ClientContext
    _repo: InternalFeatureRepository
    # the feature's state and its strategies, always replaced together, so a read on another thread sees a matching pair.
    # the state is None until there is one, and empty once the feature is removed
    _held: Tuple[Optional[dict], List[RolloutStrategy]]

    # we can be initialised with no state when someone request a key that does not exist
    # the parent exists so we can keep track of the original feature when we use contexts
    def __init__(self, key: str,
                 repo: InternalFeatureRepository,
                 feature_state: Optional = None,
                 parent_state: Optional["FeatureStateHolder"] = None,
                 ctx: Optional[ClientContext] = None,
                 ):
        super().__init__()

        self._key = key
        self._parent_state = parent_state
        self._ctx = ctx
        self._repo = repo
        self._held = (None, [])

        if feature_state:
            self.__set_feature_state(feature_state)

    def __set_feature_state(self, feature_state):
        found_strategies = feature_state.get('strategies') if feature_state and feature_state.get('strategies') else []

        self._held = (feature_state if feature_state is not None else {},
                      list(map(lambda rs: RolloutStrategy(rs), found_strategies)))

    def __get_value(self, feature_type: Optional[str]) -> Union[None, bool, str, float]:
        # the original feature's state (if any), read once: it can be replaced on another thread at any moment
        state, strategies = self._current()

        # if the feature isn't a feature (they have asked for a feature that doesn't exist
        # or the type is wrong, return None. interceptors only change the values of features that exist: they never
        # create one, and the feature's type is what their value is converted to
        if not state or (feature_type is not None and state.get('type') != feature_type):
            return None

        intercept = _find_interceptor(self._repo, self._key, bool(state.get('l')))
        if intercept:
            return intercept.cast(state.get('type'))

        if self._ctx is not None:
            matched = self._repo.apply(strategies, self._key, state.get('id'), self._ctx)

            if matched.matched:
                return None if matched.value is None else InterceptorValue(matched.value).cast(feature_type)

        return state.get('value')

    def with_context(self, ctx: ClientContext) -> FeatureState:
        return FeatureStateHolder(self._key, self._repo, None, self, ctx)

    def _top_feature_state_holder(self) -> "FeatureStateHolder":
        if self._parent_state:
            return self._parent_state._top_feature_state_holder()

        return self

    def _current(self) -> Tuple[Optional[dict], List[RolloutStrategy]]:
        return self._top_feature_state_holder()._held

    def _feature_state(self) -> Optional[dict]:
        return self._current()[0]

    @property
    def id(self) -> Optional[str]:
        return self._feature_state().get('id') if self.exists else None

    @property
    def feature_type(self) -> Optional[str]:
        return self._feature_state().get('type') if self.exists else None

    @property
    def locked(self):
        fs = self._feature_state()
        return fs.get('l') if fs else False

    def set_feature_state(self, feature_state: Optional[dict]):
        self.__set_feature_state(feature_state)

    @property
    def get_value(self):
        return self.__get_value(self.feature_type if self.exists else None)

    @property
    def get_version(self) -> int:
        fs = self._feature_state()
        return fs.get('version') if fs else -1

    @property
    def key(self) -> str:
        return self._key

    @property
    def get_string(self) -> Optional[str]:
        return self.__get_value('STRING')

    @property
    def get_number(self) -> Optional[Decimal]:
        return self.__get_value('NUMBER')

    @property
    def get_raw_json(self) -> Optional[str]:
        return self.__get_value('JSON')

    @property
    def get_boolean(self) -> Optional[bool]:
        return self.__get_value('BOOLEAN')

    @property
    def exists(self) -> bool:
        # a removed feature's state is empty. `l` is optional (false when absent), so it doesn't decide this
        return bool(self._feature_state())

    @property
    def get_flag(self) -> Optional[bool]:
        return self.get_boolean

    @property
    def is_enabled(self) -> bool:
        return self.get_boolean is True

    @property
    def is_set(self) -> bool:
        return self.__get_value(self.feature_type) is not None

    def _get_internal_feature_state(self):
        return self._held[0] or None

    internal_feature_state = property(_get_internal_feature_state, __set_feature_state)