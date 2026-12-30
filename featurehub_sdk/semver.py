# SemVer 2.0.0 versions and node-semver 7 ranges, for the SEMANTIC_VERSION matcher (rollout-strategies.yaml 2.0.0
# matchers.SEMANTIC_VERSION).
#
# The range parsing is a port of node-semver 7's Range and Comparator with their default options (not loose,
# includePrerelease false): the same regular expressions and the same rewriting steps, so that a range means here
# exactly what it means to node-semver.
from __future__ import annotations

import re
from functools import total_ordering
from typing import List, Optional, Tuple

# the largest integer node-semver accepts in a version (Number.MAX_SAFE_INTEGER)
_MAX_SAFE_INTEGER = 9007199254740991
_MAX_LENGTH = 256


def _compare_identifiers(a: str, b: str) -> int:
    a_num, b_num = a.isdigit() and a.isascii(), b.isdigit() and b.isascii()
    if a_num and b_num:
        x, y = int(a), int(b)
        return (x > y) - (x < y)
    if a_num:
        return -1
    if b_num:
        return 1
    return (a > b) - (a < b)


@total_ordering
class SemVer:
    """a SemVer 2.0.0 version, ordered by its precedence; build metadata is kept out of it"""

    __slots__ = ('major', 'minor', 'patch', 'prerelease')

    def __init__(self, major: int, minor: int, patch: int, prerelease: Tuple[str, ...] = ()):
        self.major, self.minor, self.patch, self.prerelease = major, minor, patch, tuple(prerelease)

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    @property
    def version(self) -> str:
        """major.minor.patch[-prerelease], as node-semver's `version`"""
        pre = '-' + '.'.join(self.prerelease) if self.prerelease else ''
        return f'{self.major}.{self.minor}.{self.patch}{pre}'

    @staticmethod
    def _strict(text: str) -> Optional[SemVer]:
        """node-semver's `new SemVer(text)` (not loose): a full [v]MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD], surrounding
        whitespace trimmed. None if it is not one"""
        if len(text) > _MAX_LENGTH:
            return None
        m = _FULL.fullmatch(text.strip())
        if m is None:
            return None
        parts = [int(m.group(i)) for i in (1, 2, 3)]
        if any(p > _MAX_SAFE_INTEGER for p in parts):
            return None
        pre = m.group(4)
        return SemVer(parts[0], parts[1], parts[2], tuple(pre.split('.')) if pre else ())

    @staticmethod
    def parse(text: str) -> Optional[SemVer]:
        """a version as rollout-strategies.yaml defines it: SemVer 2.0.0 with an optional leading v, where a missing
        minor or patch is 0 ("2" and "2.0" are 2.0.0). None for anything else ("1.2.3.4", "01.2.3", " 1.2.3",
        "1.2.x")"""
        m = _VERSION.fullmatch(text)
        if m is None:
            return None
        return SemVer._strict(f'{m.group(1)}.{m.group(2) or 0}.{m.group(3) or 0}{m.group(4) or ""}{m.group(5) or ""}')

    def compare(self, other: SemVer) -> int:
        for a, b in ((self.major, other.major), (self.minor, other.minor), (self.patch, other.patch)):
            if a != b:
                return 1 if a > b else -1
        # a pre-release is lower than its release
        if self.prerelease and not other.prerelease:
            return -1
        if not self.prerelease and other.prerelease:
            return 1
        for i in range(max(len(self.prerelease), len(other.prerelease))):
            if i >= len(other.prerelease):
                return 1
            if i >= len(self.prerelease):
                return -1
            c = _compare_identifiers(self.prerelease[i], other.prerelease[i])
            if c != 0:
                return c
        return 0

    def __eq__(self, other) -> bool:
        return isinstance(other, SemVer) and self.compare(other) == 0

    def __lt__(self, other: SemVer) -> bool:
        return self.compare(other) < 0

    def __hash__(self) -> int:
        return hash((self.major, self.minor, self.patch, self.prerelease))

    def __repr__(self) -> str:
        return f'SemVer({self.version!r})'


# rollout-strategies.yaml matchers.SEMANTIC_VERSION.version.grammar
_VERSION = re.compile(
    r'v?(0|[1-9]\d*)(?:\.(0|[1-9]\d*)(?:\.(0|[1-9]\d*)(-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?'
    r'(\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?)?)?', re.ASCII)

