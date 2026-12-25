# Rollout strategy evaluation, as specified by featurehub-sdk-docs specs/rollout-strategies.yaml and checked against
# its golden fixture (featurehub_sdk/test/fixtures/typescript_golden.json).
#
# Numbers are strict (js_conversions.strict_number): a finite number, or a string that is exactly a decimal integer or
# float, never JavaScript's parseInt/parseFloat prefix rules.
import datetime
import logging
import math
import re
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from murmurhash2 import murmurhash3

from featurehub_sdk.date_times import Clock, format_date_time, parse_instant, utc_now
from featurehub_sdk.semver import SemVer, SemVerRange

from featurehub_sdk.client_context import ClientContext, RolloutStrategyAttributeConditional, \
    RolloutStrategyFieldType, RolloutStrategy, RolloutStrategyAttribute, Applied, wire_value

log = logging.getLogger('featurehub_sdk')

Conditional = RolloutStrategyAttributeConditional


class PercentageCalculator:
    def determine_client_percentage(self, percentage_text: str, feature_id: str) -> float:
        pass


class Murmur3PercentageCalculator(PercentageCalculator):
    MAX_PERCENTAGE = 1000000
    SEED = 0

    def determine_client_percentage(self, percentage_text: str, feature_id: str) -> float:
        result = murmurhash3(bytes(percentage_text + feature_id, 'utf-8'), Murmur3PercentageCalculator.SEED)
        return math.floor(result / math.pow(2, 32) * Murmur3PercentageCalculator.MAX_PERCENTAGE)


class _Invalid(Exception):
    """a value that can't be evaluated (an invalid pattern, address or block): the attribute doesn't match"""


# the text form of a value, as the specification's js_to_string: whole floats without a fraction, true/false
def _text(value: Any) -> str:
    return '' if value is None else wire_value(value)


def _values(attr: RolloutStrategyAttribute) -> List[Any]:
    return [v for v in (attr.values or []) if v is not None]


def _any(values: Iterable[Any], test: Callable[[Any], bool]) -> bool:
    for v in values:
        if test(v):
            return True
    return False


# as _any, for values that may be invalid (a pattern, an address or a block): one that is doesn't match, and doesn't stop
# the others from matching, whatever their order
def _any_valid(values: Iterable[Any], test: Callable[[Any], bool]) -> bool:
    def valid_and_matches(v):
        try:
            return test(v)
        except Exception:
            return False
    return _any(values, valid_and_matches)


def _utf16(s: str) -> bytes:
    # strings are ordered by UTF-16 code unit, as in the other SDKs
    return s.encode('utf-16-be', 'surrogatepass')


def _plain(value: Any) -> Any:
    # e.g. StrategyAttributeCountryName: matched by its value
    return value.value if isinstance(value, Enum) else value


class StrategyMatcher:
    # whether a value from the context converts to this matcher's type (rollout-strategies.yaml
    # algorithm.attributes_match): one that doesn't is dropped, as if the context had not supplied it. a matcher that
    # doesn't say accepts everything
    def accepts(self, supplied_value: Any) -> bool:
        return True

    # supplied_value is one value from the context. a matcher never raises: anything it can't evaluate doesn't match
    def match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        supplied_value = _plain(supplied_value)
        if supplied_value is None:
            return False
        try:
            return self._match(supplied_value, attr)
        except _Invalid:
            return False
        except Exception:
            log.debug("featurehub strategy attribute %s could not be evaluated", attr.field_name, exc_info=True)
            return False

    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        return False


class MatcherRepository:
    def find_matcher(self, attr: RolloutStrategyAttribute) -> StrategyMatcher:
        pass


class FallthroughMatcher(StrategyMatcher):
    pass


def _string_match(supplied: str, conditional: Conditional, values: List[str]) -> bool:
    if conditional == Conditional.Equals:
        return supplied in values
    if conditional == Conditional.NotEquals:
        return supplied not in values
    if conditional == Conditional.StartsWith:
        return _any(values, lambda v: supplied.startswith(v))
    if conditional == Conditional.EndsWith:
        return _any(values, lambda v: supplied.endswith(v))
    if conditional == Conditional.Includes:
        return _any(values, lambda v: v in supplied)
    if conditional == Conditional.Excludes:
        return not _any(values, lambda v: v in supplied)
    if conditional == Conditional.Regex:
        return _any_valid(values, lambda v: _regex(v).search(supplied) is not None)
    s = _utf16(supplied)
    if conditional == Conditional.Greater:
        return _any(values, lambda v: s > _utf16(v))
    if conditional == Conditional.GreaterEquals:
        return _any(values, lambda v: s >= _utf16(v))
    if conditional == Conditional.Less:
        return _any(values, lambda v: s < _utf16(v))
    if conditional == Conditional.LessEquals:
        return _any(values, lambda v: s <= _utf16(v))
    return False


