"""Fold the user's answer to a clarifying question back into the question and scope.

A picked option can carry an effect ("drop this filter", "use this timeframe"), written
as ``action:value`` so it survives being stored with the chat. Each action is one small
function in ``EFFECTS``. Anything typed instead of picked is matched like any other name.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from core.chat_mode.clock import read_period_phrase, today
from core.chat_mode.contracts import (
    Clarification,
    OpenMention,
    ResolvedScope,
    ScopeFilter,
    Understanding,
    ValueMatcher,
)

SKIP_ANSWER = "__skip__"

Turn = tuple[Understanding, ResolvedScope]

_NOT_ABOUT_A_NAME = frozenset({"timeframe", "conflict"})


def apply_answer(
    clarification: Clarification,
    answer: str,
    understanding: Understanding,
    scope: ResolvedScope,
    matcher: ValueMatcher,
) -> Turn:
    """The understanding and scope after the user answered ``clarification``."""
    scope = replace(scope, settled=(*scope.settled, clarification.qid))
    skipped = answer == SKIP_ANSWER or not answer.strip()
    effect = clarification.effects.get(answer)
    if effect is not None:
        action, _, value = effect.partition(":")
        return EFFECTS[action](value, understanding, scope)
    if clarification.kind == "meaning":
        return _settle_meaning("" if skipped else answer, understanding, scope)
    if skipped and clarification.kind in _NOT_ABOUT_A_NAME:
        return understanding, scope
    if clarification.kind == "timeframe" or _names_dates(clarification, answer):
        return use_timeframe(answer, understanding, scope)
    if clarification.kind == "conflict":
        return understanding, _swap_any(answer, scope, matcher)
    scope = _without_open(scope, clarification)
    if skipped:
        return understanding, replace(
            scope, skipped=(*scope.skipped, clarification.term)
        )
    return understanding, _name_answered(clarification, answer, scope, matcher)


# ── What a picked option does ───────────────────────────────────────────────


def use_metric(value: str, understanding: Understanding, scope: ResolvedScope) -> Turn:
    return _settle_meaning(value, understanding, scope)


def use_timeframe(
    value: str, understanding: Understanding, scope: ResolvedScope
) -> Turn:
    """The period is cleared, so the caller resolves the new phrase against the data."""
    return replace(understanding, time_phrase=value), replace(scope, period=None)


def drop_filter(value: str, understanding: Understanding, scope: ResolvedScope) -> Turn:
    kept = tuple(f for f in scope.filters if f.column != value)
    return understanding, replace(scope, filters=kept)


def move_filter(value: str, understanding: Understanding, scope: ResolvedScope) -> Turn:
    """ "from column|kind|column|value": the same word, read as another kind of name."""
    old_column, kind, column, stored = value.split("|", 3)
    old = next((f for f in scope.filters if f.column == old_column), None)
    typed = old.asked_as if old else stored
    kept = tuple(f for f in scope.filters if f.column not in {old_column, column})
    moved = ScopeFilter(kind=kind, column=column, values=(stored,), asked_as=typed)
    return understanding, replace(scope, filters=(*kept, moved))


def keep_as_read(
    _value: str, understanding: Understanding, scope: ResolvedScope
) -> Turn:
    return understanding, scope


EFFECTS: dict[str, Callable[[str, Understanding, ResolvedScope], Turn]] = {
    "metric": use_metric,
    "time": use_timeframe,
    "drop": drop_filter,
    "move": move_filter,
    "keep": keep_as_read,
}


# ── Typed answers ───────────────────────────────────────────────────────────


def _names_dates(clarification: Clarification, answer: str) -> bool:
    """A year typed at "there is no data for ..." changes the dates, not a name."""
    return (
        clarification.kind == "conflict"
        and read_period_phrase(answer, today()) is not None
    )


def resolve_answer(
    clarification: Clarification, answer: str, flow: str, matcher: ValueMatcher
) -> str | None:
    """A picked option is exact; typed text is matched like any other name."""
    if answer in clarification.options:
        return answer
    hits = matcher(flow, clarification.column, answer)
    return hits[0] if hits else None


def _name_answered(
    clarification: Clarification,
    answer: str,
    scope: ResolvedScope,
    matcher: ValueMatcher,
) -> ResolvedScope:
    value = resolve_answer(clarification, answer, scope.flow, matcher)
    if value is None:
        return _with_unmatched(scope, clarification, answer)
    added = ScopeFilter(
        kind=clarification.kind,
        column=clarification.column,
        values=(value,),
        asked_as=clarification.term or answer,
    )
    kept = tuple(f for f in scope.filters if f.column != added.column)
    return replace(scope, filters=(*kept, added))


def _swap_any(
    answer: str, scope: ResolvedScope, matcher: ValueMatcher
) -> ResolvedScope:
    """A name typed at a conflict replaces the filter of the kind it matches."""
    for f in scope.filters:
        hits = matcher(scope.flow, f.column, answer)
        if hits:
            swapped = replace(f, values=(hits[0],), source="asked", asked_as=answer)
            return replace(
                scope,
                filters=tuple(swapped if g is f else g for g in scope.filters),
            )
    return scope


def _settle_meaning(
    metric: str, understanding: Understanding, scope: ResolvedScope
) -> Turn:
    return replace(
        understanding,
        metric=metric or understanding.metric,
        clarify_question="",
        clarify_options=(),
    ), scope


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
