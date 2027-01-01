from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Callable, Optional, Any, Dict, List
import json
import logging
import math
import urllib.parse
import asyncio

from featurehub_sdk.date_times import format_date_time
from featurehub_sdk.edge_service import EdgeService, _error_trace, _loggable_key, _UserContext
from featurehub_sdk.interceptors import InterceptorValue
from featurehub_sdk.strategy_attribute_country_name import StrategyAttributeCountryName
from featurehub_sdk.strategy_attribute_device_name import StrategyAttributeDeviceName
from featurehub_sdk.strategy_attribute_platform_name import StrategyAttributePlatformName

log = logging.getLogger('featurehub_sdk')


class FeatureState:
    # Python can't cope with circular dependencies, which is why this is here, FeatureState/Context are a tree
    # structure of each other, e.g. feature('X') -> raw value, ctx.feature('X').withContext(ctx).get_boolean()
    @property
    def get_value(self):
        return ""

    @property
    def locked(self):
        return False

    @property
    def id(self):
        return ""

    @property
    def get_version(self) -> int:
        return -1

    @property
    def get_key(self) -> str:
        return ""

    @property
    def get_string(self) -> Optional[str]:
        return None

    @property
    def get_number(self) -> Optional[Decimal]:
        return None

    @property
    def get_raw_json(self) -> Optional[str]:
        return None

    @property
    def get_boolean(self) -> Optional[bool]:
        return None

    @property
    def get_flag(self) -> Optional[bool]:
        return None

    @property
    def is_enabled(self) -> bool:
        return False

    @property
    def is_set(self) -> bool:
        return False

    @property
    def exists(self) -> bool:
        return False

    @property
    def key(self) -> str:
        return ""

    def with_context(self, ctx: ClientContext) -> "FeatureState":
        pass

# the RolloutX are normally generated from OpenAPI


class RolloutStrategyAttributeConditional(Enum):
    Equals = 'EQUALS'
    EndsWith = 'ENDS_WITH'
    StartsWith = 'STARTS_WITH'
    Greater = 'GREATER'
    GreaterEquals = 'GREATER_EQUALS'
    Less = 'LESS'
    LessEquals = 'LESS_EQUALS'
    NotEquals = 'NOT_EQUALS'
    Includes = 'INCLUDES'
    Excludes = 'EXCLUDES'
    Regex = 'REGEX'


class RolloutStrategyFieldType(Enum):
    String = 'STRING'
    SemanticVersion = 'SEMANTIC_VERSION'
    Number = 'NUMBER'
    Date = 'DATE'
    Datetime = 'DATETIME'
    Boolean = 'BOOLEAN'
    IpAddress = 'IP_ADDRESS'


class RolloutStrategyAttribute:
    _attr: dict

    def __init__(self, attr: dict):
        self._attr = attr

    @property
    def id(self) -> Optional[str]:
        return self._attr.get('id')

    @property
    def conditional(self) -> RolloutStrategyAttributeConditional:
        return RolloutStrategyAttributeConditional(self._attr.get('conditional'))

    @property
    def field_name(self) -> str:
        return self._attr.get('fieldName')

    @property
    def values(self) -> Optional[List[Any]]:
        return self._attr.get('values')

    @property
    def float_values(self) -> List[float]:
        return list(map(lambda x: float(x), filter(lambda x: x is not None, self.values)))

    @property
    def str_values(self) -> List[str]:
        return list(map(lambda x: str(x), filter(lambda x: x is not None, self.values)))

    @property
    def field_type(self) -> RolloutStrategyFieldType:
        return RolloutStrategyFieldType(self._attr.get('type'))


class RolloutStrategy:
    _attr: dict
    _attributes: List[RolloutStrategyAttribute]
    _has_attributes: bool

    def __init__(self, attr: dict):
        self._attr = attr

        rsa = self._attr.get('attributes')
        self._attributes = list(map(lambda x: RolloutStrategyAttribute(x), list(rsa))) if rsa else []
        # this is calculated a lot, so cache it
        self._has_attributes = len(self._attributes) > 0

    @property
    def id(self) -> Optional[str]:
        return self._attr.get('id')

    @property
    def name(self) -> Optional[str]:
        return self._attr.get('name')

    @property
    def percentage(self) -> int:
        p = self._attr.get('percentage')
        return int(p) if p is not None else 0

    @property
    def percentage_attributes(self) -> List[str]:
        pa = self._attr.get('percentageAttributes')

        return list(pa) if pa is not None else []

    @property
    def has_percentage_attributes(self) -> bool:
        pa = self._attr.get('percentageAttributes')
        return len(pa) > 0 if pa is not None else False

    @property
    def value(self) -> Optional[Any]:
        return self._attr.get('value')

    @property
    def attributes(self) -> List[RolloutStrategyAttribute]:
        return self._attributes

    @property
    def has_attributes(self) -> bool:
        return self._has_attributes

