"""Builds one Chat mode answer, one layer at a time.

Each ``add_*`` owns one layer and calls that layer's module functions. A layer
that has nothing to do for this turn returns ``self`` unchanged. That includes
every layer after the turn has *stopped*: a non-data reply or a clarification
ends the turn early, and the rest of the chain then reads as a no-op. No
``add_*`` calls another, and the order lives only in ``pipeline.py``.
"""

from __future__ import annotations

from core.agents.common.peer_privacy import PeerRedactor, redactor_for
from core.chat_mode.answer import fallback_text, try_write_answer
from core.chat_mode.carry_forward import carry_forward
from core.chat_mode.clarify import apply_answer, decide_clarification
from core.chat_mode.clock import with_period
from core.chat_mode.contracts import (
    AnswerBody,
    ChatDeps,
    ChatMemory,
    ChatPlan,
    ChatRequest,
    ChatResult,
    Clarification,
    ResolvedScope,
    StepResult,
    Transparency,
    Understanding,
)
from core.chat_mode.execute import execute_plan, focus_on_ranked
from core.chat_mode.figures import answer_facts, fact_lines
from core.chat_mode.mapping import map_entities
from core.chat_mode.memory import load_memory
from core.chat_mode.non_data import reply_to
from core.chat_mode.planner import propose_plan
from core.chat_mode.policies import apply_policies
from core.chat_mode.preferences import apply_preferences
from core.chat_mode.shape import SHAPE_BUILDERS, choose_shape
from core.chat_mode.transparency import describe_scope
from core.chat_mode.understand import understand_question
from core.chat_mode.verify import verify_answer

UNSUPPORTED_TEXT = (
    "I can't answer that one in Chat mode yet: none of the signed-off calculations "
    "covers it. Try asking it in Analyst mode."
)


