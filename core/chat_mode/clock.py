"""Today's date, and turning "this quarter" or "2026" into a period the data has.

Two clocks matter and they rarely agree: the calendar ("this quarter" on
29 Nov 2026 is Q4 2026) and the data (loaded, say, to Sep 2025). The resolver
reads the phrase against the calendar first, then fits it to the data. When it
has to move the period it says so in ``note``. It never swaps a period silently.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime

from core.chat_mode.contracts import (
    DataCoverage,
    ResolvedPeriod,
    ResolvedScope,
    Understanding,
)

MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def get_current_datetime(now: datetime | None = None) -> datetime:
    """The current date and time. ``now`` pins it in tests."""
    return now or datetime.now()


def today() -> date:
    return get_current_datetime().date()


# ── What the phrase asks for, on the calendar ───────────────────────────────


@dataclass(frozen=True)
class PeriodAsk:
    """A period read off the user's words, before it is fitted to the data."""

    years: tuple[int, ...]
    first_quarter: int = 0
    last_quarter: int = 0
    to_date: bool = False
    first_month: int = 0
    last_month: int = 0
    #: "The past 3 years": counted back from the latest year in the data.
    trailing: bool = False

    @property
    def monthly(self) -> bool:
        return self.first_month > 0

    @property
    def quarterly(self) -> bool:
        return self.first_quarter > 0


def quarter_of(day: date) -> int:
    return (day.month - 1) // 3 + 1


def _relative_quarter(text: str, day: date) -> PeriodAsk | None:
    if re.search(r"\b(this|current)\s+quarter\b|\bqtd\b", text):
        q = quarter_of(day)
        return PeriodAsk((day.year,), q, q)
    if re.search(r"\b(last|previous|prior)\s+quarter\b", text):
        q = quarter_of(day) - 1
        year = day.year if q else day.year - 1
        q = q or 4
        return PeriodAsk((year,), q, q)
    return None


def _explicit_quarter(text: str, day: date) -> PeriodAsk | None:
    match = re.search(
        r"\bq([1-4])\s*(?:fy)?'?\s*(20\d{2}|\d{2})?\b", text
    ) or re.search(r"\b(20\d{2})\s*-?\s*q([1-4])\b", text)
    if not match:
        return None
    groups = match.groups()
    if groups[0] and len(groups[0]) == 4:
        year, q = int(groups[0]), int(groups[1])
    else:
        q = int(groups[0])
        year = _full_year(groups[1]) if groups[1] else day.year
    return PeriodAsk((year,), q, q)


_MONTH_NAME = (
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    r"(?:uary|ruary|ch|il|e|y|ust|t|tember|ober|ember)?\b\.?"
)


def _months(text: str, day: date) -> PeriodAsk | None:
    """One month or a run of them in one year: "March 2025", "Jan to Mar 2025"."""
    match = re.search(
        rf"\b{_MONTH_NAME}(?:\s*(?:20\d{{2}})?\s*(?:-|–|to|through)\s*{_MONTH_NAME})?"
        r"(?:\s+'?(20\d{2}))?",
        text,
    )
    if not match:
        return None
    first = _month_number(match.group(1))
    last = _month_number(match.group(2)) if match.group(2) else first
    year = int(match.group(3)) if match.group(3) else day.year
    return (
        PeriodAsk((year,), first_month=first, last_month=last)
        if first <= last
        else None
    )


def _months_across_years(text: str) -> bool:
    """ "Oct 2024 to Mar 2025": one filter cannot hold it, so it is asked about."""
    dated = re.findall(rf"\b{_MONTH_NAME}\s+(20\d{{2}})", text)
    return len({year for _month, year in dated}) > 1


def _month_number(name: str) -> int:
    return [m.lower() for m in MONTHS].index(name) + 1


def _since_year(text: str, day: date) -> PeriodAsk | None:
    match = re.search(r"\bsince\s+(20\d{2})\b", text)
    if not match or int(match.group(1)) > day.year:
        return None
    return PeriodAsk(tuple(range(int(match.group(1)), day.year + 1)))


