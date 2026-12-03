"""The rules a plan must obey, applied after the model plans and before anything runs.

All deterministic. The model suggests and these rules decide:
- only tools that belong to the question's dataset;
- the resolved scope owns carrier, market and period, so a step cannot override them;
- a carrier compared with peers always gets the peer AVERAGE, never named peers;
- at most ``MAX_STEPS`` tool calls a turn.
"""

from __future__ import annotations

from dataclasses import replace

from core.analytics.tools.catalog import tool_names
from core.chat_mode.contracts import ChatPlan, PlanStep, ResolvedScope, Understanding
from core.chat_mode.query_filters import year_column

MAX_STEPS = 6

#: The peer benchmark per dataset: premium sums per peer then averages; survey averages.
PEER_AVERAGE_TOOLS: dict[str, str] = {
    "gpr": "compute_peer_average_total",
    "survey": "compute_peer_average",
}


def apply_policies(
    plan: ChatPlan, understanding: Understanding, scope: ResolvedScope
) -> ChatPlan:
    allowed = tool_names(scope.flow)
    kept = tuple(s for s in plan.steps if s.name in allowed)
    dropped = tuple(s.name for s in plan.steps if s.name not in allowed)
    kept = tuple(strip_scoped_filters(s, scope) for s in kept)
    kept = ensure_peer_average(kept, understanding, scope)
    kept = without_duplicates(kept)
    return ChatPlan(
        steps=kept[:MAX_STEPS],
        needs_second_round=plan.needs_second_round,
        dropped=(*plan.dropped, *dropped, *(s.name for s in kept[MAX_STEPS:])),
    )


def strip_scoped_filters(step: PlanStep, scope: ResolvedScope) -> PlanStep:
    """Drop step filters the scope already decides (its columns, and the year)."""
    owned = {f.column.lower() for f in scope.filters} | {
        year_column(scope.flow).lower()
    }
    filters = {k: v for k, v in step.filters.items() if str(k).lower() not in owned}
    return replace(step, filters=filters) if filters != dict(step.filters) else step


def ensure_peer_average(
    steps: tuple[PlanStep, ...], understanding: Understanding, scope: ResolvedScope
) -> tuple[PlanStep, ...]:
    peer_tool = PEER_AVERAGE_TOOLS.get(scope.flow)
    if not (understanding.mentions_peers and scope.subject() and peer_tool):
        return steps
    if any(s.name == peer_tool for s in steps):
        return steps
    metric = steps[0].metric if steps else ""
    return (*steps, PlanStep(name=peer_tool, metric=metric))


def without_duplicates(steps: tuple[PlanStep, ...]) -> tuple[PlanStep, ...]:
    seen: set[str] = set()
    unique: list[PlanStep] = []
    for step in steps:
        key = repr(
            (
                step.name,
                step.metric,
                step.group_by,
                sorted(step.filters.items()),
                sorted(step.options.items()),
            )
        )
        if key not in seen:
            seen.add(key)
            unique.append(step)
    return tuple(unique)