class Applied:
    _matched: bool
    _value: Any
    _strategy_id: Optional[str]
    _split: bool

    # strategy_id is the id of the strategy that matched, and split whether it was a percentage rollout
    def __init__(self, matched: bool, value: Any, strategy_id: Optional[str] = None, split: bool = False):
        self._matched = matched
        self._value = value
        self._strategy_id = strategy_id
        self._split = split

    @property
    def strategy_id(self) -> Optional[str]:
        return self._strategy_id

    @property
    def split(self) -> bool:
        return self._split

    @property
    def value(self):
        return self._value

    @property
    def matched(self):
        return self._matched


class Readiness(Enum):
    # NotReady: no features are held. Ready: features are held and current. Stale: features are held and served, but
    # may not be current (a context change is being fetched, or the connection failed or the environment is stale -
    # see the repository's connection_failed and environment_stale). Failed: final, the connection failed before any
    # features were received
    NotReady = 'NotReady'
    Ready = 'Ready'
    Stale = 'Stale'
    Failed = 'Failed'


class InternalFeatureRepository:
    # give me the raw feature from the repository level (top level features, no contexts)
    def feature(self, key: str) -> FeatureState:
        pass

    # is there an interceptor for this feature value? for a locked feature, only one registered to override locks
    def find_interceptor(self, feature_value: str, locked: bool = False) -> Optional[InterceptorValue]:
        pass

    # is the repo ready? has it had at least one set of features from any source?
    def is_ready(self) -> bool:
        pass

    # set repo to not being ready
    def not_ready(self) -> bool:
        pass

    # the detailed readiness state. repositories that only implement is_ready() report Ready or NotReady
    @property
    def readiness(self) -> Readiness:
        return Readiness.Ready if self.is_ready() else Readiness.NotReady

    # the source says the environment is stale and will send no further updates
    def mark_environment_stale(self):
        pass

    # the connection updating the repository has permanently failed
    @property
    def connection_failed(self) -> bool:
        return False

    # the environment is stale: FeatureHub will send no more updates
    @property
    def environment_stale(self) -> bool:
        return False

    # listener(readiness) is called whenever readiness changes, and at once with the current readiness. repositories
    # that don't support listeners never call it. each returns a function that removes the listener
    def register_readiness_listener(self, listener) -> Callable[[], None]:
        return lambda: None

    # listener() is called once when the connection permanently fails
    def register_connection_failed_listener(self, listener) -> Callable[[], None]:
        return lambda: None

    # listener() is called once when the environment goes stale
    def register_environment_stale_listener(self, listener) -> Callable[[], None]:
        return lambda: None

    def apply(self, strategies: List[RolloutStrategy], key: str, feature_id: str, context: "ClientContext") -> Applied:
        pass

    def notify(self, cmd: str, data: Optional):
        pass

