"""Layer 5: run each planned tool call, in plan order.

Each step goes through grounding (the shared matcher turns any filter value into a
stored value), then through the analytics library under the resolved scope, then
through peer redaction. A step that cannot run is kept with its reason, so the
answer can say what it could not do. A step never fails the turn.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from core.agents.common.peer_privacy import PeerRedactor
from core.analytics.orchestrator import AnalyticsOrchestrator
from core.analytics.tools.grounding import ground_calls
from core.analytics.tools.rows import facts_to_rows, public_facts_digest
from core.chat_mode.contracts import (
    ChatPlan,
    PlanStep,
    ResolvedScope,
    StepResult,
    ValueMatcher,
)
from core.chat_mode.levels import ScopePart
from core.chat_mode.planner_filters import as_values, real_column
from core.chat_mode.query_filters import (
    MARKET_TOOLS,
    names_ranked_entity,
    query_filters,
    ranked_column,
)


def execute_plan(
    plan: ChatPlan,
    parts: Sequence[ScopePart],
    *,
    engine: Any,
    matcher: ValueMatcher,
    redactor: PeerRedactor,
) -> tuple[StepResult, ...]:
    return tuple(
        run_step(step, part, engine=engine, matcher=matcher, redactor=redactor)
        for step in plan.steps
        for part in parts
    )


def run_step(
    step: PlanStep,
    part: ScopePart,
    *,
    engine: Any,
    matcher: ValueMatcher,
    redactor: PeerRedactor,
) -> StepResult:
    scope = part.scope
    cuts = tuple(c for c in step.group_by if c not in part.columns)
    step = replace(step, group_by=cuts)
    grounding = ground_calls(
        scope.flow, [as_call(step)], matcher=matcher, engine=engine
    )
    if not grounding.calls:
        reason = grounding.rejected[0].reason if grounding.rejected else "could not run"
        return StepResult(step=step, rejected=reason)
    rank_by = str(step.options.get("rank_by") or "")
    evidence = AnalyticsOrchestrator().run(
        grounding.calls,
        flow=scope.flow,
        shared_filters=query_filters(scope, step.name, rank_by),
        engine=engine,
        subject=scope.subject(),
    )
    facts = keep_named_entities(step, tuple(evidence.facts), scope)
    facts = label_ranked_column(step, facts, scope)
    facts = label_facts(facts, {**step_filter_labels(step, scope.flow), **part.label})
    return step_result(
        step,
        facts,
        redactor,
        rejected="could not run" if evidence.skipped and not facts else "",
    )


def label_facts(facts: tuple[Any, ...], labels: Mapping[str, str]) -> tuple[Any, ...]:
    """Each fact says which slice it is for, so it can never read as the whole scope."""
    if not labels:
        return facts
    return tuple(replace(f, dims={**labels, **dict(f.dims)}) for f in facts)


def step_filter_labels(step: PlanStep, flow: str) -> dict[str, str]:
    """A filter only this step applies ("the top carrier's growth"), as a label."""
    return {
        real_column(flow, key): ", ".join(str(v) for v in as_values(value))
        for key, value in step.filters.items()
    }


def keep_named_entities(
    step: PlanStep, facts: tuple[Any, ...], scope: ResolvedScope
) -> tuple[Any, ...]:
    """A market-wide rank, cut back to the carriers (or products...) the question named."""
    if step.name not in MARKET_TOOLS:
        return facts
    named = named_ranked_values(step, scope)
    if not named:
        return facts
    return tuple(f for f in facts if str(f.dims.get("entity", "")).lower() in named)


def named_ranked_values(step: PlanStep, scope: ResolvedScope) -> set[str]:
    rank_by = str(step.options.get("rank_by") or "")
    return {
        str(value).lower()
        for f in scope.filters
        if names_ranked_entity(f, rank_by)
        for value in f.values
    }


def label_ranked_column(
    step: PlanStep, facts: tuple[Any, ...], scope: ResolvedScope
) -> tuple[Any, ...]:
    """A ranked LIST names its rows by the ranked column, not a generic 'entity'.

    "Rank the products" then reads Product | Rank and lines up row for row with
    the premium beside it. A rank for one named carrier keeps 'entity': it is the
    scope's subject, not a cut, so it can still sit in a KPI.
    """
    if step.name not in MARKET_TOOLS or named_ranked_values(step, scope):
        return facts
    column = ranked_column(scope.flow, str(step.options.get("rank_by") or ""))
    if not column:
        return facts
    return tuple(replace(f, dims=rename_key(f.dims, "entity", column)) for f in facts)


def rename_key(dims: Any, old: str, new: str) -> dict[str, Any]:
    return {(new if key == old else key): value for key, value in dict(dims).items()}


def step_result(
    step: PlanStep, facts: tuple[Any, ...], redactor: PeerRedactor, rejected: str = ""
) -> StepResult:
    return StepResult(
        step=step,
        facts=facts,
        rows=tuple(redactor.rows(facts_to_rows(facts))),
        digest=tuple(public_facts_digest(facts, redactor)),
        rejected=rejected,
    )


def focus_on_ranked(
    results: tuple[StepResult, ...], redactor: PeerRedactor
) -> tuple[StepResult, ...]:
    """Keep a top-N list's companions to the same N names.

    "The top 5 carriers and their growth" runs growth for every carrier; the table
    should still list the five. Each step cut the same way as a top-N step keeps
    only the facts for the names that list returned.
    """
    ranked = next((r for r in results if r.step.options.get("top_n") and r.facts), None)
    if ranked is None or not ranked.step.group_by:
        return results
    cut = ranked.step.group_by
    names = {cut_key(fact, cut) for fact in ranked.facts}
    return tuple(
        result
        if result is ranked or result.step.group_by != cut
        else step_result(
            result.step,
            tuple(f for f in result.facts if cut_key(f, cut) in names),
            redactor,
            result.rejected,
        )
        for result in results
    )


def cut_key(fact: Any, cut: tuple[str, ...]) -> tuple[str, ...]:
    dims = getattr(fact, "dims", None) or {}
    return tuple(str(dims.get(column)) for column in cut)


def as_call(step: PlanStep) -> dict[str, Any]:
    return {
        "name": step.name,
        "metric": step.metric,
        "group_by": list(step.group_by),
        "filters": dict(step.filters),
        **dict(step.options),
    }
