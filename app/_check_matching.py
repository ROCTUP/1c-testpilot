"""Pure, bounded assertions over *observed* UI values (no protocol or refs)."""
from collections import Counter, deque
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator


MAX_ITEMS = 10000
MAX_PAIRS = 1000000
MAX_VISITS = 10000000
NONNEGATIVE = Annotated[StrictInt, Field(ge=0)]
_CANONICAL = re.compile(r'[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z')


class TextRule(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: StrictStr
    match: Literal['exact', 'contains', 'starts_with', 'ends_with', 'wildcard', 'numeric'] = 'exact'
    case_sensitive: StrictBool = True
    normalize_spaces: StrictBool = False
    decimal_separator: Literal['auto', '.', ','] = 'auto'

    @model_validator(mode='after')
    def settings(self):
        self.text.encode('utf8')
        if self.match != 'exact' and not self.text:
            raise ValueError('Use exact with an empty expected string.')
        if self.match == 'numeric':
            if not _CANONICAL.fullmatch(self.text) or not self.case_sensitive or self.normalize_spaces:
                raise ValueError('Numeric comparison needs an ungrouped decimal (e.g. 1234.50), without text modifiers.')
        elif 'decimal_separator' in self.model_fields_set:
            raise ValueError('decimal_separator is only for numeric comparison.')
        return self


TextExpectation = StrictStr | TextRule
TextList = Annotated[list[TextExpectation], Field(max_length=MAX_ITEMS)]
ExpectedRows = Annotated[list[dict[Annotated[StrictStr, Field(min_length=1)], TextExpectation]], Field(max_length=MAX_ITEMS)]


class CountRange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    min: NONNEGATIVE | None = None
    max: NONNEGATIVE | None = None

    @model_validator(mode='after')
    def bounds(self):
        if not self.model_fields_set or any(getattr(self, k) is None for k in self.model_fields_set):
            raise ValueError('Specify min and/or max as nonnegative integers.')
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError('min must not exceed max.')
        return self


CountExpectation = NONNEGATIVE | CountRange
Mode = Literal['equals', 'contains', 'excludes']
Scope = Literal['all', 'selected', 'current']


class Limit(Exception):
    pass


class Budget:
    def __init__(self, check=None, pairs=MAX_PAIRS, visits=MAX_VISITS):
        self.pairs, self.visits, self.check = pairs, visits, check
        self.steps = 0
        self.ambiguity = None

    def use(self, n=1, *, pair=False):
        name = 'pairs' if pair else 'visits'
        left = getattr(self, name) - n
        if left < 0:
            raise Limit('The comparison work limit was reached.')
        setattr(self, name, left)
        self.steps += n
        if self.check and self.steps >= 4096:
            self.steps = 0
            self.check()


def safe_text(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode('utf8')
        return True
    except UnicodeError:
        return False


def rule(expected):
    if isinstance(expected, str):
        return expected, 'exact', True, False, 'auto'
    if isinstance(expected, TextRule):
        return expected.text, expected.match, expected.case_sensitive, expected.normalize_spaces, expected.decimal_separator
    return (expected['text'], expected.get('match', 'exact'), expected.get('case_sensitive', True),
            expected.get('normalize_spaces', False), expected.get('decimal_separator', 'auto'))


def _number(value, separator):
    # One consistent thousands separator; the two nonbreaking spaces are the
    # same grouping convention. Never coerce an identifier with leading zeroes.
    value = value.replace('\u00a0', ' ').replace('\u202f', ' ')
    other = ',' if separator == '.' else '.'
    integer = r'(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?: [0-9]{3})+|[1-9][0-9]{0,2}(?:' + re.escape(other) + r'[0-9]{3})+)'
    if not re.fullmatch(r'[+-]?' + integer + '(?:' + re.escape(separator) + r'[0-9]+)?', value):
        return None
    try:
        return Decimal(value.replace(' ', '').replace(other, '').replace(separator, '.'))
    except InvalidOperation:
        return None


def _glob(text, pattern, budget, equal=None):
    # Iterative wildcard matching, with a separately bounded retry cost. No
    # regex supplied by a caller and no exponential backtracking.
    i = j = retry = 0
    star = -1
    while i < len(text):
        budget.use()
        if j < len(pattern) and (pattern[j] == '?' or pattern[j]!='*' and
                (equal(text[i],pattern[j]) if equal else pattern[j]==text[i])):
            i += 1; j += 1
        elif j < len(pattern) and pattern[j] == '*':
            star = j; retry = i; j += 1
        elif star >= 0:
            retry += 1; i = retry; j = star + 1
        else:
            return False
    while j < len(pattern) and pattern[j] == '*':
        budget.use(); j += 1
    return j == len(pattern)


def match_name(pattern, actual, budget):
    """The existing find_objects Unicode re.IGNORECASE wildcard semantics.

    Match one code point at a time: casefold expansions would change the
    meaning of '?' and a regex of arbitrary repeated stars can backtrack.
    """
    if not safe_text(actual):
        return None
    letters={}
    def equal(value,expected):
        if expected not in letters:
            letters[expected]=re.compile(re.escape(expected),re.IGNORECASE | re.DOTALL)
        return bool(letters[expected].fullmatch(value))
    return _glob(actual,pattern,budget,equal)

def match_text(expected, actual, budget=None):
    budget = budget or Budget()
    budget.use(pair=True)
    if not safe_text(actual):
        return None
    wanted, mode, case, spaces, sep = rule(expected)
    if mode == 'numeric':
        values = {_number(actual, s) for s in (('.', ',') if sep == 'auto' else (sep,))} - {None}
        if len(values) > 1:
            budget.ambiguity=(expected,actual)
            return None
        return bool(values) and Decimal(wanted) in values
    if spaces:
        wanted = wanted.replace('\u00a0', ' ').replace('\u202f', ' ')
        actual = actual.replace('\u00a0', ' ').replace('\u202f', ' ')
    if not case:
        actual, wanted = actual.casefold(), wanted.casefold()
    if mode == 'exact':
        return actual == wanted
    if mode == 'contains':
        return wanted in actual
    if mode == 'starts_with':
        return actual.startswith(wanted)
    if mode == 'ends_with':
        return actual.endswith(wanted)
    return _glob(actual, wanted, budget)


def conjunction(values):
    unknown = False
    for value in values:
        if value is False:
            return False
        unknown |= value is None
    return None if unknown else True


def match_row(expected, actual, budget):
    return conjunction(match_text(v, actual.get(k), budget) for k, v in expected.items())


def bounds(expected):
    if type(expected) is int:
        return expected, expected
    if isinstance(expected, CountRange):
        return expected.min or 0, expected.max
    return expected.get('min', 0), expected.get('max')


@dataclass
class Outcome:
    matched: bool | None
    complete: bool = True
    details: dict = field(default_factory=dict)
    differences: list = field(default_factory=list)
    reason: str | None = None
    transient: bool = False


def count_result(expected, lower, upper, *, complete=True, details=None):
    lo, hi = bounds(expected)
    if (upper is not None and upper < lo) or (hi is not None and lower > hi):
        value = False
    elif lower >= lo and (hi is None or upper is not None and upper <= hi):
        value = True
    else:
        value = None
    actual = lower if upper == lower else None
    out = dict(details or {}, actual_count=actual)
    if actual is None:
        out.update(count_lower_bound=lower, count_upper_bound=upper)
    return Outcome(value, complete and actual is not None, out,
                   [] if value is True else [dict(reason='count_mismatch' if value is False else 'count_unverified',
                       expected=expected, actual=actual, lower_bound=lower, upper_bound=upper)],
                   None if value is not None else 'count_unverified')


def _matching(graph, nr, budget):
    """Maximum bipartite matching with iterative alternating-path search.

    Greedy seeding is only an optimization; an unsuccessful augmenting search
    from each remaining vertex proves maximal cardinality. Every edge visit
    is charged (also during augmentation), so dense graphs are bounded.
    """
    lm = [-1] * len(graph)
    rm = [-1] * nr
    for i, neighbors in enumerate(graph):
        for j in neighbors:
            budget.use()
            if rm[j] < 0:
                lm[i] = j; rm[j] = i
                break
    for start in range(len(graph)):
        if lm[start] >= 0:
            continue
        q = deque([start]); seen = {start}; prev = {}; end = -1
        while q and end < 0:
            i = q.popleft(); budget.use()
            for j in graph[i]:
                budget.use()
                if j in prev:
                    continue
                prev[j] = i
                if rm[j] < 0:
                    end = j; break
                other = rm[j]
                if other not in seen:
                    seen.add(other); q.append(other)
        while end >= 0:
            budget.use()
            i = prev[end]; old = lm[i]; lm[i] = end; rm[end] = i; end = old
    return lm


def _literal_keys(expected, actual, rows):
    if rows:
        cols = tuple(sorted(expected[0])) if expected else ()
        if (not cols or any(tuple(sorted(r)) != cols or any(not isinstance(v, str) for v in r.values()) for r in expected)
                or any(any(not safe_text(r.get(k)) for k in cols) for r in actual)):
            return None
        return [tuple(r[k] for k in cols) for r in expected], [tuple(r[k] for k in cols) for r in actual]
    if all(isinstance(x, str) for x in expected) and all(safe_text(x) for x in actual):
        return expected, actual
    return None


def _literal_match(keys):
    wanted, actual = keys
    positions = {}
    for j, key in enumerate(actual):
        positions.setdefault(key, deque()).append(j)
    return [positions[k].popleft() if positions.get(k) else -1 for k in wanted]


def _diff(expected, actual, index, j=None, *, reason):
    out = dict(index=index, reason=reason)
    if j is not None:
        out['row_number'] = j + 1
    if not isinstance(expected, dict) or 'text' in expected and 'match' in expected:
        out['expected'] = expected
        out['actual'] = actual
    elif isinstance(actual, dict):
        # Emit only the relevant properties of the first differing record.
        out['expected'] = expected
        out['actual'] = {k: actual.get(k) for k in expected}
    else:
        out['expected'] = expected
    return out


def set_result(expected, actual, *, mode='equals', ordered=False, rows=False,
               lower=None, upper=None, complete=True, budget=None):
    """Multiplicity and possible matches, including finite unread capacity."""
    budget = budget or Budget()
    n, m = len(expected), len(actual)
    lower = m if lower is None else lower
    upper = m if complete and upper is None else upper
    complete = bool(complete and upper == m)
    k = None if upper is None else max(0, upper - m)
    compare = match_row if rows else match_text
    details = dict(actual_count=lower if lower == upper else None)
    if details['actual_count'] is None:
        details.update(count_lower_bound=lower, count_upper_bound=upper)
    if mode == 'equals' and (lower > n or upper is not None and upper < n):
        return Outcome(False, complete, details, [dict(reason='count_mismatch', expected=n, actual=details['actual_count'],
                                                      lower_bound=lower, upper_bound=upper)])
    if not n:  # Only equals permits empty expectations.
        return count_result(0, lower, upper, complete=complete, details=details)
    if mode == 'excludes':
        keys = _literal_keys(expected, actual, rows)
        unknown = False
        if keys is not None:
            seen = set(keys[0])
            for i, v in enumerate(keys[1]):
                if v in seen:
                    return Outcome(False, complete, details, [dict(reason='forbidden_match', index=keys[0].index(v), actual=actual[i])])
        else:
            for j, value in enumerate(actual):
                for i, want in enumerate(expected):
                    r = compare(want, value, budget)
                    if r is True:
                        return Outcome(False, complete, details, [dict(reason='forbidden_match', index=i, actual=value)])
                    unknown |= r is None
        return Outcome(True if complete and not unknown else None, complete and not unknown, details,
                       reason=None if complete and not unknown else 'coverage_unavailable')
    if ordered and mode == 'equals':
        differences = []
        unknown = False
        for i, (want, value) in enumerate(zip(expected, actual)):
            r = compare(want, value, budget)
            if r is not True:
                unknown |= r is None
                differences.append(_diff(want, value, i, i, reason='unavailable' if r is None else 'value_mismatch'))
        if any(d['reason'] == 'value_mismatch' for d in differences):
            return Outcome(False, complete and not unknown, details, differences)
        value = True if complete and n == m and not unknown else None
        return Outcome(value, complete and not unknown, details, differences, None if value else 'coverage_unavailable')
    if ordered:
        certain = possible = 0
        for value in actual:
            if certain < n and compare(expected[certain], value, budget) is True:
                certain += 1
            if possible < n and compare(expected[possible], value, budget) is not False:
                possible += 1
            if certain == n:
                return Outcome(True, complete, details)
        value = False if k is not None and possible + k < n else None
        return Outcome(value, complete and certain == possible, details,
                       [dict(index=certain, reason='missing_item' if value is False else 'coverage_unavailable')],
                       None if value is False else 'coverage_unavailable')
    keys = _literal_keys(expected, actual, rows)
    if keys is not None:
        definite = possible = _literal_match(keys)
    else:
        definite_edges, possible_edges = [], []
        for want in expected:
            sure, maybe = [], []
            for j, value in enumerate(actual):
                budget.use(pair=True)
                r = compare(want, value, budget)
                if r is not False:
                    budget.use(); maybe.append(j)
                    if r is True:
                        budget.use(); sure.append(j)
            definite_edges.append(sure); possible_edges.append(maybe)
        definite = _matching(definite_edges, m, budget)
        if all(j >= 0 for j in definite) and (mode == 'contains' or complete and n == m):
            return Outcome(True, complete, details)
        possible = _matching(possible_edges, m, budget)
    d, p = sum(j >= 0 for j in definite), sum(j >= 0 for j in possible)
    if d == n and (mode == 'contains' or complete and n == m):
        return Outcome(True, complete, details)
    false = (k is not None and p + k < n) or (mode == 'equals' and p < m)
    value = False if false else None
    differences = [dict(index=i, reason='missing_row' if rows and false else 'missing_item' if false else 'unverified_match',
                        expected=expected[i]) for i, j in enumerate(definite) if j < 0]
    if mode == 'equals' and p < m:
        used = set(possible) - {-1}
        differences.extend(dict(reason='unexpected_row' if rows else 'unexpected_item', actual=v)
                           for j, v in enumerate(actual) if j not in used)
    return Outcome(value, complete and d == p, details, differences, None if false else 'coverage_unavailable')
