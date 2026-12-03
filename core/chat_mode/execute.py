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
from core.chat_mode.query_filters import query_filters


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
    facts = tuple(evidence.facts)
    return StepResult(
        step=step,
        facts=facts,
        rows=tuple(redactor.rows(facts_to_rows(facts))),
        digest=tuple(public_facts_digest(facts, redactor)),
        rejected="could not run" if evidence.skipped and not facts else "",
    )


def as_call(step: PlanStep) -> dict[str, Any]:
    return {
        "name": step.name,
        "metric": step.metric,
        "group_by": list(step.group_by),
        "filters": dict(step.filters),
        **dict(step.options),
    }
