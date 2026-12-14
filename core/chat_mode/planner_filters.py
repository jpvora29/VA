"""What happens to a filter the planner adds that the scope did not resolve.

The strip under an answer promises to state every filter, and it is built from the
scope. A filter that lived only on a plan step narrowed the figure without appearing
there ("Zurich's premium" was really Zurich's Cyber premium). So a planner filter either
joins the scope, when the question names it, or is dropped.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from core.analytics.sql import flow_spec
from core.chat_mode.contracts import (
    ChatPlan,
    PlanStep,
    ResolvedScope,
    ScopeFilter,
    StepResult,
    ValueMatcher,
)
from core.chat_mode.mapping import normalise
from core.chat_mode.vocabulary import kind_of_column
from logger import get_logger

logger = get_logger(__name__)


def adopt_named_filters(
    plan: ChatPlan, scope: ResolvedScope, question: str, matcher: ValueMatcher
) -> tuple[ChatPlan, ResolvedScope]:
    """Round one: a filter the question names joins the scope; any other is dropped."""
    adopted: dict[str, ScopeFilter] = {}
    owned = {f.column.lower() for f in scope.filters}
    for column, values in _step_filters(plan, scope.flow):
        if column.lower() in owned:
            continue
        named = tuple(v for v in values if is_named(v, question))
        found = tuple(
            dict.fromkeys(m for v in named for m in matcher(scope.flow, column, v)[:1])
        )
        if found and kind_of_column(scope.flow, column):
            adopted[column] = ScopeFilter(
                kind=kind_of_column(scope.flow, column),
                column=column,
                values=found,
                asked_as=", ".join(named),
            )
        elif not named:
            logger.info(
                "Chat planner filter on %s dropped: not in the question", column
            )
    steps = tuple(
        keep_filters(step, lambda v: is_named(v, question), scope.flow, set(adopted))
        for step in plan.steps
    )
    scope = replace(scope, filters=(*scope.filters, *adopted.values()))
    return replace(plan, steps=steps), scope


def keep_found_filters(
    plan: ChatPlan, scope: ResolvedScope, question: str, earlier: tuple[StepResult, ...]
) -> ChatPlan:
    """Round two: a filter must come from round one's rows or the question."""
    found = {normalise(str(v)) for r in earlier for row in r.rows for v in row.values()}
    steps = tuple(
        keep_filters(
            step,
            lambda v: normalise(str(v)) in found or is_named(v, question),
            scope.flow,
        )
        for step in plan.steps
    )
    return replace(plan, steps=steps)


def keep_filters(
    step: PlanStep, allowed: Any, flow: str, adopted: Iterable[str] = ()
) -> PlanStep:
    gone = set(adopted)
    kept: dict[str, Any] = {}
    for key, value in step.filters.items():
        values = [v for v in as_values(value) if allowed(v)]
        if values and real_column(flow, key) not in gone:
            kept[key] = values[0] if len(values) == 1 else values
    return replace(step, filters=kept) if kept != dict(step.filters) else step


def is_named(value: Any, question: str) -> bool:
    """True when the question contains this value, give or take "group" or "ltd"."""
    words = f" {_words(question)} "
    return any(f" {form} " in words for form in {_words(value), normalise(str(value))})


def real_column(flow: str, key: str) -> str:
    """The stored column for a filter key, whatever its case."""
    columns = {name.lower(): name for name in flow_spec(flow).columns}
    return columns.get(str(key).lower(), str(key))


def as_values(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple | set) else [value]


def _step_filters(plan: ChatPlan, flow: str) -> list[tuple[str, list[Any]]]:
    merged: dict[str, list[Any]] = {}
    for step in plan.steps:
        for key, value in step.filters.items():
            values = merged.setdefault(real_column(flow, key), [])
            values += [v for v in as_values(value) if v not in values]
    return list(merged.items())


def _words(value: Any) -> str:
    return " ".join(
        "".join(c if c.isalnum() else " " for c in str(value).lower()).split()
    )