class ClientContext:
    """holds client context"""
    # every attribute is a list of values, which can be of any type (strings, numbers, booleans, datetimes, enums...).
    # they are kept as given, and converted to the type a strategy attribute needs when it is evaluated
    _attributes: Dict[str, List[Any]]
    _repo: InternalFeatureRepository
    USER_KEY = 'userkey'
    SESSION = 'session'
    COUNTRY = 'country'
    DEVICE = 'device'
    PLATFORM = 'platform'
    VERSION = 'version'

    def __init__(self, repo: InternalFeatureRepository):
        self._repository = repo
        self._attributes = {}

    def user_key(self, value: Any) -> ClientContext:
        return self.attribute_values(ClientContext.USER_KEY, value)

    def session_key(self, value: Any) -> ClientContext:
        return self.attribute_values(ClientContext.SESSION, value)

    def country(self, value: StrategyAttributeCountryName) -> ClientContext:
        return self.attribute_values(ClientContext.COUNTRY, value)

    def device(self, value: StrategyAttributeDeviceName) -> ClientContext:
        return self.attribute_values(ClientContext.DEVICE, value)

    def platform(self, value: StrategyAttributePlatformName) -> ClientContext:
        return self.attribute_values(ClientContext.PLATFORM, value)

    def version(self, version: Any) -> ClientContext:
        return self.attribute_values(ClientContext.VERSION, version)

    # values is one value or a list (or tuple or set) of them, of any type. None removes the attribute
    def attribute_values(self, key: str, values: Any) -> ClientContext:
        if values is None:
            self._attributes.pop(key, None)
        elif isinstance(values, (list, tuple, set, frozenset)):
            self._attributes[key] = list(values)
        else:
            self._attributes[key] = [values]
        return self

    def clear(self) -> ClientContext:
        self._attributes.clear()
        return self

    # the first value of an attribute, or default_value if it isn't set or has no values
    def get_attr(self, key: str, default_value: Optional[Any] = None) -> Optional[Any]:
        values = self._attributes.get(key)
        return values[0] if values else default_value

    # all the values of an attribute (a copy), or None if it isn't set
    def get_attr_values(self, key: str) -> Optional[List[Any]]:
        values = self._attributes.get(key)
        return None if values is None else list(values)

    # the session if set, else the userkey; several values are joined with ","
    @property
    def default_percentage_key(self) -> Optional[str]:
        for key in (ClientContext.SESSION, ClientContext.USER_KEY):
            values = self.get_attr_values(key)
            if values and (len(values) > 1 or values[0] not in (None, '')):
                return ','.join('' if v is None else wire_value(v) for v in values)
        return None

    def is_enabled(self, name: str) -> bool:
        return self.feature(name).is_enabled

    def feature(self, name: str) -> FeatureState:
        # context never matters as the repository always reflects the correctly evaluated state
        return self._repository.feature(name)

    def is_set(self, name: str) -> bool:
        return self.feature(name).is_set

    def get_number(self, name: str) -> Optional[Decimal]:
        return self.feature(name).get_number

    def get_string(self, name: str) -> Optional[str]:
        return self.feature(name).get_string

    def get_json(self, name: str) -> Optional[any]:
        val = self.feature(name).get_raw_json
        return json.loads(val) if val else None

    def get_raw_json(self, name: str) -> Optional[str]:
        return self.feature(name).get_raw_json

    def get_flag(self, name: str) -> Optional[bool]:
        return self.feature(name).get_flag

    def get_boolean(self, name: str) -> Optional[bool]:
        return self.feature(name).get_boolean

    def exists(self, name: str) -> bool:
        return self.feature(name).exists

    async def build(self) -> ClientContext:
        pass

    def build_sync(self) -> ClientContext:
        pass


# gives a context its config's edge service as it is now, or None once the config is closed
CurrentEdge = Callable[[], Optional[EdgeService]]


# passive polling: a refresh that fails, a custom edge service's included, never fails the read that asked for it
# (featurehub-protocol.yaml polling_transport.failed_refresh)
def _refresh_if_stale(edge: EdgeService, current_edge: Optional[CurrentEdge]):
    try:
        if current_edge is not None:
            edge = current_edge()
        if edge is not None:  # it is None once the config is closed
            edge.refresh_if_stale()
    except Exception as err:
        log.warning("failed to refresh featurehub features, using the ones held: %s", _error_trace(err))


# closes an edge service whose config was closed while something was starting it, as that may have started it again
def _close_if_replaced(edge: EdgeService, current_edge: Optional[CurrentEdge]):
    if current_edge is not None and current_edge() is not edge:
        edge.close()


class ClientEvalFeatureContext(ClientContext):
    _edge: EdgeService

    # with current_edge (every context a config makes has it), nothing is fetched once the config is closed
    # (featurehub-protocol.yaml transport.one_connection), and a config started again is used from then on
    def __init__(self, repo: InternalFeatureRepository, edge: EdgeService,
                 current_edge: Optional[CurrentEdge] = None):
        super().__init__(repo)
        self._edge = edge
        self._get_edge = current_edge

    async def build(self) -> ClientContext:
        edge = self._edge if self._get_edge is None else self._get_edge()
        if edge is not None:
            try:
                await edge.poll()
            finally:
                _close_if_replaced(edge, self._get_edge)
        return self

    def build_sync(self) -> ClientContext:
        # assumes you have already dont an init yourself and the repository is up and going, you should
        # use this on your server instances
        return self

    def feature(self, name: str) -> FeatureState:
        _refresh_if_stale(self._edge, self._get_edge)
        return self._repository.feature(name).with_context(self)


