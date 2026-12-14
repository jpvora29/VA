"""Builds one Chat mode answer, one layer at a time.

Each ``add_*`` owns one layer and calls that layer's module functions. A layer
that has nothing to do for this turn returns ``self`` unchanged. That includes
every layer after the turn has *stopped*: a non-data reply or a clarification
ends the turn early, and the rest of the chain then reads as a no-op. No
``add_*`` calls another, and the order lives only in ``pipeline.py``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from core.agents.common.peer_privacy import PeerRedactor, redactor_for
from core.chat_mode.answer import fallback_text, try_write_answer
from core.chat_mode.both_datasets import (
    compare_datasets,
    read_as_both,
)
from core.chat_mode.carry_forward import carry_forward
from core.chat_mode.clarify import decide_clarification
from core.chat_mode.clarify_answer import apply_answer
from core.chat_mode.clock import with_period
from core.chat_mode.contracts import (
    AnswerBody,
    AskedShape,
    ChatDeps,
    ChatMemory,
    ChatPlan,
    ChatRequest,
    ChatResult,
    Clarification,
    DataCoverage,
    DirectAnswer,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    StepResult,
    Transparency,
    Understanding,
)
from core.chat_mode.execute import execute_plan, focus_on_ranked
from core.chat_mode.figures import FactLine, answer_facts, fact_lines
from core.chat_mode.follow_up import (
    asked_shape,
    carry_question,
    lean_on_previous,
    question_in_context,
    repeat_plan,
)
from core.chat_mode.levels import ScopePart, level_note, scope_has_data, split_levels
from core.chat_mode.mapping import map_entities
from core.chat_mode.memory import load_memory
from core.chat_mode.non_data import reply_to
from core.chat_mode.period_answer import answer_by_period
from core.chat_mode.period_views import read_views, timeframe_only, view_period
from core.chat_mode.planner import propose_plan
from core.chat_mode.planner_filters import adopt_named_filters, keep_found_filters
from core.chat_mode.policies import apply_policies
from core.chat_mode.preferences import apply_preferences
from core.chat_mode.query_filters import year_column
from core.chat_mode.shape import SHAPE_BUILDERS, choose_shape
from core.chat_mode.transparency import describe_scope
from core.chat_mode.unanswered import (
    asks_only_unavailable,
    question_text,
    unanswered_note,
    unanswered_parts,
    unused_names_note,
    worth_trying_analyst,
)
from core.chat_mode.understand import understand_question
from core.chat_mode.verify import verify_answer
from core.chat_mode.vocabulary import columns_for
from logger import get_logger

logger = get_logger(__name__)

TRY_ANALYST = "Try asking it in Analyst mode."
UNSUPPORTED_TEXT = (
    "I can't answer that one in Chat mode yet: none of the signed-off calculations "
    f"covers it. {TRY_ANALYST}"
)
#: One draft and one rewrite, then the templated sentence.
_WRITE_ATTEMPTS = 2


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
        self._parts: tuple[ScopePart, ...] = ()
        self._proposed: tuple[PlanStep, ...] = ()
        self._results: tuple[StepResult, ...] = ()
        self._no_data = False
        self._direct: DirectAnswer | None = None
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
        understanding = understand_question(
            self._request.question,
            self._memory,
            self._deps.today(),
            client=self._deps.understand_client,
        )
        understanding = replace(
            read_as_both(understanding),
            time_phrase=timeframe_only(understanding.time_phrase),
        )
        self._understanding = lean_on_previous(understanding, self._memory)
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
        understanding = carry_question(self._understanding, self._memory.last_asked)
        self._understanding = understanding
        scope = map_entities(understanding, self._deps.matcher, self._deps.values)
        scope = carry_forward(self._memory.last_scope, scope, understanding)
        scope = apply_preferences(scope, self._memory.prefs, understanding)
        self._scope = self._dated(scope)
        return self

    def _dated(self, scope: ResolvedScope) -> ResolvedScope:
        views = read_views(self._understanding, self._asked().topic)
        self._understanding = replace(self._understanding, period_views=views)
        coverage = self._deps.coverage(scope.flow)
        if views and coverage is not None:
            return replace(scope, period=self._period_for_views(scope, coverage))
        return with_period(
            scope,
            self._understanding,
            self._deps.today(),
            self._deps.coverage(scope.flow),
        )

    def _period_for_views(
        self, scope: ResolvedScope, coverage: DataCoverage
    ) -> ResolvedPeriod:
        """An inherited timeframe is kept only if someone chose it, or the last answer
        was a period table too. A default single year would make a one-year table."""
        prior, asked = self._memory.last_scope, self._memory.last_asked
        chosen = prior is not None and (
            (prior.period is not None and prior.period.source != "default")
            or (asked is not None and read_views(self._understanding, asked.topic))
        )
        years = self._deps.values(scope.flow, year_column(scope.flow))
        return view_period(
            self._understanding,
            scope.period if chosen else None,
            self._deps.today(),
            coverage,
            [int(float(y)) for y in years],
        )

    # ── HITL ────────────────────────────────────────────────────────────────

    def add_clarification_answer(
        self, clarification: Clarification, answer: str
    ) -> ChatResultBuilder:
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        self._understanding, scope = apply_answer(
            clarification, answer, self._understanding, self._scope, self._deps.matcher
        )
        self._scope = self._dated(scope)  # an answer about dates clears the period
        return self

    def add_clarification(self) -> ChatResultBuilder:
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        text = question_text(self._understanding)
        question = decide_clarification(
            self._understanding,
            self._scope,
            self._deps.values,
            lambda scope: scope_has_data(scope, text, self._deps.engine),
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

    # ── Premium and survey together ─────────────────────────────────────────

    def add_premium_and_survey(self) -> ChatResultBuilder:
        """A question about both datasets is answered here; the single-dataset layers
        after it then have nothing to do."""
        if self._stopped or self._understanding is None or self._scope is None:
            return self
        if not self._understanding.compares_survey:
            return self
        self._deps.on_step("chat_fetch")
        self._direct = compare_datasets(self._asked().topic, self._scope, self._deps)
        self._text, self._body = self._direct.text, self._direct.body
        return self

    # ── Period tables ───────────────────────────────────────────────────────

    def add_period_tables(self) -> ChatResultBuilder:
        """Quarter on quarter, month on month, trailing 12 months, year to date."""
        if self._stopped or self._direct or self._understanding is None:
            return self
        if self._scope is None or not self._understanding.period_views:
            return self
        if asks_only_unavailable(self._understanding):  # "QoQ loss ratio"
            return self
        self._deps.on_step("chat_fetch")
        self._direct = answer_by_period(
            self._asked().topic,
            self._understanding.period_views,
            self._scope,
            self._deps,
            self._understanding.mentions_peers,
        )
        if self._direct is not None:
            self._text, self._body = self._direct.text, self._direct.body
        return self

    # ── Layers 4 + 5 ────────────────────────────────────────────────────────

    def add_results(self) -> ChatResultBuilder:
        if (
            self._stopped
            or self._direct
            or self._understanding is None
            or self._scope is None
        ):
            return self
        self._deps.on_step("chat_plan")
        previous = self._memory.last_asked
        plan = repeat_plan(self._understanding, self._scope, previous)
        if plan is not None:  # the same calculations again, so the same layout too
            self._understanding = replace(
                self._understanding, wants_list=previous.wants_list
            )
        else:
            plan = propose_plan(
                self._understanding,
                self._scope,
                client=self._deps.planner_client,
                engine=self._deps.engine,
                previous=previous,
            )
        if asks_only_unavailable(self._understanding):
            plan = replace(plan, steps=())
        question = question_text(self._understanding)
        plan, self._scope = adopt_named_filters(
            plan, self._scope, question, self._deps.matcher
        )
        self._parts = split_levels(self._scope, question, self._deps.engine)
        self._redactor = redactor_for(self._scope.flow, self._scope.values_by_column())
        self._proposed = plan.steps
        self._plan = apply_policies(plan, self._understanding, self._scope)
        self._no_data = not scope_has_data(self._scope, question, self._deps.engine)
        if self._no_data:
            return self
        self._deps.on_step("chat_fetch")
        results = execute_plan(
            self._plan,
            self._parts,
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
        plan = keep_found_filters(
            plan, self._scope, question_text(self._understanding), self._results
        )
        self._proposed = (*self._proposed, *plan.steps)
        plan = apply_policies(
            plan,
            self._understanding,
            self._scope,
            earlier=tuple(r.step for r in self._results),
        )
        more = execute_plan(
            plan,
            self._parts,
            engine=self._deps.engine,
            matcher=self._deps.matcher,
            redactor=self._redactor,
        )
        self._results = focus_on_ranked((*self._results, *more), self._redactor)
        self._plan = replace(
            self._plan, unanswered=(*self._plan.unanswered, *plan.unanswered)
        )
        return self

    # ── The answer ──────────────────────────────────────────────────────────

    def add_answer(self) -> ChatResultBuilder:
        if self._stopped or self._scope is None or self._redactor is None:
            return self
        if self._no_data and self._plan.steps:  # a sum over no rows would read "$0"
            self._text = fallback_text((), self._scope, "text")
            return self
        if not self._plan.steps or all(r.rejected for r in self._results):
            self._status, self._text = "unsupported", UNSUPPORTED_TEXT
            return self
        lines = fact_lines(self._results, self._scope.flow)
        if not lines:
            self._text = fallback_text(lines, self._scope, "text")
            return self
        self._deps.on_step("chat_write")
        shape = choose_shape(
            self._results, self._understanding, self._memory.prefs, self._scope.flow
        )
        self._body = SHAPE_BUILDERS[shape](
            self._results, self._scope.flow, self._redactor
        )
        self._text = self._checked_text(lines)
        return self

    def add_unanswered_parts(self) -> ChatResultBuilder:
        """Say which part of the question got no figure, after the part that did."""
        if self._stopped or self._understanding is None:
            return self
        if self._understanding.compares_survey:  # "claims" is a survey area there
            return self
        parts = unanswered_parts(
            self._understanding, self._proposed, self._plan, self._results
        )
        note = unanswered_note(parts)
        if note and self._status == "answered":
            self._text = f"{self._text} {note}".strip()
        elif note:
            analyst = worth_trying_analyst(self._understanding, parts)
            self._text = f"{note} {TRY_ANALYST}" if analyst else note
        return self

    def _checked_text(self, lines: Sequence[FactLine]) -> str:
        """The written answer, once every claim in it agrees with the facts.

        A draft that fails is written once more with what was wrong; a second failure
        shows the templated sentence, which is built from the facts themselves.
        """
        correction = ""
        for _attempt in range(_WRITE_ATTEMPTS):
            draft = try_write_answer(
                question_in_context(self._request.question, self._asked()),
                lines,
                self._scope,
                self._body.shape,
                correction=correction,
                client=self._deps.writer_client,
            )
            if not draft:
                break
            outcome = verify_answer(
                draft, lines, self._scope, self._redactor, self._known_names()
            )
            if outcome.ok:
                return outcome.text
            logger.info("Chat answer rejected: %s", "; ".join(outcome.problems))
            correction = (
                f"The last draft was wrong: {'; '.join(outcome.problems)}. "
                "Write it again using only the facts."
            )
        return fallback_text(lines, self._scope, self._body.shape)

    def _asked(self) -> AskedShape:
        """This turn's question as the next one may lean on it."""
        return asked_shape(
            self._understanding,
            self._plan.steps,
            self._plan.needs_second_round,
            self._memory.last_asked,
        )

    def _known_names(self) -> dict[str, list[str]]:
        """Every stored carrier and market, so one the answer does not cover is caught."""
        flow = self._scope.flow
        found = [c for kind in ("carrier", "country") for c in columns_for(flow, kind)]
        return {column: self._deps.values(flow, column) for column in found}

    def add_transparency(self) -> ChatResultBuilder:
        if self._stopped or self._scope is None:
            return self
        self._transparency = describe_scope(
            self._scope,
            self._understanding,
            level_note(self._parts),
            unused_names_note(self._understanding),
            *(self._direct.notes if self._direct else ()),
        )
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
            asked=self._asked() if self._understanding else None,
        )
