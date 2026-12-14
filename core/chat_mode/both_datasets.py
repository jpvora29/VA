"""A question about premium AND the broker survey: "premium vs survey score for Chubb".

Each dataset has its own table, carrier spelling, product names and years, and a Chat
mode turn reads one of them. This runs the fixed set of calculations on both under the
same filters and joins them by name; ``scorecard`` turns the result into an answer. No
model call after the question is read, so no figure can be misquoted.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.agents.common.peer_privacy import redactor_for
from core.chat_mode.contracts import (
    ChatDeps,
    ChatPlan,
    DirectAnswer,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    StepResult,
    Understanding,
)
from core.chat_mode.execute import execute_plan
from core.chat_mode.levels import ScopePart
from core.chat_mode.scorecard import (
    RULE_NOTE,
    ScoreLine,
    scorecard_body,
    scorecard_text,
)
from core.chat_mode.vocabulary import columns_for, kind_label

_SURVEY_WORDS = re.compile(
    r"\b(?:surveys?|scores?|nps|net promoter|ratings?|broker (?:feedback|perception))\b",
    re.IGNORECASE,
)
_PREMIUM_WORDS = re.compile(r"\b(?:premiums?|gwp|revenue)\b", re.IGNORECASE)
_AREA_WORDS = re.compile(
    r"\b(?:areas?|improv\w*|strengths?|weak\w*|consist\w*|constant\w*)\b", re.IGNORECASE
)
_BY_MARKET = re.compile(
    r"\b(?:by|per|across|each|every|which) (?:country|countries|markets?)\b", re.I
)
_HISTORY_YEARS = 3

#: One practice, two names: the survey's and the premium book's.
_SAME_PRODUCT = (frozenset({"finpro", "financial lines", "financial & professional"}),)
#: Without these the survey would answer for someone or somewhere else.
_MUST_MATCH = frozenset({"carrier", "country", "region", "product"})


@dataclass(frozen=True)
class SurveyScope:
    """The same filters in the survey's words, or why they could not be applied."""

    scope: ResolvedScope | None
    notes: tuple[str, ...] = ()


def asks_for_both(question: str) -> bool:
    return bool(_SURVEY_WORDS.search(question) and _PREMIUM_WORDS.search(question))


def read_as_both(understanding: Understanding) -> Understanding:
    """Names are matched to the premium book first, then carried into the survey."""
    asked = understanding.compares_survey or asks_for_both(understanding.question)
    if understanding.kind != "data_question" or not asked:
        return replace(understanding, compares_survey=False)
    entities = tuple(
        replace(e, kind="product") if e.kind == "practice" else e
        for e in understanding.entities
    )
    return replace(
        understanding,
        compares_survey=True,
        flow="gpr",
        metric="premium and survey score",
        entities=entities,
        clarify_question="",
        clarify_options=(),
    )


def compare_datasets(
    question: str, scope: ResolvedScope, deps: ChatDeps
) -> DirectAnswer:
    """``question`` is the one that set the topic: "what about AIG?" keeps its cut."""
    metric, label = survey_measure(question)
    kind = choose_cut(question, scope)
    survey = survey_scope(scope, deps)
    premium, growth = premium_figures(scope, kind, deps)
    scores, peers = survey_figures(survey.scope, kind, metric, deps)
    year = max((y for _name, y in scores), default=0)
    lines, unpaired = join_lines(
        premium, growth, scores, peers, year, same_name(kind, deps)
    )
    areas = ()
    if _AREA_WORDS.search(question):
        areas = area_lines(survey.scope, metric, year, deps)
    notes = [*survey.notes, RULE_NOTE] if scores else [*survey.notes]
    if year:
        notes.insert(0, f"Survey scores are from the {year} survey.")
    if unpaired:
        notes.append(
            f"Surveyed, but with no premium under that name here: {', '.join(unpaired)}."
        )
    if not scores:
        notes.insert(0, "No survey scores were found, so only premium is shown.")
    return DirectAnswer(
        text=scorecard_text(lines, areas, label) if scores else _no_survey(lines),
        body=scorecard_body(lines, kind_label(kind), label),
        notes=tuple(notes),
    )


def _no_survey(lines: Sequence[ScoreLine]) -> str:
    if not lines:
        return "Neither the premium data nor the survey has anything for these filters."
    return "There are no survey scores for these filters, so this is premium only."


def survey_measure(question: str) -> tuple[str, str]:
    """(metric, heading): the average score, unless only NPS was asked for."""
    text = question.lower()
    if re.search(r"\bnps\b|net promoter", text) and "survey score" not in text:
        return "nps", "NPS score"
    return "score", "Survey score"


def choose_cut(question: str, scope: ResolvedScope) -> str:
    """One line per product, unless several carriers or "by market" say otherwise."""
    carriers = [v for f in scope.filters if f.kind == "carrier" for v in f.values]
    if len(carriers) > 1:
        return "carrier"
    return "country" if _BY_MARKET.search(question) else "product"


# ── The survey's version of the scope ───────────────────────────────────────


def survey_scope(scope: ResolvedScope, deps: ChatDeps) -> SurveyScope:
    coverage = deps.coverage("survey")
    if coverage is None:
        return SurveyScope(None)
    filters, notes = [], []
    for f in scope.filters:
        found = in_survey_words(f, deps)
        if found is not None:
            filters.append(found)
            continue
        name = " and ".join(f.values)
        if f.kind in _MUST_MATCH:
            return SurveyScope(None, (f"The survey has nothing for {name}.",))
        notes.append(f"The survey can't be filtered by {name}, so its scores are not.")
    years = survey_years(scope.period, coverage.latest_year)
    period = ResolvedPeriod(years=years, label=f"{years[0]}–{years[-1]}")
    return SurveyScope(
        ResolvedScope(flow="survey", filters=tuple(filters), period=period),
        tuple(notes),
    )