# JavaScript's whitespace (\s) and everything else (\S), as the characters of a class
_JS_SPACE = '\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
_JS_NOT_SPACE = ('\\x00-\x08\x0e-\x1f!-\u009f\u00a1-\u167f\u1681-\u1fff\u200b-\u2027\u202a-\u202e\u2030-\u205e'
                 '\u2060-\u2fff\u3001-\ufefe\uff00-\U0010ffff')

# the letters that mean something after a backslash in JavaScript; any other is itself (Python has more: \A, \Z, \a)
_JS_ESCAPES = 'dDwWsSbBfnrtvcxu'
# whether a pattern has a named group is found once its escapes and classes, which can look like one, are taken out
_ESCAPE_OR_CLASS = re.compile(r'\\.|\[(?:\\.|[^\]\\])*\]', re.DOTALL)
_NAMED_GROUP = re.compile(r'\(\?<[^=!]')
_COUNTED = re.compile(r'(?<!\\)\{[0-9]+(,[0-9]*)?\}$')
_HEX = re.compile(r'x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}')


# { is only a quantifier in these forms; anywhere else it is itself
_QUANTIFIER = re.compile(r'\{[0-9]+(,[0-9]*)?\}')
# what can follow (? : a group that isn't captured, looks around, is named or changes flags for itself alone. Python has
# more, (?i) for the whole pattern among them
_GROUP = re.compile(r'\(\?(:|=|!|<=|<!|<[^=!]|[ims]*(-[ims]+)?:)')


# an escape (pattern[i] is the backslash) that is the same inside a class and outside, as a Python one, and where it ends
def _js_escape(pattern: str, i: int) -> Tuple[str, int]:
    n = pattern[i + 1]
    if n in 'xu':
        found = _HEX.match(pattern, i + 1)
        return ('\\' + found.group(), found.end()) if found else (n, i + 2)
    if n.isascii() and n.isalpha() and n not in _JS_ESCAPES:
        return n, i + 2
    return '\\' + n, i + 2


# one member of a class at pattern[i]: its Python text, whether it is a set of characters (\w), and where it ends
def _js_class_atom(pattern: str, i: int) -> Tuple[str, bool, int]:
    c = pattern[i]
    if c != '\\' or i + 1 == len(pattern):
        return ('\\' + c if c in '[-&|~^' else c), False, i + 1
    n = pattern[i + 1]
    if n in 'sS':
        return (_JS_SPACE if n == 's' else _JS_NOT_SPACE), True, i + 2
    if n in 'dDwW':
        return c + n, True, i + 2
    text, end = _js_escape(pattern, i)
    return text, False, end


# a character class (pattern[i] is its [) as a Python one, and where it ends. a hyphen next to a set of characters is
# itself ([\w-.]), where Python raises an error; [^] is any character and [] none
def _js_class(pattern: str, i: int) -> Tuple[str, int]:
    i += 1
    negated = pattern.startswith('^', i)
    if negated:
        i += 1
    if pattern.startswith(']', i):
        return (r'[\s\S]' if negated else '(?!)'), i + 1
    out = ['[^' if negated else '[']
    while i < len(pattern) and pattern[i] != ']':
        text, is_set, i = _js_class_atom(pattern, i)
        out.append(text)
        if pattern.startswith('-', i) and i + 1 < len(pattern) and pattern[i + 1] != ']':
            to, to_is_set, i = _js_class_atom(pattern, i + 1)
            out.append((r'\-' if is_set or to_is_set else '-') + to)
    if i >= len(pattern):
        raise _Invalid()
    return ''.join(out) + ']', i + 1


