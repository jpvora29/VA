"""Layer 4: the model picks which signed-off analytics tools answer the question.

The tool schemas come from the flow registry, so the model can only name real
metrics and columns, and it never writes SQL. The filters and the timeframe are
already resolved, and the prompt says they are applied automatically.

A question whose second half needs the first half's numbers ("the top 3
carriers, and their growth") is planned in two rounds. In round one the model
also calls ``continue_after_results``. Round two sees round one's results.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from core.analytics.tools.catalog import tool_schemas
from core.chat_mode.contracts import (
    AskedShape,
    ChatPlan,
    PlanStep,
    ResolvedScope,
    StepResult,
    Understanding,
)
from core.chat_mode.follow_up import describe_shape
from core.observability import extract_token_usage, record_token_usage

CONTINUE_TOOL = "continue_after_results"

_CONTINUE_SCHEMA = {
    "type": "function",
    "function": {
        "name": CONTINUE_TOOL,
        "description": (
            "Call this beside your other calls when a later part of the question needs the "
            "numbers those calls return first, e.g. 'the top 3 carriers and their growth'."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

CANNOT_ANSWER_TOOL = "cannot_answer"

#: Offered beside the analytics tools so a missing part is reported, not skipped.
_CANNOT_ANSWER_SCHEMA = {
    "type": "function",
    "function": {
        "name": CANNOT_ANSWER_TOOL,
        "description": (
            "Report one part of the question that no function computes, e.g. a loss "
            "ratio. Call it once per such part, beside the calls for the other parts."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "part": {
                    "type": "string",
                    "description": "The part, in two or three plain words: 'loss ratio'.",
                }
            },
            "required": ["part"],
        },
    },
}

_PLANNER_PROMPT = """
You choose which pre-built analytics functions answer an insurance data question.
You never write SQL and never produce numbers: each function computes its own figure.

Rules:
- Call every function the question needs, and no more.
- The filters and timeframe listed under "Already applied" go on every call
  automatically. Do not repeat them in `filters`.
- `group_by` is the dimension a list or breakdown is cut BY. Omit it for a single total.
- A rank of one carrier among others: compute_rank with NO carrier group_by (the carrier
  filter picks the subject). Its rank per product / market / segment / any category:
  the same call with `group_by` set to that column ("AIG's rank by product").
- Ranking anything other than carriers ("rank the products", "which market ranks
  highest", "where does Property rank"): compute_rank with `rank_by` set to that
  column. Never put a filter on the ranked column; the scope picks the subject.
- A top-N list: compute_breakdown grouped by the column being ranked, with `top_n`
  set to N.
- Top clients / accounts / insureds: compute_breakdown grouped by CLIENT_NAME with
  `top_n` (default 5). Never Client_Segment unless the question says "segment".
- Growth / YoY / change / trend: compute_yoy, cut like the rest of the answer (e.g.
  growth by product = compute_yoy grouped by the product column). The timeframe already
  makes it like-for-like, so never use compute_yoy_to_date.
- Performance / "how is X doing" / overview of a carrier: its premium (compute_breakdown),
  its growth (compute_yoy) and its rank (compute_rank), all three.
- Share of the carrier's own book by product: compute_share_of_portfolio. Its share of
  Marsh's book: compute_share_of_wallet.
- Peers: a carrier against its peers needs the carrier figure AND the peer average tool.
  Never list individual peers.
- "Follow-up to" gives the question before this one and how it was answered. Keep its
  measure, cut and `top_n` wherever this question does not ask for something else.
  "Compare with X" adds X: group by the column that holds both names.
- A question with several parts gets a call for every part.
- A part no function computes: call cannot_answer for it, beside the calls for the
  other parts. Never answer it with a different measure.
- `filters` holds only names the question states and "Already applied" lacks.
""".strip()

_ROUND_TWO = """
Round one already ran; its results are below. Now call only what the remaining part of
the question needs, putting the values you need from these results into `filters`
(for example the carriers round one found).
""".strip()


def propose_plan(
    understanding: Understanding,
    scope: ResolvedScope,
    earlier: Sequence[StepResult] = (),
    *,
    client: Any = None,
    engine: Any = None,
    previous: AskedShape | None = None,
) -> ChatPlan:
    schemas = tool_schemas(scope.flow, engine=engine)
    if not schemas:
        return ChatPlan()
    schemas = [*schemas, _CANNOT_ANSWER_SCHEMA]
    if not earlier:
        schemas = [*schemas, _CONTINUE_SCHEMA]
    messages = build_messages(understanding, scope, earlier, previous)
    response = resolve_client(client).bind_tools(schemas).invoke(messages)
    record_token_usage(
        extract_token_usage(response), label="chat_mode_plan", node="chat_mode"
    )
    return read_plan(response)


def build_messages(
    understanding: Understanding,
    scope: ResolvedScope,
    earlier: Sequence[StepResult],
    previous: AskedShape | None = None,
) -> list[Any]:
    from langchain_core.messages import HumanMessage, SystemMessage

    system = _PLANNER_PROMPT if not earlier else f"{_PLANNER_PROMPT}\n\n{_ROUND_TWO}"
    lines = [
        f"Question: {understanding.question}",
        f"Measure asked for: {understanding.metric}",
        f"Parts of the question: {json.dumps(list(understanding.sub_questions))}",
        f"Already applied filters: {json.dumps(scope.values_by_column())}",
        f"Already applied timeframe: {scope.period.label if scope.period else 'all years'}",
        f"Compares with peers: {understanding.mentions_peers}",
    ]
    if understanding.is_follow_up and previous is not None:
        lines.append(f'Follow-up to: "{previous.topic}" ({describe_shape(previous)})')
    if earlier:
        lines.append(
            f"Round one results: {json.dumps(_results_digest(earlier), default=str)}"
        )
    return [SystemMessage(content=system), HumanMessage(content="\n".join(lines))]


def read_plan(response: Any) -> ChatPlan:
    """The model's tool calls as plan steps, in the order it made them."""
    steps: list[PlanStep] = []
    second_round = False
    unanswered: list[str] = []
    for call in getattr(response, "tool_calls", None) or []:
        name = _field(call, "name")
        args = dict(_field(call, "args") or {})
        if name == CONTINUE_TOOL:
            second_round = True
        elif name == CANNOT_ANSWER_TOOL:
            unanswered.append(str(args.get("part") or "").strip())
        elif name:
            steps.append(to_step(name, args))
    return ChatPlan(
        steps=tuple(steps),
        needs_second_round=second_round,
        unanswered=tuple(part for part in unanswered if part),
    )


def to_step(name: str, args: dict[str, Any]) -> PlanStep:
    group_by = args.pop("group_by", None) or ()
    if isinstance(group_by, str):
        group_by = (group_by,)
    return PlanStep(
        name=name,
        metric=str(args.pop("metric", "") or ""),
        group_by=tuple(group_by),
        filters=dict(args.pop("filters", None) or {}),
        options={k: v for k, v in args.items() if v not in (None, "")},
    )


def resolve_client(client: Any) -> Any:
    if client is not None:
        return client
    from core.llm.predict import tier_client

    return tier_client("balanced")


def _results_digest(results: Sequence[StepResult]) -> list[dict[str, Any]]:
    return [{"tool": r.step.name, "rows": list(r.rows[:15])} for r in results]


def _field(call: Any, key: str) -> Any:
    return call.get(key) if isinstance(call, dict) else getattr(call, key, None)
