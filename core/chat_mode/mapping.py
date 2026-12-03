"""Layer 2: match the names a user typed to the values stored in the database.

No model call. Aliases in ``core/registry/flows.yaml`` (SG -> Singapore) and the
shared fuzzy matcher (chubb -> CHUBB LIMITED) do the work. A name that matches
several values closely is kept as *ambiguous*, and one that matches nothing as
*unmatched*: the clarification step asks about both rather than guessing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from rapidfuzz import fuzz, process

from core.chat_mode.contracts import (
    EntityMention,
    OpenMention,
    ResolvedScope,
    ScopeFilter,
    Understanding,
    ValueMatcher,
)
from core.chat_mode.vocabulary import NOT_A_CARRIER, columns_for

#: Corporate words that never tell two carriers apart.
_NOISE_WORDS = frozenset(
    {
        "group",
        "limited",
        "ltd",
        "insurance",
        "holdings",
        "holding",
        "company",
        "co",
        "inc",
        "plc",
        "the",
    }
)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")
_SUGGESTION_LIMIT = 3
_OPTION_LIMIT = 4


@dataclass(frozen=True)
class MentionMatch:
    """How one mention resolved: a value, a choice to make, or nothing."""

    mention: EntityMention
    column: str = ""
    value: str = ""
    options: tuple[str, ...] = ()
    found: bool = True


def map_entities(
    understanding: Understanding,
    matcher: ValueMatcher,
    values: Callable[[str, str], list[str]],
) -> ResolvedScope:
    """Resolve every mention in the question to stored values, per kind of name."""
    flow = understanding.flow
    matches = [
        match_mention(flow, mention, matcher, values)
        for mention in understanding.entities
        if is_filterable(flow, mention)
    ]
    return ResolvedScope(
        flow=flow,
        filters=merge_filters(m for m in matches if m.value),
        ambiguous=tuple(_open(m) for m in matches if m.found and not m.value),
        unmatched=tuple(_open(m) for m in matches if not m.found),
    )


def is_filterable(flow: str, mention: EntityMention) -> bool:
    if not mention.text.strip() or not columns_for(flow, mention.kind):
        return False
    return not (mention.kind == "carrier" and normalise(mention.text) in NOT_A_CARRIER)


def match_mention(
    flow: str,
    mention: EntityMention,
    matcher: ValueMatcher,
    values: Callable[[str, str], list[str]],
) -> MentionMatch:
    """Try each column the kind can live in; the first column with a hit decides."""
    columns = columns_for(flow, mention.kind)
    for column in columns:
        hits = matcher(flow, column, mention.text)
        if hits:
            return pick_value(mention, column, hits)
    suggestions = nearest_values(mention.text, values(flow, columns[0]))
    return MentionMatch(mention, column=columns[0], options=suggestions, found=False)


def pick_value(mention: EntityMention, column: str, hits: list[str]) -> MentionMatch:
    """One hit, or one hit equal to the typed name once noise words are removed, wins."""
    typed = normalise(mention.text)
    exact = [hit for hit in hits if normalise(hit) == typed]
    if len(exact) == 1:
        return MentionMatch(mention, column=column, value=exact[0])
    if len(hits) == 1:
        return MentionMatch(mention, column=column, value=hits[0])
    return MentionMatch(mention, column=column, options=tuple(hits[:_OPTION_LIMIT]))


def nearest_values(text: str, candidates: Iterable[str]) -> tuple[str, ...]:
    """The closest stored values to a name that matched nothing, for "did you mean".

    Kept to values that plausibly match, so a nonsense word offers nothing rather
    than three random carriers.
    """
    pool = [str(c) for c in candidates if str(c).strip()]
    found = process.extract(
        text, pool, scorer=fuzz.WRatio, limit=_SUGGESTION_LIMIT, score_cutoff=60
    )
    return tuple(choice for choice, _score, _index in found)


def merge_filters(matches: Iterable[MentionMatch]) -> tuple[ScopeFilter, ...]:
    """One filter per column; two countries in a question become one filter of two."""
    merged: dict[str, ScopeFilter] = {}
    for match in matches:
        current = merged.get(match.column)
        if current is None:
            merged[match.column] = ScopeFilter(
                kind=match.mention.kind,
                column=match.column,
                values=(match.value,),
                asked_as=match.mention.text,
            )
        elif match.value not in current.values:
            merged[match.column] = ScopeFilter(
                kind=current.kind,
                column=current.column,
                values=(*current.values, match.value),
                asked_as=f"{current.asked_as}, {match.mention.text}",
            )
    return tuple(merged.values())


def normalise(name: str) -> str:
    words = _NON_ALNUM.sub(" ", str(name).lower()).split()
    kept = [w for w in words if w not in _NOISE_WORDS]
    return " ".join(kept or words)


def _open(match: MentionMatch) -> OpenMention:
    return OpenMention(
        kind=match.mention.kind,
        column=match.column,
        text=match.mention.text,
        options=match.options,
    )