def survey_years(period: ResolvedPeriod | None, latest: int) -> tuple[int, ...]:
    """The year asked for and the two before, so "consistently" can be checked."""
    asked = max(period.years) if period and period.years else latest
    last = min(asked, latest)
    return tuple(range(last - _HISTORY_YEARS + 1, last + 1))


def in_survey_words(f: ScopeFilter, deps: ChatDeps) -> ScopeFilter | None:
    for column in columns_for("survey", f.kind):
        stored = deps.values("survey", column)
        values = [survey_name(v, f, column, stored, deps) for v in f.values]
        if values and all(values):
            return replace(f, column=column, values=tuple(dict.fromkeys(values)))
    return None


def survey_name(
    value: str, f: ScopeFilter, column: str, stored: Sequence[str], deps: ChatDeps
) -> str:
    """ "CHUBB LIMITED" is "Chubb" in the survey: the same word, else the closest match."""
    same = next((s for s in stored if is_same_name(s, value)), "")
    if same:
        return same
    for spelling in (value, f.asked_as):
        hits = deps.matcher("survey", column, spelling) if spelling else []
        if hits:
            return hits[0]
    return ""


def is_same_name(one: str, other: str) -> bool:
    a, b = one.strip().lower(), other.strip().lower()
    return a == b or any(a in names and b in names for names in _SAME_PRODUCT)


def same_name(kind: str, deps: ChatDeps) -> Callable[[str, str], bool]:
    """How a premium name and a survey name are told to be the same thing."""
    if kind == "product":
        return (
            is_same_name  # a near match ("Energy" / "Cyber Energy") is another product
        )
    column = columns_for("survey", kind)[0]
    return lambda premium_name, survey_name_: (
        is_same_name(premium_name, survey_name_)
        or survey_name_ in deps.matcher("survey", column, premium_name)[:1]
    )


# ── The figures ─────────────────────────────────────────────────────────────


def premium_figures(
    scope: ResolvedScope, kind: str, deps: ChatDeps
) -> tuple[dict[str, float], dict[str, float]]:
    column = columns_for("gpr", kind)[0]
    by_name, growth = run_steps(
        scope,
        (
            PlanStep("compute_breakdown", "premium", (column,)),
            PlanStep("compute_yoy", "premium", (column,)),
        ),
        deps,
    )
    yoy = {
        (str(f.dims.get(column)), int(f.dims.get("year") or 0)): f.value
        for f in growth.facts
        if f.value is not None
    }
    latest = max((year for _name, year in yoy), default=0)
    return (
        {str(f.dims.get(column)): f.value for f in by_name.facts},
        {name: value for (name, year), value in yoy.items() if year == latest},
    )


Yearly = dict[tuple[str, int], float]


def survey_figures(
    scope: ResolvedScope | None, kind: str, metric: str, deps: ChatDeps
) -> tuple[Yearly, Yearly]:
    """Scores by name and year, and the peer average beside them for one carrier."""
    if scope is None:
        return {}, {}
    return yearly_scores(scope, columns_for("survey", kind)[0], metric, deps)


def yearly_scores(
    scope: ResolvedScope, column: str, metric: str, deps: ChatDeps
) -> tuple[Yearly, Yearly]:
    cut = (column, "Survey_Year")
    steps = [PlanStep("compute_breakdown", metric, cut)]
    if scope.subject() and column not in columns_for("survey", "carrier"):
        steps.append(PlanStep("compute_peer_average", metric, cut))
    results = run_steps(scope, tuple(steps), deps)
    tables = [
        {
            (str(f.dims.get(column)), int(f.dims["Survey_Year"])): f.value
            for f in result.facts
            if f.value is not None and f.dims.get("Survey_Year")
        }
        for result in results
    ]
    return tables[0], tables[1] if len(tables) > 1 else {}


def area_lines(
    scope: ResolvedScope | None, metric: str, year: int, deps: ChatDeps
) -> tuple[ScoreLine, ...]:
    column = next(
        (c for c in columns_for("survey", "section") if deps.values("survey", c)), ""
    )
    if scope is None or not column:
        return ()
    scores, peers = yearly_scores(scope, column, metric, deps)
    return tuple(
        ScoreLine(name, scores=of(scores, name), peers=of(peers, name), year=year)
        for name in dict.fromkeys(name for name, _year in scores)
    )


def run_steps(
    scope: ResolvedScope, steps: tuple[PlanStep, ...], deps: ChatDeps
) -> tuple[StepResult, ...]:
    return execute_plan(
        ChatPlan(steps=steps),
        (ScopePart(scope),),
        engine=deps.engine,
        matcher=deps.matcher,
        redactor=redactor_for(scope.flow, scope.values_by_column()),
    )


def of(figures: Yearly, name: str) -> dict[int, float]:
    return {year: value for (n, year), value in figures.items() if n == name}


def join_lines(
    premium: dict[str, float],
    growth: dict[str, float],
    scores: Yearly,
    peers: Yearly,
    year: int,
    same: Callable[[str, str], Any],
) -> tuple[list[ScoreLine], list[str]]:
    """One line per premium name with its survey scores, and the survey names left over."""
    surveyed = list(dict.fromkeys(name for name, _year in scores))
    lines = []
    for name, value in premium.items():
        match = next((s for s in surveyed if same(name, s)), "")
        lines.append(
            ScoreLine(
                name=name,
                premium=value,
                growth=growth.get(name),
                scores=of(scores, match),
                peers=of(peers, match),
                year=year,
            )
        )
    unpaired = [s for s in surveyed if not any(same(n, s) for n in premium)]
    return lines, unpaired