# ---- node-semver 7's regular expressions (internal/re.js), strict forms

_NUMERIC_IDENTIFIER = r'0|[1-9]\d*'
_NUMERIC_IDENTIFIER_LOOSE = r'\d+'
_NON_NUMERIC_IDENTIFIER = r'\d*[a-zA-Z-][a-zA-Z0-9-]*'
_MAIN_VERSION = rf'({_NUMERIC_IDENTIFIER})\.({_NUMERIC_IDENTIFIER})\.({_NUMERIC_IDENTIFIER})'
_MAIN_VERSION_LOOSE = rf'({_NUMERIC_IDENTIFIER_LOOSE})\.({_NUMERIC_IDENTIFIER_LOOSE})\.({_NUMERIC_IDENTIFIER_LOOSE})'
_PRERELEASE_IDENTIFIER = rf'(?:{_NON_NUMERIC_IDENTIFIER}|{_NUMERIC_IDENTIFIER})'
_PRERELEASE_IDENTIFIER_LOOSE = rf'(?:{_NON_NUMERIC_IDENTIFIER}|{_NUMERIC_IDENTIFIER_LOOSE})'
_PRERELEASE = rf'(?:-({_PRERELEASE_IDENTIFIER}(?:\.{_PRERELEASE_IDENTIFIER})*))'
_PRERELEASE_LOOSE = rf'(?:-?({_PRERELEASE_IDENTIFIER_LOOSE}(?:\.{_PRERELEASE_IDENTIFIER_LOOSE})*))'
_BUILD_IDENTIFIER = r'[a-zA-Z0-9-]+'
_BUILD = rf'(?:\+({_BUILD_IDENTIFIER}(?:\.{_BUILD_IDENTIFIER})*))'
_FULL_PLAIN = rf'v?{_MAIN_VERSION}{_PRERELEASE}?{_BUILD}?'
_LOOSE_PLAIN = rf'[v=\s]*{_MAIN_VERSION_LOOSE}{_PRERELEASE_LOOSE}?{_BUILD}?'
_GTLT = r'((?:<|>)?=?)'
_XRANGE_IDENTIFIER = rf'{_NUMERIC_IDENTIFIER}|x|X|\*'
_XRANGE_PLAIN = (rf'[v=\s]*({_XRANGE_IDENTIFIER})(?:\.({_XRANGE_IDENTIFIER})(?:\.({_XRANGE_IDENTIFIER})'
                 rf'(?:{_PRERELEASE})?{_BUILD}?)?)?')

_FULL = re.compile(_FULL_PLAIN, re.ASCII)
_BUILD_RE = re.compile(_BUILD, re.ASCII)
_XRANGE = re.compile(rf'^{_GTLT}\s*{_XRANGE_PLAIN}$', re.ASCII)
_TILDE_TRIM = re.compile(r'(\s*)(?:~>?)\s+', re.ASCII)
_TILDE = re.compile(rf'^(?:~>?){_XRANGE_PLAIN}$', re.ASCII)
_CARET_TRIM = re.compile(r'(\s*)(?:\^)\s+', re.ASCII)
_CARET = re.compile(rf'^(?:\^){_XRANGE_PLAIN}$', re.ASCII)
_COMPARATOR = re.compile(rf'^{_GTLT}\s*({_FULL_PLAIN})$|^$', re.ASCII)
_COMPARATOR_TRIM = re.compile(rf'(\s*){_GTLT}\s*({_LOOSE_PLAIN}|{_XRANGE_PLAIN})', re.ASCII)
_HYPHEN_RANGE = re.compile(rf'^\s*({_XRANGE_PLAIN})\s+-\s+({_XRANGE_PLAIN})\s*$', re.ASCII)
_STAR = re.compile(r'(<|>)?=?\s*\*', re.ASCII)
_GTE0 = re.compile(r'^\s*>=\s*0\.0\.0\s*$', re.ASCII)
_WHITESPACE = re.compile(r'\s+', re.ASCII)


class _RangeError(ValueError):
    pass


def _is_x(identifier: Optional[str]) -> bool:
    return not identifier or identifier.lower() == 'x' or identifier == '*'


def _inc(n) -> str:
    return str(int(n) + 1)


