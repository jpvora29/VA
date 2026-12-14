"""The rules a plan must obey, applied after the model plans and before anything runs.

All deterministic. The model suggests and these rules decide:
- only tools that belong to the question's dataset;
- the resolved scope owns carrier, market and period, so a step cannot override them;
- a carrier compared with peers always gets the peer AVERAGE, never named peers;
- growth is always ``compute_yoy``: the scope already makes it like-for-like;
- a question about a rank, a share, NPS, whitespace or service gaps gets that measure,
  never only a different one;
- a growth question gets a growth figure, and a performance question gets the
  whole picture (premium, growth and, for a carrier, its rank);
- at most ``MAX_STEPS`` tool calls a turn.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from core.analytics.tools.catalog import tool_names
from core.chat_mode.contracts import ChatPlan, PlanStep, ResolvedScope, Understanding
from core.chat_mode.query_filters import (
    COMPARISON_TOOLS,
    MARKET_TOOLS,
    names_ranked_entity,
    ranked_column,
    year_column,
)
from core.chat_mode.vocabulary import columns_for

MAX_STEPS = 6

#: Growth in Chat mode. The scope hands a YoY call the prior year and a "through"
#: cut, so ``compute_yoy`` is already like-for-like; the to-date variant drops the
#: scope's years and answers for every year in the data, so it is swapped out.
GROWTH_TOOL = "compute_yoy"
SCOPED_SWAPS: dict[str, str] = {"compute_yoy_to_date": GROWTH_TOOL}

_GROWTH_WORDS = (
    "growth",
    "grow",
    "yoy",
    "year on year",
    "year over year",
    "change",
    "increase",
    "decrease",
    "decline",
    "trend",
)
_PERFORMANCE_WORDS = (
    "perform",
    "how is",
    "how are",
    "how did",
    "how has",
    "doing",
    "overview",
    "snapshot",
    "summary",
)

#: The peer benchmark per dataset: premium sums per peer then averages; survey averages.
PEER_AVERAGE_TOOLS: dict[str, str] = {
    "gpr": "compute_peer_average_total",
    "survey": "compute_peer_average",
}


@dataclass(frozen=True)
class AskedMeasure:
    """A measure the question can name, and the calculation that answers it."""

    words: tuple[str, ...]
    tool: str
    needs_carrier: bool = False
    #: "Rank Zurich's products" is answered by the list itself.
    list_answers: bool = False
    #: A share of the whole book is always 100%, so it is cut by product.
    by_product: bool = False


ASKED_MEASURES: tuple[AskedMeasure, ...] = (
    AskedMeasure(("rank",), "compute_rank", needs_carrier=True, list_answers=True),
    AskedMeasure(
        ("share of wallet", "wallet share", "market share"),
        "compute_share_of_wallet",
        needs_carrier=True,
    ),
    AskedMeasure(
        ("share of portfolio", "portfolio share", "appetite"),
        "compute_share_of_portfolio",
        needs_carrier=True,
        by_product=True,
    ),
    AskedMeasure(("whitespace", "white space"), "find_whitespace"),
    AskedMeasure(("nps", "net promoter"), "compute_nps"),
    AskedMeasure(("service gap",), "find_service_gaps"),
)


def apply_policies(
    plan: ChatPlan,
    understanding: Understanding,
    scope: ResolvedScope,
    earlier: tuple[PlanStep, ...] = (),
) -> ChatPlan:
    """The plan as it will run. ``earlier`` is round one's steps, during round two."""
    allowed = tool_names(scope.flow)
    kept = tuple(s for s in plan.steps if s.name in allowed)
    dropped = tuple(s.name for s in plan.steps if s.name not in allowed)
    kept = tuple(use_scoped_growth(s) for s in kept)
    kept = tuple(strip_scoped_filters(s, scope) for s in kept)
    if not earlier:
        kept = ensure_performance_set(kept, understanding, scope)
    kept = ensure_asked_measure(kept, understanding, scope, plan, earlier)
    kept = ensure_growth(kept, understanding, plan.needs_second_round, earlier)
    kept = ensure_value_beside_growth(kept, scope, earlier)
    kept = ensure_value_beside_rank(kept, scope, earlier)
    kept = ensure_peer_average(kept, understanding, scope)
    kept = without_duplicates(tuple(s for s in kept if s.name in allowed))
    return ChatPlan(
        steps=kept[:MAX_STEPS],
        needs_second_round=plan.needs_second_round,
        dropped=(*plan.dropped, *dropped, *(s.name for s in kept[MAX_STEPS:])),
        unanswered=plan.unanswered,
    )


def ensure_asked_measure(
    steps: tuple[PlanStep, ...],
    understanding: Understanding,
    scope: ResolvedScope,
    plan: ChatPlan,
    earlier: tuple[PlanStep, ...] = (),
) -> tuple[PlanStep, ...]:
    """The measure the question names is always computed, whatever else was planned.

    "What rank is Zurich?" planned as a premium total was answered with the premium.
    Left to round two when the planner asked for one, like growth. An empty plan stays
    empty: the planner found nothing to compute, and saying so is the honest answer.
    """
    if plan.needs_second_round or not steps:
        return steps
    have = {s.name for s in (*earlier, *steps)}
    available = tool_names(scope.flow)
    base = steps[0]
    added = []
    for asked in ASKED_MEASURES:
        if asked.tool in have or asked.tool not in available:
            continue
        if not _mentions(understanding, asked.words):
            continue
        if asked.needs_carrier and not scope.subject():
            continue
        if asked.list_answers and any(s.group_by for s in steps):
            continue
        group_by = base.group_by
        if asked.by_product and not group_by:
            group_by = columns_for(scope.flow, "product")[:1]
        added.append(PlanStep(name=asked.tool, metric=base.metric, group_by=group_by))
    return (*steps, *added)