# how a context attribute value is written when sent to FeatureHub (the protocol's wire_value)
def wire_value(value: Any) -> str:
    if isinstance(value, Enum):
        value = value.value
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        # as JavaScript's String(n) does
        if math.isnan(value):
            return 'NaN'
        if math.isinf(value):
            return 'Infinity' if value > 0 else '-Infinity'
        # repr has the same digits as JavaScript, but it uses an exponent for other sizes, and pads it
        if value == 0:
            return '0'
        if 1e-6 <= abs(value) < 1e21:
            digits = format(Decimal(repr(value)), 'f')
            return digits.rstrip('0').rstrip('.') if '.' in digits else digits
        digits, exponent = repr(value).split('e')
        return f"{digits}e{int(exponent):+d}"
    if isinstance(value, Decimal):
        if not value.is_finite():
            return wire_value(float(value))
        return str(int(value)) if value == value.to_integral_value() else wire_value(float(value))
    if isinstance(value, datetime):
        # UTC to the second (any fraction dropped); a naive datetime is UTC, never local time
        return format_date_time(value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc))
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


# encoded as JavaScript's encodeURIComponent does
def _encode_component(value: str) -> str:
    return urllib.parse.quote(value, safe="-_.!~*'()")


# the x-featurehub header for server evaluated keys: for each attribute the encoded key + "=" + the encoded values
# joined by ",", sorted and joined by ",". empty if there are no attributes
def x_featurehub_header(attributes: Dict[str, Any]) -> str:
    parts = []
    for key, values in attributes.items():
        if values is None:
            continue
        if not isinstance(values, (list, tuple)):
            values = [values]
        values = [wire_value(v) for v in values if v is not None]
        if not values:
            continue
        parts.append(_encode_component(str(key)) + "=" + _encode_component(",".join(values)))
    return ",".join(sorted(parts))


# the attributes as they are sent to a source that is told the context: name -> its values as strings (wire_value),
# userkey first. attributes with no values are left out
def wire_attributes(attributes: Dict[str, Any]) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    for key in sorted(attributes, key=lambda k: k != ClientContext.USER_KEY):
        values = attributes[key]
        if values is None:
            continue
        if not isinstance(values, (list, tuple)):
            values = [values]
        values = [wire_value(v) for v in values if v is not None]
        if values:
            result[key] = values
    return result


class InvalidContextError(ValueError):
    """an evaluation context with a value that is not a string, number, boolean or date-time (or a list of them)"""


class AnotherUserError(InvalidContextError):
    """a context for another user than the one whose features a config with a server evaluated key (or send_context)
    has: it is for one user, ever. every other user needs a FeatureHubConfig of their own"""


# the attribute names FeatureHub knows (the Edge API's StrategyAttributeWellKnownNames), recognised case-insensitively
WELL_KNOWN_ATTRIBUTES = ('device', 'country', 'platform', 'userkey', 'session', 'version')

_CONTEXT_VALUE_TYPES = (str, int, float, Decimal, bool, date, datetime, Enum)


# an evaluation context in map form (as OpenFeature's, or a request's query parameters) as FeatureHub attributes
# (featurehub-protocol.yaml encoding.evaluation_context): null values are skipped, targetingKey or userkey (in any case)
# becomes userkey with its value stringified, the well known names are lowercased, and any other name is kept as it
# is. userkey comes first. raises InvalidContextError for a value that is not allowed (an object, or a list holding one)
def map_evaluation_context(context: Optional[Dict[str, Any]]) -> Dict[str, List[Any]]:
    mapped: Dict[str, List[Any]] = {}
    for key, value in (context or {}).items():
        if value is None:
            continue
        values = list(value) if isinstance(value, (list, tuple)) else [value]
        for v in values:
            if v is not None and not isinstance(v, _CONTEXT_VALUE_TYPES):
                raise InvalidContextError(f"context attribute {_loggable_key(key)} has a value that is not allowed: "
                                          f"{type(v).__name__}")
        values = [v for v in values if v is not None]
        name = str(key)
        if name.lower() in ('targetingkey', ClientContext.USER_KEY):
            name = ClientContext.USER_KEY
            values = [wire_value(v) for v in values]
        elif name.lower() in WELL_KNOWN_ATTRIBUTES:
            name = name.lower()
        mapped[name] = values
    return {k: mapped[k] for k in sorted(mapped, key=lambda k: k != ClientContext.USER_KEY)}