class _Comparator:
    """one comparator of a range: an operator and a version, or any version (semver None)"""

    def __init__(self, comp: str):
        m = _COMPARATOR.match(' '.join(_WHITESPACE.split(comp.strip())))
        if m is None:
            raise _RangeError(f'Invalid comparator: {comp}')
        op = m.group(1) or ''
        self.operator = '' if op == '=' else op
        text = m.group(2)
        if not text:
            self.semver: Optional[SemVer] = None
        else:
            self.semver = SemVer._strict(text)
            if self.semver is None:
                raise _RangeError(f'Invalid version: {text}')

    @property
    def value(self) -> str:
        return '' if self.semver is None else self.operator + self.semver.version

    @property
    def is_null_set(self) -> bool:
        return self.value == '<0.0.0-0'

    def test(self, version: SemVer) -> bool:
        if self.semver is None:
            return True
        c = version.compare(self.semver)
        return {'': c == 0, '>': c > 0, '>=': c >= 0, '<': c < 0, '<=': c <= 0}.get(self.operator, False)


def _sub(pattern: re.Pattern, replace, text: str, count: int = 0) -> str:
    return pattern.sub(replace, text, count=count)


def _g(m: re.Match, i: int) -> str:
    return m.group(i) or ''


def _replace_tilde(comp: str) -> str:
    def replace(m: re.Match) -> str:
        maj, mi, pat, pr = m.group(1), m.group(2), m.group(3), m.group(4)
        if _is_x(maj):
            return ''
        if _is_x(mi):
            return f'>={maj}.0.0 <{_inc(maj)}.0.0-0'
        if _is_x(pat):
            return f'>={maj}.{mi}.0 <{maj}.{_inc(mi)}.0-0'
        if pr:
            return f'>={maj}.{mi}.{pat}-{pr} <{maj}.{_inc(mi)}.0-0'
        return f'>={maj}.{mi}.{pat} <{maj}.{_inc(mi)}.0-0'
    return _sub(_TILDE, replace, comp, 1)


def _replace_caret(comp: str) -> str:
    def replace(m: re.Match) -> str:
        maj, mi, pat, pr = m.group(1), m.group(2), m.group(3), m.group(4)
        if _is_x(maj):
            return ''
        if _is_x(mi):
            return f'>={maj}.0.0 <{_inc(maj)}.0.0-0'
        if _is_x(pat):
            if maj == '0':
                return f'>={maj}.{mi}.0 <{maj}.{_inc(mi)}.0-0'
            return f'>={maj}.{mi}.0 <{_inc(maj)}.0.0-0'
        start = f'>={maj}.{mi}.{pat}-{pr}' if pr else f'>={maj}.{mi}.{pat}'
        if maj == '0':
            if mi == '0':
                return f'{start} <{maj}.{mi}.{_inc(pat)}-0'
            return f'{start} <{maj}.{_inc(mi)}.0-0'
        return f'{start} <{_inc(maj)}.0.0-0'
    return _sub(_CARET, replace, comp, 1)


def _replace_xrange(comp: str) -> str:
    def replace(m: re.Match) -> str:
        gtlt = _g(m, 1)
        maj, mi, pat = m.group(2), m.group(3), m.group(4)
        x_major = _is_x(maj)
        x_minor = x_major or _is_x(mi)
        x_patch = x_minor or _is_x(pat)
        any_x = x_patch

        if gtlt == '=' and any_x:
            gtlt = ''
        pr = ''  # includePrerelease is false

        if x_major:
            return '<0.0.0-0' if gtlt in ('>', '<') else '*'
        if gtlt and any_x:
            if x_minor:
                mi = '0'
            pat = '0'
            if gtlt == '>':
                gtlt = '>='
                if x_minor:
                    maj, mi, pat = _inc(maj), '0', '0'
                else:
                    mi, pat = _inc(mi), '0'
            elif gtlt == '<=':
                gtlt = '<'
                if x_minor:
                    maj = _inc(maj)
                else:
                    mi = _inc(mi)
            if gtlt == '<':
                pr = '-0'
            return f'{gtlt}{maj}.{mi}.{pat}{pr}'
        if x_minor:
            return f'>={maj}.0.0{pr} <{_inc(maj)}.0.0-0'
        if x_patch:
            return f'>={maj}.{mi}.0{pr} <{maj}.{_inc(mi)}.0-0'
        return m.group(0)
    return _sub(_XRANGE, replace, comp, 1)