# an ECMAScript pattern as a Python one (rollout-strategies.yaml js_conversions.regex, regex_vectors): \d, \w and \b are
# ASCII, \s is JavaScript's whitespace, (?<name>...) and \k<name> are named groups (\k is the letter k in a pattern
# without any, and \p and \P always letters), $ is the end of the string only
# (Python's also matches before a final newline), and classes and needless escapes are read as JavaScript does
def _js_pattern(pattern: str) -> str:
    named_groups = _NAMED_GROUP.search(_ESCAPE_OR_CLASS.sub('', pattern)) is not None
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == '\\' and i + 1 < len(pattern):
            n = pattern[i + 1]
            if n in 'sS':
                text, end = f"[{'^' if n == 'S' else ''}{_JS_SPACE}]", i + 2
            elif n == 'k' and named_groups:
                if not pattern.startswith('<', i + 2) or '>' not in pattern[i + 3:]:
                    raise _Invalid()
                end = pattern.index('>', i + 3)
                text, end = f'(?P={pattern[i + 3:end]})', end + 1
            else:
                text, end = _js_escape(pattern, i)
        elif c == '[':
            text, end = _js_class(pattern, i)
        elif c == '$':
            text, end = r'\Z', i + 1
        elif c == '.':
            text, end = '[^\n\r\u2028\u2029]', i + 1
        elif c == '{' and not _QUANTIFIER.match(pattern, i):
            text, end = r'\{', i + 1
        elif pattern.startswith('(?', i) and not _GROUP.match(pattern, i):
            raise _Invalid()
        elif c == '+' and (out[-1:] in (['*'], ['+'], ['?']) or _COUNTED.search(''.join(out))):
            raise _Invalid()  # a possessive quantifier: only Python has them
        elif pattern.startswith('(?<', i) and not pattern.startswith(('(?<=', '(?<!'), i):
            text, end = '(?P<', i + 3
        else:
            text, end = c, i + 1
        out.append(text)
        i = end
    return ''.join(out)


def _regex(pattern: str) -> re.Pattern:
    try:
        return re.compile(_js_pattern(pattern), re.ASCII)
    except (re.error, ValueError):
        raise _Invalid()


class StringMatcher(StrategyMatcher):
    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        return _string_match(_text(supplied_value), attr.conditional, [_text(v) for v in _values(attr)])


_NUMBER = re.compile(r'[+-]?[0-9]+(\.[0-9]+)?')


# strict_number: a finite number, or a string that is exactly a decimal integer or float ("12", "-0.5"; not "12abc",
# "1e3", " 3" or ".5"); else None
def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, Decimal)) and not (isinstance(value, str) and _NUMBER.fullmatch(value)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):  # an integer too big for a float, or a signalling NaN
        return None
    return number if math.isfinite(number) else None


class NumberMatcher(StrategyMatcher):
    def accepts(self, supplied_value: Any) -> bool:
        return _number(_plain(supplied_value)) is not None

    # INCLUDES, EXCLUDES, STARTS_WITH, ENDS_WITH and REGEX never match a NUMBER (rollout-strategies.yaml 2.0.0
    # matchers.NUMBER): 1.x applied them to the number written as a string, which had no useful meaning
    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        supplied = _number(supplied_value)
        if supplied is None:  # not a number, so nothing matches
            return False
        conditional = attr.conditional
        values = [n for n in (_number(v) for v in _values(attr)) if n is not None]  # values that aren't numbers are ignored

        if conditional == Conditional.Equals:
            return _any(values, lambda v: supplied == v)
        if conditional == Conditional.NotEquals:
            return not _any(values, lambda v: supplied == v)
        if conditional == Conditional.Greater:
            return _any(values, lambda v: supplied > v)
        if conditional == Conditional.GreaterEquals:
            return _any(values, lambda v: supplied >= v)
        if conditional == Conditional.Less:
            return _any(values, lambda v: supplied < v)
        if conditional == Conditional.LessEquals:
            return _any(values, lambda v: supplied <= v)
        return False


