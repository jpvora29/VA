"""Which period tables a question asks for, and the months they cover.

"MoM for the past 3 years" names a view (month on month) and a span (three years). The
span counts back from the latest data, not from today: with data to 2025, the past two
years are 2024 and 2025 whatever the calendar says. Two years when none is named.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from datetime import date

from core.chat_mode.clock import (
    MONTHS,
    count_of,
    read_period_phrase,
    resolve_period,
)
from core.chat_mode.contracts import DataCoverage, ResolvedPeriod, Understanding
from core.chat_mode.period_table import MOM, QOQ, TTM, VIEWS, YOY, YTD, Span

DEFAULT_YEARS = 2

_N = r"(?:\d{1,2}|two|three|four|five|six|seven|eight|nine|ten|twelve)"
_VIEW_WORDS: dict[str, re.Pattern[str]] = {
    QOQ: re.compile(
        r"\bq\W?o\W?q\b|\bquarter[\s-]*(?:on|over|by|to|vs)[\s-]*quarter\b|\bquarterly\b"
        r"|\b(?:by|per|each|every) quarter\b",
        re.I,
    ),
    MOM: re.compile(
        r"\bm\W?o\W?m\b|\bmonth[\s-]*(?:on|over|by|to|vs)[\s-]*month\b|\bmonthly\b"
        r"|\b(?:by|per|each|every) month\b",
        re.I,
    ),
    TTM: re.compile(
        r"\b(?:ttm|ltm|r12m?)\b"
        r"|\b(?:trailing|rolling)[\s-]*(?:12|twelve)?[\s-]*(?:months?)?\b",
        re.I,
    ),
    YTD: re.compile(r"\bytd\b|\byear[\s-]*to[\s-]*date\b", re.I),
    YOY: re.compile(
        r"\by\W?o\W?y\b|\byear[\s-]*(?:on|over|by|vs)[\s-]*year\b|\bannual(?:ly)?\b"
        r"|\byearly\b|\b(?:by|per|each|every) year\b",
        re.I,
    ),
}
#: "YTD premium" and "YoY growth" are one figure; over years, or as an analysis, a table.
_ONE_FIGURE = {YTD, YOY}
_ANALYSIS = re.compile(
    r"\b(?:analys\w*|trend\w*|compar\w*|table|history|years|yrs)\b", re.I
)
#: "Premium for Chubb for the past 3 years", with nothing else asked, is one per year.
_BY_YEAR = re.compile(
    rf"\b(?:last|past|previous)\s+(?:{_N}|couple of|few)\s+(?:years|yrs)\b", re.I
)
_PREMIUM = re.compile(r"\b(?:premiums?|gwp|growth|trends?|analysis)\b", re.I)
_ANY_CUT = re.compile(
    r"\b(?:by|per|across|each|every|which|compar\w*|perform\w*|peers?|products?|lines?)\b",
    re.I,
)
#: Other measures, and lists, keep their own calculations.
_NOT_A_PREMIUM_SERIES = re.compile(
    r"\b(?:share|wallet|rank\w*|top|bottom|clients?|accounts?|insureds?|whitespace|nps|"
    r"survey\w*|scores?|contribut\w*|by carriers?|each carrier|every carrier)\b",
    re.I,
)
_LAST_N = re.compile(
    rf"\b(?:last|past|previous|recent)\s+({_N})\s+(quarter|month)s?\b", re.I
)
#: Dates worth reading out of a whole question. Looser words ("may") are left to the
#: model's time phrase.
_DATES = re.compile(
    rf"\b(?:last|past|previous)\s+(?:{_N}|couple of|few)\s+(?:calendar\s+)?(?:years?|yrs?)\b"
    r"|\bsince\s+20\d{2}\b|\bbetween\s+20\d{2}\s+and\s+20\d{2}\b"
    r"|\b20\d{2}\s*(?:-|–|to|through|until)\s*20\d{2}\b"
    r"|\bq[1-4]\s*'?(?:20)?\d{2}\b|\b(?:this|last) (?:year|quarter)\b|\b20\d{2}\b",
    re.I,
)


_NAMES_DATES = re.compile(
    r"\d|\b(?:before|after|since|until|recent\w*|lately|last|past|previous)\b", re.I
)


def read_views(understanding: Understanding, topic: str) -> tuple[str, ...]:
    """The tables to show, in a fixed order; none when another calculation is asked."""
    if understanding.kind != "data_question" or understanding.flow != "gpr":
        return ()
    if understanding.compares_survey or _NOT_A_PREMIUM_SERIES.search(topic):
        return ()
    asked = tuple(view for view in VIEWS if _VIEW_WORDS[view].search(topic))
    if not asked:
        yearly = _BY_YEAR.search(topic) and _PREMIUM.search(topic)
        return (YOY,) if yearly and not _ANY_CUT.search(topic) else ()
    return asked if _ANALYSIS.search(topic) or set(asked) - _ONE_FIGURE else ()


def names_view(text: str) -> bool:
    return any(pattern.search(text) for pattern in _VIEW_WORDS.values())


def view_period(
    understanding: Understanding,
    inherited: ResolvedPeriod | None,
    day: date,
    coverage: DataCoverage,
    years_in_data: Sequence[int],
) -> ResolvedPeriod:
    """The span asked for, else the one the conversation is on, else two years."""
    last_n = _LAST_N.search(understanding.question)
    if last_n:
        return _counted_back(last_n, coverage)
    for text in (understanding.time_phrase, _dates_in(understanding.question)):
        phrase = without_view_words(text)
        if read_period_phrase(phrase, day) is not None:
            return _within_data(
                resolve_period(phrase, day, coverage), coverage, years_in_data
            )
    if inherited is not None:
        return inherited
    latest = coverage.latest_year
    years = tuple(range(latest - DEFAULT_YEARS + 1, latest + 1))
    period = ResolvedPeriod(
        years=years,
        source="default",
        note="No timeframe was named, so this shows the latest two years in the data.",
    )
    return _within_data(period, coverage, years_in_data)


def without_view_words(text: str) -> str:
    """ "YTD past 2 years" is the past 2 years; "ytd" alone would read as this year."""
    for pattern in _VIEW_WORDS.values():
        text = pattern.sub(" ", text)
    return " ".join(text.split())


def timeframe_only(phrase: str) -> str:
    """The model may hand over "QoQ" as the timeframe. It is not one; "ytd" is."""
    if not names_view(phrase) or _VIEW_WORDS[YTD].search(phrase):
        return phrase
    rest = without_view_words(phrase)
    return rest if names_dates(rest) else ""


def names_dates(phrase: str) -> bool:
    """False for "on a quarterly basis"; true for "since the merger"."""
    return bool(_NAMES_DATES.search(without_view_words(phrase)))


def period_span(period: ResolvedPeriod, coverage: DataCoverage) -> Span:
    """First and last month shown. Several years run in full, up to the latest data."""
    end = latest_month(coverage)
    if period.since:
        year, month = period.since.split("-")
        return Span(int(year) * 12 + int(month) - 1, end)
    first, last = min(period.years) * 12, max(period.years) * 12 + 11
    if len(period.years) == 1 and period.first and period.last:
        size = 3 if period.grain == "quarter" else 1
        start = first
        first = start + (period.first - 1) * size
        last = start + period.last * size - 1
    return Span(first, min(last, end))


def latest_month(coverage: DataCoverage) -> int:
    size = {"quarter": 3, "month": 1}.get(coverage.grain, 12)
    position = coverage.latest_position * size if coverage.latest_position else 12
    return coverage.latest_year * 12 + position - 1


def _dates_in(question: str) -> str:
    found = _DATES.search(without_view_words(question))
    return found.group(0) if found else ""


def _counted_back(match: re.Match[str], coverage: DataCoverage) -> ResolvedPeriod:
    """The last N quarters or months, ending with the latest one in the data."""
    count, end = count_of(match.group(1)), latest_month(coverage)
    if match.group(2).lower() == "quarter":
        first = end - end % 3 - 3 * (count - 1)
    else:
        first = end - count + 1
    return ResolvedPeriod(
        years=tuple(range(first // 12, end // 12 + 1)),
        since=f"{first // 12}-{first % 12 + 1:02d}",
        label=_label(Span(first, end)),
    )


def _within_data(
    period: ResolvedPeriod, coverage: DataCoverage, years_in_data: Sequence[int]
) -> ResolvedPeriod:
    """Years before the data starts are left out, and that is said."""
    kept = tuple(y for y in period.years if not years_in_data or y in years_in_data)
    note = period.note
    if kept and kept != period.years:
        note = (
            f"The data starts in {min(years_in_data)}, so {len(kept)} of the "
            f"{len(period.years)} years asked for can be shown."
        )
    period = replace(period, years=kept or period.years, note=note)
    if len(period.years) == 1 and period.grain:
        return period
    return replace(period, label=_label(period_span(period, coverage)))


def _label(span: Span) -> str:
    def name(month: int) -> str:
        return f"{MONTHS[month % 12]} {month // 12}"

    return f"{name(span.first)} – {name(span.last)}"