class ServerEvalFeatureContext(ClientContext):
    # server eval feature context needs to evaluate the context on the server, so we need to wrap up the
    # context in a bunch of url encoded key value pairs and send it off to the edge service to be updated and
    # refreshed.
    # a FeatureHubConfig has ONE user, and one context, for all of these: they share the edge service and its repository,
    # so building one with other attributes changes the features every other one reads. see the README
    _current_edge: Optional[EdgeService]

    # current_edge is as ClientEvalFeatureContext's, and user_context is the config's
    def __init__(self, repo: InternalFeatureRepository, edge: EdgeService,
                 current_edge: Optional[CurrentEdge] = None, user_context: Optional[_UserContext] = None):
        super().__init__(repo)
        self._current_edge = edge
        self._get_edge = current_edge
        if user_context is None:  # not made by a config: contexts with the same edge service have the same user
            user_context = edge.__dict__.setdefault('_user_context', _UserContext())
        self._user_context = user_context
        # the attributes last built, which it goes back to if other ones are refused
        self._built: Dict[str, List[Any]] = {}

    # before an edge service that doesn't do so itself is told the context with this number. a listener that is told may
    # change the context again there and then, or ask for the same one: returns False if that leaves nothing to tell it, as
    # the older context must not be asked for after the newer one
    def _make_stale(self, edge: EdgeService, header: str, attributes: Dict[str, List[str]], number: int) -> bool:
        # asked for again, after it failed: what a store has brought since is this context's, and stays in use
        # (featurehub-protocol.yaml polling_transport.context_changed.same_context)
        if edge._makes_repository_stale is True or self._user_context.is_marked(number):
            return True
        # the features awaited from here on aren't those it was last asked for, so a listener that changes the context back
        # to that one has to ask again
        edge.context_header = None
        self._repository.not_ready()
        return self._user_context.number == number and \
            not (header == edge.context_header and edge.same_attributes(attributes))

    # raises AnotherUserError if its user key isn't that of the config's one user (none, or an empty one, is an
    # anonymous user). nothing is requested, and the features stay as they are
    async def build(self) -> ClientContext:
        new_header, attributes = x_featurehub_header(self._attributes), wire_attributes(self._attributes)
        if not self._user_context.is_the_user(','.join(attributes.get(ClientContext.USER_KEY, []))):
            self._attributes = dict(self._built)
            raise AnotherUserError("a server evaluated key is for one user, and this config already has another one's "
                                   "features. close it, and create a new FeatureHubConfig for this user")
        self._built = {name: list(values) for name, values in self._attributes.items()}
        # before asking which connection there is, so that one that replaces it from now on starts with this context
        number = self._user_context.change(new_header, attributes)

        replaced, times = None, 0  # the edge service it was last given to, and how many times that had been reused
        while True:
            edge = self._current_edge if self._get_edge is None else self._get_edge()
            if edge is None:  # the config is closed, so nothing can be fetched: the last features are kept
                if self._user_context.mark(number):  # but they are not for these attributes
                    self._repository.not_ready()
                return self
            reused = getattr(edge, '_times_reused', 0)
            if edge is replaced and reused == times:  # not if the same one has been given again
                return self
            try:
                # compared with the context the edge service has, not one this object last sent: another context may
                # have changed it since, and then these attributes have to be fetched again
                # (until there has been a context, an empty one is what it starts with)
                if (edge.context_header is not None or number == 0) and new_header == (edge.context_header or '') and \
                        edge.same_attributes(attributes):
                    await edge.same_context()  # its features may still be on their way, or have failed to come
                elif replaced is not None and edge.context_header is not None:
                    await edge.same_context()  # changed again meanwhile: the newest context's features are waited for
                elif not self._make_stale(edge, new_header, attributes, number):
                    if edge.context_header is not None:
                        await edge.same_context()
                else:
                    edge.context_header = new_header
                    answered = getattr(self._repository, '_sets_received', None)
                    try:
                        await edge.context_change(new_header, attributes)
                    except BaseException:
                        # one of your own has no features for it, so it is told again when a context is next built. unless
                        # it had brought them by then
                        if edge._makes_repository_stale is not True and edge.context_header == new_header and \
                                getattr(self._repository, '_sets_received', None) == answered:
                            edge.context_header = None
                        raise
                    finally:
                        # if it was replaced, or had stopped, it may have done nothing: the next connection's to do
                        if edge._replaced is not True and edge._stopped_for_good is not True:
                            self._user_context.mark(number)
            finally:
                _close_if_replaced(edge, self._get_edge)
            replaced, times = edge, reused  # if it has been, the features are the new connection's to bring

    def build_sync(self) -> ClientContext:
        asyncio.run(self.build())
        return self

    def feature(self, name: str) -> FeatureState:
        _refresh_if_stale(self._current_edge, self._get_edge)
        return super().feature(name)