class SemanticVersionMatcher(StrategyMatcher):
    """SemVer 2.0.0 versions compared by precedence, and node-semver ranges for INCLUDES / EXCLUDES
    (rollout-strategies.yaml 2.0.0 matchers.SEMANTIC_VERSION)"""

    def accepts(self, supplied_value: Any) -> bool:
        return SemVer.parse(_text(_plain(supplied_value))) is not None

    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        # a supplied value that is not a version never matches, whatever the conditional
        supplied = SemVer.parse(_text(supplied_value))
        if supplied is None:
            return False
        texts = [_text(v) for v in _values(attr)]
        conditional = attr.conditional

        if conditional in (Conditional.Includes, Conditional.Excludes):
            # values that are not ranges are ignored
            ranges = [r for r in (SemVerRange.parse(t) for t in texts) if r is not None]
            included = _any(ranges, lambda r: r.test(supplied))
            return included if conditional == Conditional.Includes else not included

        # values that are not versions are ignored
        versions = [v for v in (SemVer.parse(t) for t in texts) if v is not None]
        if conditional == Conditional.Equals:
            return _any(versions, lambda v: supplied.compare(v) == 0)
        if conditional == Conditional.NotEquals:
            return not _any(versions, lambda v: supplied.compare(v) == 0)
        if conditional == Conditional.Greater:
            return _any(versions, lambda v: supplied.compare(v) > 0)
        if conditional == Conditional.GreaterEquals:
            return _any(versions, lambda v: supplied.compare(v) >= 0)
        if conditional == Conditional.Less:
            return _any(versions, lambda v: supplied.compare(v) < 0)
        if conditional == Conditional.LessEquals:
            return _any(versions, lambda v: supplied.compare(v) <= 0)
        return False  # STARTS_WITH, ENDS_WITH and REGEX never match


# the supplied value as a UTC datetime (date_times.parse_instant): ISO-8601 only, and UTC when it has no offset. None if
# it isn't a date-time
def _instant(value: Any) -> Optional[datetime.datetime]:
    return parse_instant(value)


class DateMatcher(StrategyMatcher):
    # not strftime, whose %Y has fewer than 4 digits for an early year on some platforms
    def _format(self, instant: datetime.datetime) -> str:
        return instant.date().isoformat()

    def _value(self, value: Any) -> str:
        # DATE values are compared as they are: they should already be YYYY-MM-DD
        return _text(value)

    def accepts(self, supplied_value: Any) -> bool:
        return _instant(_plain(supplied_value)) is not None

    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        instant = _instant(supplied_value)
        if instant is None:
            return False
        return _string_match(self._format(instant), attr.conditional, [self._value(v) for v in _values(attr)])


class DateTimeMatcher(DateMatcher):
    def _format(self, instant: datetime.datetime) -> str:
        return format_date_time(instant)

    # a value that is an ISO-8601 date-time is normalised as the supplied one is (UTC, to the second), so both sides
    # are compared to the second; anything else is used as it is
    def _value(self, value: Any) -> str:
        instant = parse_instant(value)
        return _text(value) if instant is None else format_date_time(instant)


# matchers.BOOLEAN to_bool: a boolean, or "true" / "false" in any case with nothing around it; anything else is None
def _to_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ('true', 'false'):
        return value.lower() == 'true'
    return None


class BooleanMatcher(StrategyMatcher):
    def accepts(self, supplied_value: Any) -> bool:
        return _to_bool(_plain(supplied_value)) is not None

    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        supplied = _to_bool(supplied_value)
        # values that aren't booleans are ignored; with none left nothing matches, NOT_EQUALS included
        values = [b for b in (_to_bool(v) for v in _values(attr)) if b is not None]
        if supplied is None or not values:
            return False
        if attr.conditional == Conditional.Equals:
            return supplied == values[0]
        if attr.conditional == Conditional.NotEquals:
            return supplied != values[0]
        return False


# IPv4 addresses in dotted quad or the short forms, each part decimal, octal (leading 0) or hex (leading 0x)
def _ip_part(s: str):
    i, base, digits = 0, 10, '0123456789'
    if len(s) > 1 and s[0] == '0':
        if s[1] in 'xX':
            i, base, digits = 2, 16, '0123456789abcdefABCDEF'
        elif s[1].isdigit():
            i, base, digits = 1, 8, '01234567'
    start, n = i, 0
    while i < len(s) and s[i] in digits:
        n = (n * base + int(s[i], 16)) & 0xFFFFFFFF
        i += 1
    if i == start:
        raise _Invalid()
    return n, i


