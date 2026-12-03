"""Layer 5: run each planned tool call, in plan order.

Each step goes through grounding (the shared matcher turns any filter value into a
stored value), then through the analytics library under the resolved scope, then
through peer redaction. A step that cannot run is kept with its reason, so the
answer can say what it could not do. A step never fails the turn.
"""

from __future__ import annotations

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
from core.chat_mode.query_filters import MARKET_TOOLS, query_filters


def execute_plan(
    plan: ChatPlan,
    scope: ResolvedScope,
    *,
    engine: Any,
    matcher: ValueMatcher,
    redactor: PeerRedactor,
) -> tuple[StepResult, ...]:
    return tuple(
        run_step(step, scope, engine=engine, matcher=matcher, redactor=redactor)
        for step in plan.steps
    )


def run_step(
    step: PlanStep,
    scope: ResolvedScope,
    *,
    engine: Any,
    matcher: ValueMatcher,
    redactor: PeerRedactor,
) -> StepResult:
    grounding = ground_calls(
        scope.flow, [as_call(step)], matcher=matcher, engine=engine
    )
    if not grounding.calls:
        reason = grounding.rejected[0].reason if grounding.rejected else "could not run"
        return StepResult(step=step, rejected=reason)
    evidence = AnalyticsOrchestrator().run(
        grounding.calls,
        flow=scope.flow,
        shared_filters=query_filters(scope, step.name),
        engine=engine,
        subject=scope.subject(),
    )
    facts = keep_named_carriers(step, tuple(evidence.facts), scope)
    return step_result(
        step,
        facts,
        redactor,
        rejected="could not run" if evidence.skipped and not facts else "",
    )


def keep_named_carriers(
    step: PlanStep, facts: tuple[Any, ...], scope: ResolvedScope
) -> tuple[Any, ...]:
    """A market-wide rank, cut back to the carriers the question named."""
    if step.name not in MARKET_TOOLS:
        return facts
    named = {
        str(value).lower()
        for f in scope.filters
        if f.kind == "carrier"
        for value in f.values
    }
    if not named:
        return facts
    return tuple(f for f in facts if str(f.dims.get("entity", "")).lower() in named)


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