def _half_year(text: str, day: date) -> PeriodAsk | None:
    match = re.search(r"\b(h[12]|first half|second half)\b\s*(20\d{2})?", text)
    if not match:
        return None
    second = match.group(1) in {"h2", "second half"}
    year = int(match.group(2)) if match.group(2) else day.year
    return PeriodAsk((year,), 3 if second else 1, 4 if second else 2)


_COUNT_WORDS: dict[str, int] = {
    "couple of": 2,
    "few": 3,
    **{
        word: number
        for number, word in enumerate(
            "two three four five six seven eight nine ten eleven twelve".split(), 2
        )
    },
}
_LAST_N_YEARS = re.compile(
    rf"\b(?:last|past|previous)\s+(\d{{1,2}}|{'|'.join(_COUNT_WORDS)})\s+"
    r"(?:calendar\s+|full\s+)?(?:years?|yrs?)\b"
)


def count_of(text: str) -> int:
    """ "3", "three" and "couple of" as numbers."""
    word = text.strip().lower()
    return max(1, int(word) if word.isdigit() else _COUNT_WORDS.get(word, 1))


def _last_n_years(text: str, day: date) -> PeriodAsk | None:
    match = _LAST_N_YEARS.search(text)
    if not match:
        return None
    count = min(count_of(match.group(1)), 10)
    return PeriodAsk(tuple(range(day.year - count + 1, day.year + 1)), trailing=True)


def _this_year(text: str, day: date) -> PeriodAsk | None:
    if re.search(r"\b(this|current)\s+year\b|\bytd\b|\byear[\s-]to[\s-]date\b", text):
        return PeriodAsk((day.year,), to_date=True)
    return None


def _last_year(text: str, day: date) -> PeriodAsk | None:
    if re.search(r"\b(last|previous|prior)\s+year\b", text):
        return PeriodAsk((day.year - 1,))
    return None


def _explicit_years(text: str, day: date) -> PeriodAsk | None:
    span = re.search(r"\b(20\d{2})\s*(?:-|–|to|through|until)\s*(20\d{2})\b", text)
    if span:
        start, end = sorted((int(span.group(1)), int(span.group(2))))
        return PeriodAsk(tuple(range(start, end + 1)))
    years = sorted({int(y) for y in re.findall(r"\b(?:fy\s*)?(20\d{2})\b", text)})
    return PeriodAsk(tuple(years)) if years else None


def _between_years(text: str, day: date) -> PeriodAsk | None:
    match = re.search(r"\bbetween\s+(20\d{2})\s+and\s+(20\d{2})\b", text)
    if not match:
        return None
    start, end = sorted((int(match.group(1)), int(match.group(2))))
    return PeriodAsk(tuple(range(start, end + 1)))


def _full_year(two_or_four: str) -> int:
    return int(two_or_four) if len(two_or_four) == 4 else 2000 + int(two_or_four)


#: Tried in order; the first that recognises the phrase wins.
PERIOD_RULES: tuple[Callable[[str, date], PeriodAsk | None], ...] = (
    _relative_quarter,
    _explicit_quarter,
    _months,
    _half_year,
    _since_year,
    _between_years,
    _last_n_years,
    _this_year,
    _last_year,
    _explicit_years,
)


#: Words that change the dates but that no rule reads. "After 2023" is not 2023, so a
#: phrase with one of these is asked about rather than half understood.
_NOT_READ = re.compile(
    r"\b(?:before|after|recent\w*|lately|weeks?|days?)\b|\b(?:last|past)\s+\d+\s+months?\b"
)


def read_period_phrase(phrase: str, day: date) -> PeriodAsk | None:
    text = (phrase or "").strip().lower()
    if not text or _NOT_READ.search(text) or _months_across_years(text):
        return None
    for rule in PERIOD_RULES:
        ask = rule(text, day)
        if ask is not None:
            return ask
    return None


# ── Fitting the ask to the data ─────────────────────────────────────────────