def strip_scoped_filters(step: PlanStep, scope: ResolvedScope) -> PlanStep:
    """Drop step filters the scope already decides (its columns, and the year)."""
    owned = {f.column.lower() for f in scope.filters} | {
        year_column(scope.flow).lower()
    }
    filters = {k: v for k, v in step.filters.items() if str(k).lower() not in owned}
    return replace(step, filters=filters) if filters != dict(step.filters) else step


def use_scoped_growth(step: PlanStep) -> PlanStep:
    swap = SCOPED_SWAPS.get(step.name)
    return replace(step, name=swap, options={}) if swap else step


def asks_growth(understanding: Understanding) -> bool:
    return _mentions(understanding, _GROWTH_WORDS)


def asks_performance(understanding: Understanding) -> bool:
    return _mentions(understanding, _PERFORMANCE_WORDS)


def ensure_growth(
    steps: tuple[PlanStep, ...],
    understanding: Understanding,
    second_round: bool,
    earlier: tuple[PlanStep, ...] = (),
) -> tuple[PlanStep, ...]:
    """A growth question always carries a growth figure, cut like the main list.

    Left to round two when the planner asked for one ("the top 3 and their growth"
    needs the top 3 first); round two adds it if the planner still did not.
    """
    if second_round or not asks_growth(understanding):
        return steps
    if any(s.name in COMPARISON_TOOLS for s in (*earlier, *steps)):
        return steps
    base = (*earlier, *steps, PlanStep(name="compute_breakdown"))[0]
    growth = PlanStep(name=GROWTH_TOOL, metric=base.metric, group_by=base.group_by)
    return (*steps, growth)


def ensure_value_beside_growth(
    steps: tuple[PlanStep, ...],
    scope: ResolvedScope,
    earlier: tuple[PlanStep, ...] = (),
) -> tuple[PlanStep, ...]:
    """Growth reads against the value it grew from: "+7%" alone says nothing of size.

    Each growth step gets the measure itself, cut the same way, so the KPI shows
    "$12.4M, +7%" and a growth-by-product table carries premium beside growth.
    Only for one year: over several years the total and the per-year growth
    would not line up row for row.
    """
    if scope.period is None or len(scope.period.years) != 1:
        return steps
    have = {(s.name, s.group_by) for s in (*earlier, *steps)}
    added = tuple(
        PlanStep(name="compute_breakdown", metric=s.metric, group_by=s.group_by)
        for s in steps
        if s.name == GROWTH_TOOL and ("compute_breakdown", s.group_by) not in have
    )
    return (*added, *steps) if added else steps


def ensure_value_beside_rank(
    steps: tuple[PlanStep, ...],
    scope: ResolvedScope,
    earlier: tuple[PlanStep, ...] = (),
) -> tuple[PlanStep, ...]:
    """A rank reads beside the figure it ranks: "#2 of 9" alone hides the gap.

    A rank for a named carrier (or product) gets that subject's measure cut the
    same way; a ranked list gets the measure per ranked value, so each row shows
    its rank and its premium.
    """
    have = {(s.name, s.group_by) for s in (*earlier, *steps)}
    added: list[PlanStep] = []
    for step in steps:
        if step.name not in MARKET_TOOLS:
            continue
        group_by = rank_companion_cut(step, scope)
        if ("compute_breakdown", group_by) in have:
            continue
        have.add(("compute_breakdown", group_by))
        added.append(
            PlanStep(name="compute_breakdown", metric=step.metric, group_by=group_by)
        )
    # The measure first: the KPI leads with premium and the table runs largest first.
    return (*added, *steps)


def rank_companion_cut(step: PlanStep, scope: ResolvedScope) -> tuple[str, ...]:
    """The cut whose measure lines up row for row with this rank's rows."""
    rank_by = str(step.options.get("rank_by") or "")
    if any(names_ranked_entity(f, rank_by) for f in scope.filters):
        return step.group_by
    column = ranked_column(scope.flow, rank_by)
    return (column, *(c for c in step.group_by if c != column))


def ensure_performance_set(
    steps: tuple[PlanStep, ...], understanding: Understanding, scope: ResolvedScope
) -> tuple[PlanStep, ...]:
    """ "How is AIG performing?" means premium, growth and (for a carrier) its rank."""
    if scope.flow != "gpr" or not asks_performance(understanding):
        return steps
    first = steps[0] if steps else None
    group_by = first.group_by if first and not first.options.get("top_n") else ()
    wanted = [
        PlanStep(name="compute_breakdown", metric="premium", group_by=group_by),
        PlanStep(name=GROWTH_TOOL, metric="premium", group_by=group_by),
    ]
    if scope.subject():
        wanted.append(
            PlanStep(name="compute_rank", metric="premium", group_by=group_by)
        )
    have = {s.name for s in steps}
    return (*steps, *(w for w in wanted if w.name not in have))


def _mentions(understanding: Understanding, words: tuple[str, ...]) -> bool:
    text = f"{understanding.metric} {understanding.question}".lower()
    return any(word in text for word in words)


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
