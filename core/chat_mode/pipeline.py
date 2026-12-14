"""Chat mode: answer a question in plain English, a short table or a KPI card.

Read top to bottom, this is the whole flow. Each line is one layer.
"""

from __future__ import annotations

from core.chat_mode.builder import ChatResultBuilder
from core.chat_mode.contracts import (
    ChatDeps,
    ChatRequest,
    ChatResult,
    Clarification,
    ResolvedScope,
    Understanding,
)


def answer_chat_question(request: ChatRequest, deps: ChatDeps) -> ChatResult:
    return (
        ChatResultBuilder(request, deps)
        .add_memory()
        .add_understanding()  # layers 1 + 3: one model call
        .add_non_data_reply()  # hello / help / preferences / off-topic: stops here
        .add_scope()  # layer 2: names -> stored values, follow-up, preferences, period
        .add_clarification()  # HITL: one question back, stops here
        .add_premium_and_survey()  # asks for both datasets: answers here
        .add_period_tables()  # QoQ, MoM, TTM or YTD over years: answers here
        .add_results()  # layers 4 + 5: plan, policies, run the tools
        .add_second_round_results()  # only when part two needs part one's numbers
        .add_answer()  # shape, write, verify
        .add_unanswered_parts()  # name any part that got no figure
        .add_transparency()  # filters + timeframe, always
        .build()
    )


def resume_after_clarification(
    request: ChatRequest,
    deps: ChatDeps,
    understanding: Understanding,
    scope: ResolvedScope,
    clarification: Clarification,
    answer: str,
) -> ChatResult:
    return (
        ChatResultBuilder.resuming(request, deps, understanding, scope)
        .add_memory()
        .add_clarification_answer(clarification, answer)
        .add_clarification()  # another gap gets its own question
        .add_premium_and_survey()
        .add_period_tables()
        .add_results()
        .add_second_round_results()
        .add_answer()
        .add_unanswered_parts()
        .add_transparency()
        .build()
    )