class ChatResultBuilder:
    """Accumulates one turn's layers into a ``ChatResult``."""

    def __init__(self, request: ChatRequest, deps: ChatDeps) -> None:
        self._request = request
        self._deps = deps
        self._memory = ChatMemory()
        self._understanding: Understanding | None = None
        self._scope: ResolvedScope | None = None
        self._redactor: PeerRedactor | None = None
        self._plan = ChatPlan()
        self._results: tuple[StepResult, ...] = ()
        self._status = "answered"
        self._text = ""
        self._body = AnswerBody()
        self._transparency: Transparency | None = None
        self._stopped: ChatResult | None = None

    @classmethod
    def resuming(
        cls,
        request: ChatRequest,
        deps: ChatDeps,
        understanding: Understanding,
        scope: ResolvedScope,
    ) -> ChatResultBuilder:
        """A builder picking up a turn that stopped to ask a question."""
        builder = cls(request, deps)
        builder._understanding = understanding
        builder._scope = scope
        return builder

    # ── Layer 6 (read) ──────────────────────────────────────────────────────

    def add_memory(self) -> ChatResultBuilder:
        self._memory = load_memory(
            self._request.chat_state, self._deps.prefs, self._request.user_id
        )
        return self

    # ── Layers 1 + 3 ────────────────────────────────────────────────────────

    def add_understanding(self) -> ChatResultBuilder:
        self._deps.on_step("chat_understand")
        self._understanding = understand_question(
            self._request.question,
            self._memory,
            self._deps.today(),
            client=self._deps.understand_client,
        )
        return self

    def add_non_data_reply(self) -> ChatResultBuilder:
        if self._stopped or self._understanding is None:
            return self
        if self._understanding.kind != "data_question":
            self._stopped = reply_to(self._understanding, self._request, self._deps)
        return self

    # ── Layer 2 ─────────────────────────────────────────────────────────────

    def add_scope(self) -> ChatResultBuilder:
        if self._stopped or self._understanding is None:
            return self
        self._deps.on_step("chat_match")
        understanding = self._understanding
        scope = map_entities(understanding, self._deps.matcher, self._deps.values)
        scope = carry_forward(self._memory.last_scope, scope, understanding)
        scope = apply_preferences(scope, self._memory.prefs, understanding)
        self._scope = with_period(
            scope, understanding, self._deps.today(), self._deps.coverage(scope.flow)
        )
        return self

    # ── HITL ────────────────────────────────────────────────────────────────

    def add_clarification_answer(
        self, clarification: Clarification, answer: str
    ) -> ChatResultBuilder:
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        self._understanding, self._scope = apply_answer(
            clarification, answer, self._understanding, self._scope, self._deps.matcher
        )
        return self

    def add_clarification(self) -> ChatResultBuilder:
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        question = decide_clarification(
            self._understanding, self._scope, self._deps.values
        )
        if question is not None:
            self._stopped = ChatResult(
                status="clarify",
                text=question.question,
                clarification=question,
                understanding=self._understanding,
                scope=self._scope,
            )
        return self

    # ── Layers 4 + 5 ────────────────────────────────────────────────────────

    def add_results(self) -> ChatResultBuilder:
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        self._deps.on_step("chat_plan")
        self._redactor = redactor_for(self._scope.flow, self._scope.values_by_column())
        plan = propose_plan(
            self._understanding,
            self._scope,
            client=self._deps.planner_client,
            engine=self._deps.engine,
        )
        self._plan = apply_policies(plan, self._understanding, self._scope)
        self._deps.on_step("chat_fetch")
        results = execute_plan(
            self._plan,
            self._scope,
            engine=self._deps.engine,
            matcher=self._deps.matcher,
            redactor=self._redactor,
        )
        self._results = focus_on_ranked(results, self._redactor)
        return self

    def add_second_round_results(self) -> ChatResultBuilder:
        """Round two, only when round one asked for it and produced numbers to use."""
        if self._stopped or self._scope is None or self._redactor is None:
            return self
        if not self._plan.needs_second_round or not answer_facts(self._results):
            return self
        plan = propose_plan(
            self._understanding,
            self._scope,
            self._results,
            client=self._deps.planner_client,
            engine=self._deps.engine,
        )
        plan = apply_policies(
            plan,
            self._understanding,
            self._scope,
            earlier=tuple(r.step for r in self._results),
        )
        more = execute_plan(
            plan,
            self._scope,
            engine=self._deps.engine,
            matcher=self._deps.matcher,
            redactor=self._redactor,
        )
        self._results = focus_on_ranked((*self._results, *more), self._redactor)
        return self

    # ── The answer ──────────────────────────────────────────────────────────

    def add_answer(self) -> ChatResultBuilder:
        if self._stopped or self._scope is None or self._redactor is None:
            return self
        if not self._plan.steps or all(r.rejected for r in self._results):
            self._status, self._text = "unsupported", UNSUPPORTED_TEXT
            return self
        scope, lines = self._scope, fact_lines(self._results, self._scope.flow)
        if not lines:
            self._text = fallback_text(lines, scope, "text")
            return self
        self._deps.on_step("chat_write")
        shape = choose_shape(
            self._results, self._understanding, self._memory.prefs, scope.flow
        )
        self._body = SHAPE_BUILDERS[shape](self._results, scope.flow, self._redactor)
        question, client = self._request.question, self._deps.writer_client
        draft = try_write_answer(
            question, lines, scope, self._body.shape, client=client
        )
        outcome = verify_answer(draft, lines, scope, self._body, self._redactor)
        if not outcome.ok and draft:
            correction = f"These figures are not in the facts: {', '.join(outcome.unsupported)}. Use only the given figures."
            draft = try_write_answer(
                question,
                lines,
                scope,
                self._body.shape,
                correction=correction,
                client=client,
            )
            outcome = verify_answer(draft, lines, scope, self._body, self._redactor)
        self._text = (
            outcome.text
            if outcome.ok
            else fallback_text(lines, scope, self._body.shape)
        )
        return self

    def add_transparency(self) -> ChatResultBuilder:
        if self._stopped or self._scope is None:
            return self
        self._transparency = describe_scope(self._scope, self._understanding)
        return self

    def build(self) -> ChatResult:
        if self._stopped is not None:
            return self._stopped
        return ChatResult(
            status=self._status,
            text=self._text,
            body=self._body,
            transparency=self._transparency,
            understanding=self._understanding,
            scope=self._scope,
        )
