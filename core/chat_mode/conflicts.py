"""Questions worth asking because the words, or the data, do not agree.

Each rule here fires only when two readings would give DIFFERENT figures, or when the
filters together match nothing. Every option offered is checked first: a suggestion
never leads to another empty answer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace

from core.chat_mode.contracts import (
    Clarification,
    ResolvedScope,
    ScopeFilter,
    Understanding,
)
from core.chat_mode.period_views import names_dates
from core.chat_mode.vocabulary import columns_for, kind_label

ValuesLookup = Callable[[str, str], list[str]]
DataCheck = Callable[[ResolvedScope], bool]


@dataclass(frozen=True)
class Lookups:
    """What a rule may look up: stored names, and whether a scope has any data."""

    values: ValuesLookup
    has_data: DataCheck = lambda _scope: True


# ── The same word, two measures ─────────────────────────────────────────────

_SHARE = re.compile(
    r"(?:['’]s|\b(?:its|their|our|my|what|which|the))\s+share\b|\bshare of (?:business|book|premium)\b",
    re.IGNORECASE,
)
_SHARE_SAID = re.compile(
    r"\b(?:wallet|portfolio|market share|appetite)\b"
    r"|\bshare of (?:the )?(?:marsh|total|all|market|our)\b",
    re.IGNORECASE,
)
_SHARE_CHOICES = {
    "Share of wallet": "Its part of all the premium Marsh places here",
    "Share of portfolio": "How its own book splits by product",
}

_BEST = re.compile(r"\b(?:best|worst|strongest|weakest)\b", re.IGNORECASE)
_MEASURE_SAID = re.compile(
    r"\b(?:premiums?|gwp|grow\w*|yoy|nps|scores?|ratings?|share|rank\w*|biggest|largest)\b",
    re.IGNORECASE,
)
_BEST_CHOICES = {
    "Premium": "The largest book",
    "Growth": "The fastest rise on the year before",
    "Share of wallet": "The largest part of Marsh-placed premium",
}


def ask_which_share(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    text = understanding.question
    if scope.flow != "gpr" or not _SHARE.search(text) or _SHARE_SAID.search(text):
        return None
    return _measure_question("share", "Which share do you mean?", _SHARE_CHOICES)


def ask_best_by_what(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    match = _BEST.search(understanding.question)
    if scope.flow != "gpr" or not match or _MEASURE_SAID.search(understanding.question):
        return None
    word = match.group(0).lower()
    return _measure_question("best", f"What should I judge “{word}” by?", _BEST_CHOICES)


def _measure_question(
    name: str, question: str, choices: Mapping[str, str]
) -> Clarification:
    return Clarification(
        qid=f"measure:{name}",
        question=question,
        options=tuple(choices),
        kind="meaning",
        why="Each one gives a different answer.",
        hints=dict(choices),
        effects={option: f"metric:{option.lower()}" for option in choices},
    )


# ── "Our premium", with no carrier to stand for "our" ───────────────────────

_ABOUT_CARRIERS = re.compile(r"\b(?:carriers?|insurers?|markets?)\b", re.IGNORECASE)


def ask_whose_book(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    if not understanding.mentions_own_carrier or scope.has_kind("carrier"):
        return None
    if _ABOUT_CARRIERS.search(understanding.question):
        return None
    everyone = "All carriers together"
    return Clarification(
        qid="own_carrier",
        question="Which carrier do you mean by “we” or “our”?",
        options=(everyone,),
        kind="carrier",
        column=columns_for(scope.flow, "carrier")[0],
        why='Say "remember my carrier is …" and I won\'t ask again.',
        effects={everyone: "keep:"},
    )


# ── The same word, two kinds of name ────────────────────────────────────────

#: Kinds whose stored names overlap ("Energy" is a product line and an industry).
_OVERLAPPING = ("product", "segment", "industry")
_KIND_SAID = re.compile(r"\b(?:product|line|segment|industr\w+|sector)s?\b", re.I)


def ask_which_kind(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    if _KIND_SAID.search(understanding.question):
        return None
    for f in scope.filters:
        if f.kind not in _OVERLAPPING or f.source != "asked" or len(f.values) != 1:
            continue
        others = list(_same_name_elsewhere(f, scope, lookups))
        if others:
            return _kind_question(f, others)
    return None


def _same_name_elsewhere(
    f: ScopeFilter, scope: ResolvedScope, lookups: Lookups
) -> Iterator[ScopeFilter]:
    for kind in _OVERLAPPING:
        if kind == f.kind or scope.has_kind(kind):
            continue
        for column in columns_for(scope.flow, kind):
            stored = {v.lower(): v for v in lookups.values(scope.flow, column)}
            match = stored.get(f.values[0].lower())
            if match:
                yield replace(f, kind=kind, column=column, values=(match,))
                break


def _kind_question(f: ScopeFilter, others: list[ScopeFilter]) -> Clarification:
    effects = {f"{f.values[0]} as a {kind_label(f.kind).lower()}": "keep:"}
    for other in others:
        label = kind_label(other.kind).lower()
        article = "an" if label[0] in "aeiou" else "a"
        effects[f"{other.values[0]} as {article} {label}"] = (
            f"move:{f.column}|{other.kind}|{other.column}|{other.values[0]}"
        )
    return Clarification(
        qid=f"kind:{f.values[0]}",
        question=f"“{f.values[0]}” is more than one thing in the data. Which do you mean?",
        options=tuple(effects),
        kind="conflict",
        why="They cover different clients, so the figures differ.",
        effects=effects,
    )


# ── A timeframe that could not be read ──────────────────────────────────────


def ask_which_timeframe(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    period, phrase = scope.period, understanding.time_phrase
    if understanding.period_views and not names_dates(phrase):
        return None  # "quarter on quarter" is how to cut the answer, not a timeframe
    if not phrase or period is None or period.source != "default" or not period.years:
        return None
    latest = period.years[-1]
    return Clarification(
        qid="timeframe",
        question=f"Which dates do you mean by “{phrase}”?",
        kind="timeframe",
        why="I can use a month, a quarter, a year or a run of years.",
        options=(period.label, str(latest - 1), f"{latest - 2} to {latest}"),
        effects={
            period.label: f"time:{latest}",
            str(latest - 1): f"time:{latest - 1}",
            f"{latest - 2} to {latest}": f"time:{latest - 2} to {latest}",
        },
    )


# ── Filters that match nothing together ─────────────────────────────────────


def ask_about_empty_scope(
    understanding: Understanding, scope: ResolvedScope, lookups: Lookups
) -> Clarification | None:
    """The names are all real but share no data: say so, and offer what does exist."""
    if not scope.filters or lookups.has_data(scope):
        return None
    effects = dict(_wider_scopes(scope, lookups))
    if not effects:
        return None
    where = ", ".join(" and ".join(f.values) for f in scope.filters)
    when = f" in {scope.period.label}" if scope.period and scope.period.years else ""
    return Clarification(
        qid=f"empty:{where}{when}",
        question=f"There is no data for {where}{when}. What should I show instead?",
        options=tuple(effects),
        kind="conflict",
        why="Every option here does have data.",
        effects=effects,
    )


def _wider_scopes(scope: ResolvedScope, lookups: Lookups) -> Iterator[tuple[str, str]]:
    """One change at a time: drop one filter, or move one year."""
    for f in reversed(scope.filters):
        wider = replace(scope, filters=tuple(g for g in scope.filters if g is not f))
        if wider.filters and lookups.has_data(wider):
            yield _without_label(f, wider), f"drop:{f.column}"
    if scope.period is None or len(scope.period.years) != 1:
        return
    year = scope.period.years[0]
    for other in (year - 1, year + 1):
        moved = replace(scope.period, years=(other,), grain="", first=0, last=0)
        if lookups.has_data(replace(scope, period=moved)):
            yield f"The same for {other}", f"time:{other}"


def _without_label(f: ScopeFilter, wider: ResolvedScope) -> str:
    """What is left when ``f`` goes: "Zurich, Japan (all products)"."""
    rest = ", ".join(" and ".join(g.values) for g in wider.filters)
    plural = {"country": "countries", "industry": "industries"}.get(
        f.kind, f"{kind_label(f.kind).lower()}s"
    )
    return f"{rest} (all {plural})"
