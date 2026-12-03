"""HITL: decide whether to ask the user one question before answering, and fold
their answer back into the scope.

Rules run in order and the first that fires asks. Only one question is asked at
a time; after an answer the rules run again, so a second gap gets its own turn.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from core.chat_mode.contracts import (
    Clarification,
    OpenMention,
    ResolvedScope,
    ScopeFilter,
    Understanding,
    ValueMatcher,
)
from core.chat_mode.vocabulary import SCOPE_KINDS, columns_for, kind_label

SKIP_ANSWER = "__skip__"
_MARKET_OPTIONS = 8

ValuesLookup = Callable[[str, str], list[str]]


def ask_about_ambiguous_name(
    understanding: Understanding, scope: ResolvedScope, values: ValuesLookup
) -> Clarification | None:
    if not scope.ambiguous:
        return None
    open_ = scope.ambiguous[0]
    return Clarification(
        qid=f"ambiguous:{open_.column}:{open_.text}",
        question=f'"{open_.text}" matches more than one {kind_label(open_.kind).lower()}. Which one do you mean?',
        options=open_.options,
        kind=open_.kind,
        column=open_.column,
        term=open_.text,
    )


def ask_about_unknown_name(
    understanding: Understanding, scope: ResolvedScope, values: ValuesLookup
) -> Clarification | None:
    if not scope.unmatched:
        return None
    open_ = scope.unmatched[0]
    label = kind_label(open_.kind).lower()
    question = (
        f'I couldn\'t find a {label} called "{open_.text}". Did you mean one of these?'
        if open_.options
        else f'I couldn\'t find a {label} called "{open_.text}". Which {label} do you mean?'
    )
    return Clarification(
        qid=f"unmatched:{open_.column}:{open_.text}",
        question=question,
        options=open_.options,
        kind=open_.kind,
        column=open_.column,
        term=open_.text,
    )


def ask_about_meaning(
    understanding: Understanding, scope: ResolvedScope, values: ValuesLookup
) -> Clarification | None:
    if not understanding.clarify_question or len(understanding.clarify_options) < 2:
        return None
    return Clarification(
        qid="meaning",
        question=understanding.clarify_question,
        options=understanding.clarify_options,
        kind="meaning",
    )


def ask_for_scope(
    understanding: Understanding, scope: ResolvedScope, values: ValuesLookup
) -> Clarification | None:
    """No carrier, market or region, and no timeframe: ask which market."""
    named_scope = any(f.kind in SCOPE_KINDS for f in scope.filters)
    named_time = scope.period is not None and scope.period.source != "default"
    if named_scope or named_time or understanding.time_phrase:
        return None
    column = columns_for(scope.flow, "country")[0]
    return Clarification(
        qid=f"scope:{column}",
        question="Which market should I look at?",
        options=tuple(values(scope.flow, column)[:_MARKET_OPTIONS]),
        kind="country",
        column=column,
    )


#: Tried in order; the first that returns a question wins.
CLARIFY_RULES: tuple[
    Callable[[Understanding, ResolvedScope, ValuesLookup], Clarification | None], ...
] = (
    ask_about_ambiguous_name,
    ask_about_unknown_name,
    ask_about_meaning,
    ask_for_scope,
)


def decide_clarification(
    understanding: Understanding,
    scope: ResolvedScope,
    values: ValuesLookup,
) -> Clarification | None:
    for rule in CLARIFY_RULES:
        question = rule(understanding, scope, values)
        if question is not None:
            return question
    return None


# ── Folding the answer back in ──────────────────────────────────────────────


def apply_answer(
    clarification: Clarification,
    answer: str,
    understanding: Understanding,
    scope: ResolvedScope,
    matcher: ValueMatcher,
) -> tuple[Understanding, ResolvedScope]:
    """The understanding and scope after the user answered ``clarification``."""
    if clarification.kind == "meaning":
        if answer == SKIP_ANSWER:
            return replace(
                understanding, clarify_question="", clarify_options=()
            ), scope
        return replace(
            understanding, metric=answer, clarify_question="", clarify_options=()
        ), scope
    scope = _without_open(scope, clarification)
    if answer == SKIP_ANSWER or not answer.strip():
        return understanding, scope
    value = resolve_answer(clarification, answer, scope.flow, matcher)
    if value is None:
        return understanding, _with_unmatched(scope, clarification, answer)
    added = ScopeFilter(
        kind=clarification.kind,
        column=clarification.column,
        values=(value,),
        asked_as=clarification.term or answer,
    )
    kept = tuple(f for f in scope.filters if f.column != added.column)
    return understanding, replace(scope, filters=(*kept, added))


def resolve_answer(
    clarification: Clarification, answer: str, flow: str, matcher: ValueMatcher
) -> str | None:
    """A picked option is exact; typed text is matched like any other name."""
    if answer in clarification.options:
        return answer
    hits = matcher(flow, clarification.column, answer)
    return hits[0] if hits else None


def _without_open(scope: ResolvedScope, clarification: Clarification) -> ResolvedScope:
    def keep(open_: OpenMention) -> bool:
        return not (
            open_.column == clarification.column and open_.text == clarification.term
        )

    return replace(
        scope,
        ambiguous=tuple(m for m in scope.ambiguous if keep(m)),
        unmatched=tuple(m for m in scope.unmatched if keep(m)),
    )


def _with_unmatched(
    scope: ResolvedScope, clarification: Clarification, answer: str
) -> ResolvedScope:
    still_open = OpenMention(
        kind=clarification.kind, column=clarification.column, text=answer
    )
    return replace(scope, unmatched=(*scope.unmatched, still_open))