def _ip_to_int(ip: str) -> int:
    parts = []
    rest = ip
    while rest and len(parts) < 4:
        if parts:
            if rest[0] != '.':
                raise _Invalid()
            rest = rest[1:]
        n, used = _ip_part(rest)
        parts.append(n)
        rest = rest[used:]
    if rest or not parts:
        raise _Invalid()
    # the last part fills the bytes the others don't: a.b is a (8 bits) then b (24 bits)
    limits = {1: [0xFFFFFFFF], 2: [0xFF, 0xFFFFFF], 3: [0xFF, 0xFF, 0xFFFF], 4: [0xFF] * 4}[len(parts)]
    if any(p > limit for p, limit in zip(parts, limits)):
        raise _Invalid()
    value = 0
    for i, p in enumerate(parts[:-1]):
        value |= p << (24 - 8 * i)
    return value | parts[-1]


# a block as (network, mask): CIDR (10.0.0.0/8), dotted mask (172.16.0.0/255.240.0.0) or a single address (/32)
def _ip_block(block: str):
    if block.count('/') > 1:
        raise _Invalid()
    address, _, mask = block.partition('/')
    if not mask:
        bits = 32
    elif '.' in mask:
        mask_value = _ip_to_int(mask)
        bits = next((b for b in range(32, -1, -1) if mask_value == (0xFFFFFFFF << (32 - b)) & 0xFFFFFFFF), None)
        if bits is None:
            raise _Invalid()
    elif re.fullmatch(r'[0-9]{1,2}', mask) and int(mask) <= 32:
        bits = int(mask)
    else:
        raise _Invalid()
    mask_value = (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF if bits else 0
    return _ip_to_int(address) & mask_value, mask_value


def _block_contains(block, supplied) -> bool:
    network, mask = block
    first, supplied_mask = supplied
    last = first | (~supplied_mask & 0xFFFFFFFF)
    return (first & mask) == network and (last & mask) == network


class IPNetworkMatcher(StrategyMatcher):
    def accepts(self, supplied_value: Any) -> bool:
        try:
            _ip_block(_text(_plain(supplied_value)))
            return True
        except Exception:  # not an IPv4 address or block, IPv6 included
            return False

    def _match(self, supplied_value: Any, attr: RolloutStrategyAttribute) -> bool:
        supplied = _ip_block(_text(supplied_value))  # a single address, or a block whose addresses must all be in
        contains = lambda v: _block_contains(_ip_block(_text(v)), supplied)
        if attr.conditional in (Conditional.Equals, Conditional.Includes):
            return _any_valid(_values(attr), contains)
        if attr.conditional in (Conditional.NotEquals, Conditional.Excludes):
            # an invalid block raises, so nothing matches: an address can't be said to be outside a block that can't be
            # read (rollout-strategies.yaml matchers.IP_ADDRESS.invalid)
            return not _any(_values(attr), contains)
        return False


class MatcherRegistry(MatcherRepository):
    _MATCHERS = {
        RolloutStrategyFieldType.String: StringMatcher(),
        RolloutStrategyFieldType.Date: DateMatcher(),
        RolloutStrategyFieldType.Datetime: DateTimeMatcher(),
        RolloutStrategyFieldType.SemanticVersion: SemanticVersionMatcher(),
        RolloutStrategyFieldType.Number: NumberMatcher(),
        RolloutStrategyFieldType.Boolean: BooleanMatcher(),
        RolloutStrategyFieldType.IpAddress: IPNetworkMatcher(),
    }

    def find_matcher(self, attr: RolloutStrategyAttribute) -> StrategyMatcher:
        try:
            return self._MATCHERS.get(attr.field_type, FallthroughMatcher())
        except ValueError:  # a field type this SDK doesn't know
            return FallthroughMatcher()


def _js_truthy(value: Any) -> bool:
    if value is None or value is False or value == '':
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool) and (value == 0 or math.isnan(value)):
        return False
    return True


# the text of a percentage attribute: a single value if truthy, else "<none>"; several values joined with ","
def _percentage_attribute_text(values: Optional[List[Any]]) -> str:
    if values is None:
        return '<none>'
    if len(values) == 1:
        return _text(values[0]) if _js_truthy(values[0]) else '<none>'
    return ','.join(_text(v) for v in values)