def resolve_period(
    phrase: str,
    day: date,
    coverage: DataCoverage | None,
) -> ResolvedPeriod:
    """The period an answer should cover, with a note when the data forced a change."""
    ask = read_period_phrase(phrase, day)
    if ask is None:
        return default_period(coverage, phrase)
    if coverage is None:
        return _as_period(ask, source="asked")
    fitted, note = fit_to_coverage(ask, coverage)
    period = _as_period(fitted, source="asked", coverage=coverage)
    return _with_note(period, note)


def with_period(
    scope: ResolvedScope,
    understanding: Understanding,
    day: date,
    coverage: DataCoverage | None,
) -> ResolvedScope:
    """The scope with its timeframe set, unless a follow-up already inherited one."""
    if scope.period is not None:
        return scope
    return replace(
        scope, period=resolve_period(understanding.time_phrase, day, coverage)
    )


def default_period(coverage: DataCoverage | None, unread: str = "") -> ResolvedPeriod:
    """No timeframe named: the latest year in the data (to date when partial)."""
    if coverage is None:
        return ResolvedPeriod(years=(), label="All years in the data", source="default")
    ask = PeriodAsk((coverage.latest_year,), to_date=coverage.partial)
    period = _as_period(ask, source="default", coverage=coverage)
    reason = (
        f"I couldn't read “{unread}” as dates" if unread else "No timeframe was named"
    )
    return _with_note(period, f"{reason}, so this uses the latest year in the data.")


def fit_to_coverage(ask: PeriodAsk, coverage: DataCoverage) -> tuple[PeriodAsk, str]:
    """Move an ask that runs past the data back to what the data holds, and say why."""
    latest = coverage.latest_year
    if ask.trailing and ask.years[-1] > latest:
        ask = _back_from_the_data(ask, latest)
    kept = tuple(y for y in ask.years if y <= latest)
    asked_text = describe_ask(ask)
    reached = coverage_label(coverage)
    if not kept and ask.quarterly and latest_quarter_reached(coverage):
        quarter = latest_quarter_reached(coverage)
        return PeriodAsk((latest,), quarter, quarter), (
            f"{asked_text} is not in the data yet. The latest data runs to {reached}, "
            f"so this shows Q{quarter} {latest}."
        )
    if not kept:
        return PeriodAsk((latest,), to_date=coverage.partial), (
            f"{asked_text} is not in the data yet. The latest data runs to {reached}, "
            f"so this shows {latest}."
        )
    if kept != ask.years:
        return PeriodAsk(
            kept
        ), f"The data runs to {reached}, so later years are left out."
    if ask.monthly and kept[-1] == latest and coverage.grain == "month":
        return _fit_months(ask, coverage, asked_text, reached)
    if ask.quarterly and kept[-1] == latest:
        return _fit_quarters(ask, coverage, asked_text, reached)
    return ask, ""


def _back_from_the_data(ask: PeriodAsk, latest: int) -> PeriodAsk:
    """The past 2 years, asked in 2026 of data to 2025, are 2024 and 2025."""
    return replace(ask, years=tuple(range(latest - len(ask.years) + 1, latest + 1)))


def _fit_months(
    ask: PeriodAsk, coverage: DataCoverage, asked_text: str, reached: str
) -> tuple[PeriodAsk, str]:
    latest = coverage.latest_position
    if ask.last_month <= latest:
        return ask, ""
    first = min(ask.first_month, latest)
    fitted = replace(ask, first_month=first, last_month=latest)
    missing = "not all" if ask.first_month <= latest else "not"
    return fitted, (
        f"{asked_text} is {missing} in the data yet. The latest data runs to {reached}, "
        f"so this shows {month_label(fitted)}."
    )