# 1.2.3 - 2.3.4 => >=1.2.3 <=2.3.4
def _hyphen_replace(m: re.Match) -> str:
    start, f_major, f_minor, f_patch = _g(m, 1), m.group(2), m.group(3), m.group(4)
    end, t_major, t_minor, t_patch, t_pr = _g(m, 7), m.group(8), m.group(9), m.group(10), m.group(11)

    if _is_x(f_major):
        start = ''
    elif _is_x(f_minor):
        start = f'>={f_major}.0.0'
    elif _is_x(f_patch):
        start = f'>={f_major}.{f_minor}.0'
    else:
        start = f'>={start}'

    if _is_x(t_major):
        end = ''
    elif _is_x(t_minor):
        end = f'<{_inc(t_major)}.0.0-0'
    elif _is_x(t_patch):
        end = f'<{t_major}.{_inc(t_minor)}.0-0'
    elif t_pr:
        end = f'<={t_major}.{t_minor}.{t_patch}-{t_pr}'
    else:
        end = f'<={end}'
    return f'{start} {end}'.strip()


def _each_word(comp: str, f) -> str:
    return ' '.join(f(c) for c in _WHITESPACE.split(comp))


def _parse_comparator(comp: str) -> str:
    comp = _sub(_BUILD_RE, '', comp, 1)
    comp = _each_word(comp.strip(), _replace_caret)
    comp = _each_word(comp.strip(), _replace_tilde)
    comp = _each_word(comp, lambda c: _replace_xrange(c.strip()))
    return _sub(_STAR, '', comp.strip(), 1)


def _parse_range(text: str) -> List[_Comparator]:
    text = _sub(_HYPHEN_RANGE, _hyphen_replace, text, 1)
    text = _sub(_COMPARATOR_TRIM, lambda m: _g(m, 1) + _g(m, 2) + _g(m, 3), text)
    text = _sub(_TILDE_TRIM, lambda m: _g(m, 1) + '~', text)
    text = _sub(_CARET_TRIM, lambda m: _g(m, 1) + '^', text)

    comparators = ' '.join(_parse_comparator(c) for c in text.split(' '))
    by_value = {}
    for c in _WHITESPACE.split(comparators):
        comp = _Comparator(_sub(_GTE0, '', c.strip(), 1))
        if comp.is_null_set:
            return [comp]
        by_value[comp.value] = comp
    if len(by_value) > 1:
        by_value.pop('', None)
    return list(by_value.values())


class SemVerRange:
    """a node-semver 7 range (default options): comparators joined by spaces (AND) and || (OR), with hyphen ranges,
    x-ranges, tilde and caret"""

    def __init__(self, comparator_sets: List[List[_Comparator]]):
        self._set = comparator_sets

    @staticmethod
    def parse(text: str) -> Optional[SemVerRange]:
        """the range text means, or None if node-semver would reject it"""
        try:
            return SemVerRange._parse(text)
        except _RangeError:
            return None

    @staticmethod
    def _parse(text: str) -> SemVerRange:
        raw = ' '.join(_WHITESPACE.split(text.strip()))
        comparator_sets = [c for c in (_parse_range(r.strip()) for r in raw.split('||')) if c]
        if not comparator_sets:
            raise _RangeError(f'Invalid SemVer Range: {raw}')

        if len(comparator_sets) > 1:
            first = comparator_sets[0]
            comparator_sets = [c for c in comparator_sets if not c[0].is_null_set]
            if not comparator_sets:
                comparator_sets = [first]
            elif len(comparator_sets) > 1:
                for c in comparator_sets:
                    if len(c) == 1 and c[0].semver is None:
                        comparator_sets = [c]
                        break
        return SemVerRange(comparator_sets)

    def test(self, version: SemVer) -> bool:
        """whether version satisfies the range: all the comparators of any one of its sets, where a pre-release version
        must also be named, as a pre-release of the same major.minor.patch, by a comparator in that set"""
        return any(self._test_set(s, version) for s in self._set)

    @staticmethod
    def _test_set(comparators: List[_Comparator], version: SemVer) -> bool:
        if not all(c.test(version) for c in comparators):
            return False
        if not version.is_prerelease:
            return True
        for c in comparators:
            allowed = c.semver
            if allowed is not None and allowed.is_prerelease and \
                    (allowed.major, allowed.minor, allowed.patch) == (version.major, version.minor, version.patch):
                return True
        return False