class ApplyFeature:
    _percentageCalculator: PercentageCalculator
    _matcherRepository: MatcherRepository

    # clock gives the current time (UTC), for a DATE or DATETIME attribute the context doesn't supply. tests can fix it
    def __init__(self, percentage_calculator: Optional[PercentageCalculator] = None,
                 matcher_repository: Optional[MatcherRepository] = None,
                 clock: Optional[Clock] = None):
        self._percentageCalculator = percentage_calculator if percentage_calculator is not None \
            else Murmur3PercentageCalculator()
        self._matcherRepository = matcher_repository if matcher_repository is not None else MatcherRegistry()
        self._clock = clock if clock is not None else utc_now

    def apply(self, strategies: List[RolloutStrategy], key: str, feature_value_id: str,
              context: ClientContext) -> Applied:
        if context is None or strategies is None or len(strategies) == 0:
            return Applied(False, None)

        percentage: Optional[float] = None
        percentage_key: Optional[str] = None
        base_percentage: Dict[str, float] = {}  # per percentage key, the share used so far
        default_percentage_key = context.default_percentage_key

        for rsi in strategies:
            if rsi.percentage != 0 and (default_percentage_key or rsi.has_percentage_attributes):
                new_percentage_key = self.determine_percentage_key(context, rsi)
                base_percentage.setdefault(new_percentage_key, 0)

                # the percentage is only recalculated when the key changes
                if percentage is None or new_percentage_key != percentage_key:
                    percentage_key = new_percentage_key
                    percentage = self._percentageCalculator.determine_client_percentage(percentage_key,
                                                                                        feature_value_id)

                # percentage only strategies stack; one with attributes compares against its own percentage alone
                use_base_percentage = 0 if rsi.has_attributes else base_percentage[new_percentage_key]

                if percentage <= (use_base_percentage + rsi.percentage):
                    if not rsi.has_attributes or self.match_attribute(context, rsi):
                        return Applied(True, rsi.value, rsi.id, True)

                if not rsi.has_attributes:
                    base_percentage[percentage_key] = base_percentage[percentage_key] + rsi.percentage

            if rsi.percentage == 0 and rsi.has_attributes and self.match_attribute(context, rsi):
                return Applied(True, rsi.value, rsi.id, False)

        return Applied(False, None)

    # every attribute must match. an attribute matches if any of the context's values for it does, or for NOT_EQUALS and
    # EXCLUDES if every one does
    def match_attribute(self, context: ClientContext, rs: RolloutStrategy) -> bool:
        for attr in rs.attributes:
            supplied = context.get_attr_values(attr.field_name)

            # an absent date or date-time (or an empty "now") is today / now
            if supplied is None or (len(supplied) == 0 and attr.field_name.lower() == 'now'):
                current = self._clock()
                field_type = self._field_type(attr)
                if field_type == RolloutStrategyFieldType.Date:
                    supplied = [current.astimezone(datetime.timezone.utc).date().isoformat()]
                elif field_type == RolloutStrategyFieldType.Datetime:
                    supplied = [format_date_time(current)]

            if supplied is None:
                return False

            matcher = self._matcherRepository.find_matcher(attr)
            # elements that don't convert to the attribute's type are dropped, as if not supplied; with none left the
            # attribute doesn't match, whatever the conditional (and is not given the date fallback above)
            supplied = [v for v in supplied if v is not None and self._accepts(matcher, v)]
            if not supplied:
                return False

            if not self._combine(attr)(matcher.match(v, attr) for v in supplied):
                return False

        return True

    # the attribute's type, or None for one this SDK doesn't know (which never matches)
    @staticmethod
    def _field_type(attr: RolloutStrategyAttribute) -> Optional[RolloutStrategyFieldType]:
        try:
            return attr.field_type
        except ValueError:
            return None

    # a value the matcher can't even check doesn't convert to its type
    @staticmethod
    def _accepts(matcher: StrategyMatcher, value: Any) -> bool:
        try:
            return matcher.accepts(value)
        except Exception:
            log.debug("featurehub context value could not be converted", exc_info=True)
            return False

    # NOT_EQUALS and EXCLUDES ask that none of the context's values is excluded, so every element must match (each
    # still judged by the type's own matcher); every other conditional needs one (algorithm.attributes_match.negation)
    @staticmethod
    def _combine(attr: RolloutStrategyAttribute):
        try:
            conditional = attr.conditional
        except ValueError:  # a conditional this SDK doesn't know
            return any
        return all if conditional in (Conditional.NotEquals, Conditional.Excludes) else any

    @staticmethod
    def determine_percentage_key(context: ClientContext, rs: RolloutStrategy) -> str:
        if not rs.has_percentage_attributes:
            return context.default_percentage_key

        return "$".join(_percentage_attribute_text(context.get_attr_values(name)) for name in rs.percentage_attributes)
