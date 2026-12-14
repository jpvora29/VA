"""Names from different levels of one hierarchy: "Property and D&O".

Property is a product line and D&O a business line, so they become filters on two
columns. Applied together they ask for rows that are BOTH, which do not exist, and the
answer was a confident "$0". When the question lists them side by side, or no row is
both, each name is answered on its own. "D&O in Financial Lines" really is one inside
the other, so those filters stay together.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from itertools import combinations
from typing import Any

from core.analytics.sql import flow_spec, resolve_engine, run_rows, where_clause
from core.chat_mode.contracts import ResolvedScope, ScopeFilter
from core.chat_mode.query_filters import query_filters
from core.chat_mode.vocabulary import kind_label

_LISTED = r"[\s\"']*(?:,|&|\band\b|\bor\b|\bvs\.?|\bversus\b|\bcompared (?:with|to)\b)[\s\"',]*(?:and\b\s*)?"


@dataclass(frozen=True)
class ScopePart:
    """One run of the plan: the scope it runs under and the label its figures carry."""

    scope: ResolvedScope
    label: Mapping[str, str] = field(default_factory=dict)
    #: Columns the label already pins, so the plan must not also cut by them.
    columns: frozenset[str] = frozenset()


def split_levels(
    scope: ResolvedScope, question: str, engine: Any = None
) -> tuple[ScopePart, ...]:
    """The scope as one part, or one part per name when its names sit at mixed levels."""
    mixed = mixed_level_filters(scope)
    if not mixed or (
        not listed_together(question, mixed) and levels_meet(scope.flow, mixed, engine)
    ):
        return (ScopePart(scope),)
    others = tuple(f for f in scope.filters if f not in mixed)
    columns = frozenset(f.column for f in mixed)
    return tuple(
        ScopePart(
            scope=replace(scope, filters=(*others, replace(f, values=(value,)))),
            label={kind_label(f.kind): value},
            columns=columns,
        )
        for f in mixed
        for value in f.values
    )


def mixed_level_filters(scope: ResolvedScope) -> tuple[ScopeFilter, ...]:
    """The filters of the first kind that landed in more than one column."""
    for kind in dict.fromkeys(f.kind for f in scope.filters):
        same_kind = tuple(f for f in scope.filters if f.kind == kind)
        if len({f.column for f in same_kind}) > 1:
            return same_kind
    return ()


def listed_together(question: str, filters: tuple[ScopeFilter, ...]) -> bool:
    """True when two of the names are joined as a list: "Property and D&O"."""
    names = [spellings(f) for f in filters]
    for one, other in combinations(names, 2):
        a, b = (f"(?:{'|'.join(map(re.escape, words))})" for words in (one, other))
        if re.search(rf"{a}{_LISTED}{b}|{b}{_LISTED}{a}", question, re.IGNORECASE):
            return True
    return False


def spellings(f: ScopeFilter) -> list[str]:
    typed = [part.strip() for part in f.asked_as.split(",") if part.strip()]
    return [*f.values, *typed]


def levels_meet(
    flow: str, filters: tuple[ScopeFilter, ...], engine: Any = None
) -> bool:
    """True when every pair of names shares at least one row of the data."""
    return all(
        rows_exist(flow, {one.column: a, other.column: b}, engine)
        for one, other in combinations(filters, 2)
        for a in one.values
        for b in other.values
    )


def rows_exist(flow: str, filters: dict[str, Any], engine: Any = None) -> bool:
    spec = flow_spec(flow)
    params: dict[str, Any] = {}
    where = where_clause(spec, filters, params)
    sql = f'SELECT 1 AS hit FROM "{spec.primary_table}"{_spaced(where)} LIMIT 1'
    return bool(run_rows(resolve_engine(engine), sql, params))


def scope_has_data(scope: ResolvedScope, question: str, engine: Any = None) -> bool:
    """True when the filters and timeframe, taken together, match at least one row."""
    return any(
        rows_exist(
            part.scope.flow, query_filters(part.scope, "compute_breakdown"), engine
        )
        for part in split_levels(scope, question, engine)
    )


def level_note(parts: tuple[ScopePart, ...]) -> str:
    """Why the answer shows separate figures, for the strip under it."""
    if len(parts) < 2:
        return ""
    names = [value for part in parts for value in part.label.values()]
    listed = f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{listed} sit at different levels of the data, so each is shown on its own."


def _spaced(where: str) -> str:
    return f" {where.strip()}" if where.strip() else ""