def _fit_quarters(
    ask: PeriodAsk, coverage: DataCoverage, asked_text: str, reached: str
) -> tuple[PeriodAsk, str]:
    reached_q = latest_quarter_reached(coverage)
    if not reached_q or ask.first_quarter <= reached_q:
        last = min(ask.last_quarter, reached_q) if reached_q else ask.last_quarter
        return PeriodAsk(ask.years, ask.first_quarter, last), ""
    fitted = PeriodAsk(ask.years, reached_q, reached_q)
    return fitted, (
        f"{asked_text} is not in the data yet. The latest data runs to {reached}, "
        f"so this shows Q{reached_q} {ask.years[-1]}."
    )


def latest_quarter_reached(coverage: DataCoverage) -> int:
    if coverage.grain == "quarter":
        return coverage.latest_position
    if coverage.grain == "month" and coverage.latest_position:
        return (coverage.latest_position - 1) // 3 + 1
    return 0


def _as_period(
    ask: PeriodAsk,
    *,
    source: str,
    coverage: DataCoverage | None = None,
) -> ResolvedPeriod:
    if ask.quarterly:
        return ResolvedPeriod(
            years=ask.years,
            grain="quarter",
            first=ask.first_quarter,
            last=ask.last_quarter,
            label=quarter_label(ask),
            source=source,
        )
    if ask.monthly:
        return ResolvedPeriod(
            years=ask.years,
            grain="month",
            first=ask.first_month,
            last=ask.last_month,
            label=month_label(ask),
            source=source,
        )
    to_date = _runs_to_date(ask, coverage)
    if to_date and coverage is not None:
        return ResolvedPeriod(
            years=ask.years,
            grain=coverage.grain,
            first=1,
            last=coverage.latest_position,
            label=to_date_label(ask.years[-1], coverage),
            source=source,
        )
    return ResolvedPeriod(years=ask.years, label=years_label(ask.years), source=source)


def _runs_to_date(ask: PeriodAsk, coverage: DataCoverage | None) -> bool:
    """A year that is the data's latest and only partly loaded reads as "to date"."""
    return bool(
        coverage is not None
        and coverage.partial
        and ask.years
        and ask.years[-1] == coverage.latest_year
    )


def _with_note(period: ResolvedPeriod, note: str) -> ResolvedPeriod:
    return replace(period, note=note) if note else period


# ── Labels ──────────────────────────────────────────────────────────────────


def years_label(years: tuple[int, ...]) -> str:
    if not years:
        return "All years in the data"
    if len(years) == 1:
        return str(years[0])
    if list(years) == list(range(years[0], years[-1] + 1)):
        return f"{years[0]}–{years[-1]}"
    return ", ".join(str(y) for y in years[:-1]) + f" and {years[-1]}"


def month_label(ask: PeriodAsk) -> str:
    first, last = MONTHS[ask.first_month - 1], MONTHS[ask.last_month - 1]
    return f"{first if first == last else f'{first}–{last}'} {ask.years[-1]}"


def quarter_label(ask: PeriodAsk) -> str:
    year = ask.years[-1]
    if ask.first_quarter == ask.last_quarter:
        return f"Q{ask.first_quarter} {year}"
    return f"Q{ask.first_quarter}–Q{ask.last_quarter} {year}"


def to_date_label(year: int, coverage: DataCoverage) -> str:
    if coverage.grain == "month":
        span = (
            "Jan"
            if coverage.latest_position == 1
            else f"Jan–{MONTHS[coverage.latest_position - 1]}"
        )
    else:
        span = (
            "Q1" if coverage.latest_position == 1 else f"Q1–Q{coverage.latest_position}"
        )
    return f"{span} {year} (year to date)"


def coverage_label(coverage: DataCoverage) -> str:
    if coverage.grain == "month" and coverage.latest_position:
        return f"{MONTHS[coverage.latest_position - 1]} {coverage.latest_year}"
    if coverage.grain == "quarter" and coverage.latest_position:
        return f"Q{coverage.latest_position} {coverage.latest_year}"
    return str(coverage.latest_year)


def describe_ask(ask: PeriodAsk) -> str:
    if ask.monthly:
        return month_label(ask)
    return quarter_label(ask) if ask.quarterly else years_label(ask.years)
