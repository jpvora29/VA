"""HITL: decide whether to ask the user one question before answering.

Rules run in order and the first that fires asks. Only one question is asked at a time;
after an answer the rules run again, so a second gap gets its own turn, and a question
already answered is never asked twice. ``conflicts`` holds the rules about words or data
that disagree; ``clarify_answer`` folds the answer back in.
"""

from __future__ import annotations

from collections.abc import Callable

from core.chat_mode.conflicts import (
    DataCheck,
    Lookups,
    ValuesLookup,
    ask_about_empty_scope,
    ask_best_by_what,
    ask_which_kind,
    ask_which_share,
    ask_which_timeframe,
    ask_whose_book,
)
from core.chat_mode.contracts import Clarification, ResolvedScope, Understanding
from core.chat_mode.vocabulary import SCOPE_KINDS, columns_for, kind_label

_MARKET_OPTIONS = 8


def ask_about_ambiguous_name(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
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
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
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
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    if not understanding.clarify_question or len(understanding.clarify_options) < 2:
        return None
    return Clarification(
        qid="meaning",
        question=understanding.clarify_question,
        options=understanding.clarify_options,
        kind="meaning",
        why="Each one gives a different answer.",
    )


def ask_for_scope(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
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
        options=tuple(lookups.values(scope.flow, column)[:_MARKET_OPTIONS]),
        kind="country",
        column=column,
    )


Rule = Callable[[Understanding, ResolvedScope, Lookups], Clarification | None]

#: Tried in order; the first that returns a question wins. Names first, since every
#: later check reads them, and the data check last, once the scope is settled.
CLARIFY_RULES: tuple[Rule, ...] = (
    ask_about_ambiguous_name,
    ask_about_unknown_name,
    ask_which_kind,
    ask_whose_book,
    ask_which_share,
    ask_best_by_what,
    ask_about_meaning,
    ask_which_timeframe,
    ask_for_scope,
    ask_about_empty_scope,
)


def decide_clarification(
    understanding: Understanding,
    scope: ResolvedScope,
    values: ValuesLookup,
    has_data: DataCheck = lambda _scope: True,
) -> Clarification | None:
    lookups = Lookups(values=values, has_data=has_data)
    for rule in CLARIFY_RULES:
        question = rule(understanding, scope, lookups)
        if question is not None and question.qid not in scope.settled:
            return question
    return None
