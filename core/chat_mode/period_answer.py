"""Answers "QoQ / MoM / TTM / YTD over the past N years" with one table per view.

One monthly query per name, then arithmetic (``period_table``). Neither the planner nor
the writer model is asked, so the figures and the periods cannot drift.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from core.agents.common.peer_privacy import redactor_for
from core.chat_mode.contracts import (
    AnswerBody,
    ChatDeps,
    ChatPlan,
    DirectAnswer,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    StepResult,
)
from core.chat_mode.execute import execute_plan
from core.chat_mode.levels import ScopePart, split_levels
from core.chat_mode.period_table import (
    MonthlySeries,
    month_name,
    period_table,
    view_sentence,
)
from core.chat_mode.period_views import latest_month, period_span
from core.chat_mode.query_filters import year_column
from core.chat_mode.vocabulary import columns_for, kind_label

#: Two more years than shown: the year before each trailing year.
_YEARS_BEFORE = 2
_MAX_NAMES = 6
_CUT_WORDS: tuple[tuple[str, str], ...] = (
    ("product", r"products?|product lines?|lines? of business|lobs?"),
    ("country", r"country|countries|markets?"),
    ("region", r"regions?"),
    ("segment", r"segments?|client segments?"),
    ("industry", r"industry|industries|sectors?"),
)


@dataclass(frozen=True)
class NamedScope:
    name: str
    part: ScopePart


@dataclass(frozen=True)
class Names:
    """The names the table has a set of rows for, and what their column is called."""

    heading: str = ""
    scopes: tuple[NamedScope, ...] = ()
    note: str = ""


def answer_by_period(
    question: str,
    views: tuple[str, ...],
    scope: ResolvedScope,
    deps: ChatDeps,
    mentions_peers: bool = False,
) -> DirectAnswer | None:
    """The tables, or None when nothing matched (the normal no-data reply follows)."""
    coverage = deps.coverage(scope.flow)
    if coverage is None or scope.period is None or not scope.period.years:
        return None
    wide = with_years_before(scope)
    names = names_to_show(question, wide, deps)
    start, end = first_month(wide, deps), latest_month(coverage)
    found = [monthly_series(named, start, end, deps) for named in names.scopes]
    series = [s for s in found if s is not None]
    if not series:
        return None
    span = period_span(scope.period, coverage)
    tables = [period_table(view, series, span, names.heading) for view in views]
    notes = [names.note] if names.note else []
    if start > span.first:
        notes.append(
            f"The data starts in {month_name(start)}, so a period it does not fully "
            "cover is left out."
        )
    if mentions_peers:
        notes.append("Peers are not part of this table; it shows the names above only.")
    return DirectAnswer(
        text="\n\n".join(view_sentence(view, series, span) for view in views),
        body=AnswerBody(shape="table", tables=tuple(t for t in tables if t.rows)),
        notes=tuple(notes),
    )


def with_years_before(scope: ResolvedScope) -> ResolvedScope:
    first, last = min(scope.period.years), max(scope.period.years)
    years = tuple(range(first - _YEARS_BEFORE, last + 1))
    return replace(scope, period=ResolvedPeriod(years=years, label=""))


# ── Which names get their own rows ──────────────────────────────────────────


def names_to_show(question: str, scope: ResolvedScope, deps: ChatDeps) -> Names:
    """Several names asked for, or "by product", get rows each; else one total."""
    parts = split_levels(scope, question, deps.engine)
    if len(parts) > 1:
        named = tuple(NamedScope(" ".join(p.label.values()), p) for p in parts)
        return Names(kind_label("product"), named)
    several = next((f for f in scope.filters if len(f.values) > 1), None)
    if several is not None:
        named = tuple(_narrowed(scope, several, value) for value in several.values)
        return Names(kind_label(several.kind), named)
    kind = cut_asked(question)
    if kind and columns_for(scope.flow, kind):
        return largest_names(kind, scope, deps)
    return Names(scopes=(NamedScope("", ScopePart(scope)),))


def cut_asked(question: str) -> str:
    for kind, words in _CUT_WORDS:
        if re.search(rf"\b(?:by|per|across|each|every) (?:{words})\b", question, re.I):
            return kind
    return ""


def largest_names(kind: str, scope: ResolvedScope, deps: ChatDeps) -> Names:
    column = columns_for(scope.flow, kind)[0]
    latest = replace(
        scope, period=ResolvedPeriod(years=scope.period.years[-1:], label="")
    )
    result = run_step(
        ScopePart(latest), PlanStep("compute_breakdown", "premium", (column,)), deps
    )
    ranked = sorted(result.facts, key=lambda fact: -(fact.value or 0))
    values = [str(f.dims[column]) for f in ranked if f.dims.get(column)]
    asked = ScopeFilter(kind=kind, column=column, values=tuple(values))
    kept = tuple(_narrowed(scope, asked, value) for value in values[:_MAX_NAMES])
    note = ""
    if len(values) > _MAX_NAMES:
        note = f"Shows the {_MAX_NAMES} largest of {len(values)} by latest premium."
    return Names(kind_label(kind), kept, note)


def _narrowed(scope: ResolvedScope, f: ScopeFilter, value: str) -> NamedScope:
    others = tuple(other for other in scope.filters if other.column != f.column)
    one = replace(f, values=(value,))
    return NamedScope(value, ScopePart(replace(scope, filters=(*others, one))))


# ── The figures ─────────────────────────────────────────────────────────────


def monthly_series(
    named: NamedScope, start: int, end: int, deps: ChatDeps
) -> MonthlySeries | None:
    values = premium_by_month(named.part, deps)
    return MonthlySeries(values, start, end, named.name) if values else None


def premium_by_month(part: ScopePart, deps: ChatDeps) -> dict[int, float]:
    step = PlanStep("compute_period_series", "premium", options={"grain": "month"})
    return {
        month_index(str(f.dims["period"])): float(f.value)
        for f in run_step(part, step, deps).facts
    }


def first_month(scope: ResolvedScope, deps: ChatDeps) -> int:
    """Where the whole data starts. Only its first year is read, and only if needed."""
    stored = deps.values(scope.flow, year_column(scope.flow))
    first_year = min((int(float(y)) for y in stored), default=0)
    asked = min(scope.period.years)
    if first_year < asked:
        return asked * 12
    period = ResolvedPeriod(years=(first_year,), label="")
    everyone = ResolvedScope(flow=scope.flow, period=period)
    return min(premium_by_month(ScopePart(everyone), deps), default=first_year * 12)


def month_index(period: str) -> int:
    year, month = period.split("-")[:2]
    return int(year) * 12 + int(month) - 1


def run_step(part: ScopePart, step: PlanStep, deps: ChatDeps) -> StepResult:
    return execute_plan(
        ChatPlan(steps=(step,)),
        (part,),
        engine=deps.engine,
        matcher=deps.matcher,
        redactor=redactor_for(part.scope.flow, part.scope.values_by_column()),
    )[0]
