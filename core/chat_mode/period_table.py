"""Quarter, month, trailing 12 months, year to date and year on year, as tables.

Pure functions over one monthly series, so every view agrees with the others. A month is
a whole number (year * 12 + month - 1), which makes "a year earlier" plain subtraction.

A period is only compared with one the data covers in full: an unfinished quarter is not
set against a finished one, and the first year in the data has no year before it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from core.answers.facts import format_value
from core.chat_mode.clock import MONTHS
from core.chat_mode.contracts import AnswerTable

QOQ, MOM, TTM, YTD, YOY = "qoq", "mom", "ttm", "ytd", "yoy"
VIEWS = (QOQ, MOM, TTM, YTD, YOY)


@dataclass(frozen=True)
class MonthlySeries:
    """Premium by month for one name, and the first and last month of the whole data.

    A carrier that first bills in March wrote nothing in January; that is a zero, not a
    gap, so the start belongs to the data and never to the name.
    """

    values: Mapping[int, float]
    start: int
    end: int
    name: str = ""

    def total(self, first: int, last: int) -> float | None:
        """The sum of a span, or None when the data does not cover all of it."""
        if first < self.start or last > self.end:
            return None
        return sum(self.values.get(m, 0.0) for m in range(first, last + 1))


@dataclass(frozen=True)
class Span:
    """The months a table shows: the asked years, or the last N months."""

    first: int
    last: int


@dataclass(frozen=True)
class PeriodRow:
    label: str
    value: float
    before: float | None = None
    year_ago: float | None = None
    partial: bool = False

    @property
    def change(self) -> float | None:
        return percent(self.value, self.before)

    @property
    def yoy(self) -> float | None:
        return percent(self.value, self.year_ago)


@dataclass(frozen=True)
class ViewStyle:
    """How one view reads: its title, its first column, and its step change."""

    title: str
    heading: str
    unit: str
    #: What the step-change columns are called; empty for the yearly views.
    step: str = ""


STYLES: dict[str, ViewStyle] = {
    QOQ: ViewStyle("Quarter on quarter", "Quarter", "quarter", "QoQ"),
    MOM: ViewStyle("Month on month", "Month", "month", "MoM"),
    TTM: ViewStyle("Trailing 12 months", "12 months to", "reading", "3-month"),
    YTD: ViewStyle("Year to date", "Year to date", "year"),
    YOY: ViewStyle("Year on year", "Year", "year"),
}


def percent(value: float, before: float | None) -> float | None:
    return None if not before or before < 0 else (value - before) / before * 100


def month_name(month: int) -> str:
    return f"{MONTHS[month % 12]} {month // 12}"


# ── The rows of each view, newest first ─────────────────────────────────────


def quarter_rows(series: MonthlySeries, span: Span) -> list[PeriodRow]:
    rows = []
    for first in range(span.last - span.last % 3, span.first - 1, -3):
        last = min(first + 2, series.end)
        value = series.total(first, last)
        if value is None:
            continue
        partial = last < first + 2
        label = f"Q{first % 12 // 3 + 1} {first // 12}"
        rows.append(
            PeriodRow(
                label=f"{label} ({_months(first, last)})" if partial else label,
                value=value,
                before=None if partial else series.total(first - 3, first - 1),
                year_ago=series.total(first - 12, last - 12),
                partial=partial,
            )
        )
    return rows


def month_rows(series: MonthlySeries, span: Span) -> list[PeriodRow]:
    return [
        PeriodRow(
            label=month_name(month),
            value=value,
            before=series.total(month - 1, month - 1),
            year_ago=series.total(month - 12, month - 12),
        )
        for month in range(span.last, span.first - 1, -1)
        if (value := series.total(month, month)) is not None
    ]


def trailing_rows(series: MonthlySeries, span: Span) -> list[PeriodRow]:
    """A rolling year every three months, back from the latest month."""
    return [
        PeriodRow(
            label=month_name(month),
            value=value,
            before=series.total(month - 14, month - 3),
            year_ago=series.total(month - 23, month - 12),
        )
        for month in range(span.last, span.first - 1, -3)
        if (value := series.total(month - 11, month)) is not None
    ]


def to_date_rows(series: MonthlySeries, span: Span) -> list[PeriodRow]:
    """Every year cut at the same month, so a part year is never set against a full one."""
    reach = span.last % 12
    rows = []
    for year in range(span.last // 12, span.first // 12 - 1, -1):
        first, last = year * 12, year * 12 + reach
        value = series.total(first, last)
        if value is not None:
            rows.append(
                PeriodRow(
                    label=f"{_months(first, last)} {year}",
                    value=value,
                    year_ago=series.total(first - 12, last - 12),
                )
            )
    return rows


def year_rows(series: MonthlySeries, span: Span) -> list[PeriodRow]:
    """Whole years; an unfinished one is compared with the same months of the last."""
    rows = []
    for year in range(span.last // 12, span.first // 12 - 1, -1):
        first, last = year * 12, min(year * 12 + 11, series.end)
        value = series.total(first, last)
        if value is not None:
            partial = last < year * 12 + 11
            rows.append(
                PeriodRow(
                    label=f"{year} ({_months(first, last)})" if partial else str(year),
                    value=value,
                    year_ago=series.total(first - 12, last - 12),
                )
            )
    return rows


def _months(first: int, last: int) -> str:
    one, other = MONTHS[first % 12], MONTHS[last % 12]
    return one if one == other else f"{one}–{other}"


ROWS: dict[str, Callable[[MonthlySeries, Span], list[PeriodRow]]] = {
    QOQ: quarter_rows,
    MOM: month_rows,
    TTM: trailing_rows,
    YTD: to_date_rows,
    YOY: year_rows,
}


def rows_for(view: str, series: MonthlySeries, span: Span) -> list[PeriodRow]:
    """The rows of one view, without the empty ones from before the name's first."""
    rows = ROWS[view](series, span)
    while rows and not rows[-1].value:
        rows.pop()
    return rows


# ── The table ───────────────────────────────────────────────────────────────


def period_table(
    view: str, all_series: Sequence[MonthlySeries], span: Span, group_heading: str = ""
) -> AnswerTable:
    rows = [
        _cells(view, row, {group_heading: series.name} if group_heading else {})
        for series in all_series
        for row in rows_for(view, series, span)
    ]
    columns = [c for c in rows[0] if any(r[c] != "—" for r in rows)] if rows else []
    return AnswerTable(
        title=STYLES[view].title,
        columns=tuple(columns),
        rows=tuple({c: r[c] for c in columns} for r in rows),
    )


def _cells(view: str, row: PeriodRow, group: dict[str, str]) -> dict[str, str]:
    style = STYLES[view]
    cells = {**group, style.heading: row.label, "Premium": money(row.value)}
    if style.step:
        cells[f"{style.step} change"] = money_move(row.value, row.before)
        cells[f"{style.step} %"] = signed_percent(row.change)
    if view in (TTM, YTD, YOY):
        cells["YoY change"] = money_move(row.value, row.year_ago)
    cells["YoY %"] = signed_percent(row.yoy)
    return cells


def money(value: float) -> str:
    return format_value(value, "currency")


def money_move(value: float, before: float | None) -> str:
    if percent(value, before) is None:
        return "—"
    if not round(value - before, 2):
        return money(0)
    text = money(value - before)
    return text if text.startswith(("-", "−")) else f"+{text}"


def signed_percent(value: float | None) -> str:
    if value is None:
        return "—"
    text = f"{value:+.1f}%"
    return "0.0%" if text in ("+0.0%", "-0.0%") else text


# ── The sentences ───────────────────────────────────────────────────────────


def view_sentence(view: str, all_series: Sequence[MonthlySeries], span: Span) -> str:
    """The latest period, then how the run of them went."""
    style = STYLES[view]
    if len(all_series) > 1:
        return f"**{style.title}:** {_across_names(view, all_series, span)}"
    rows = rows_for(view, all_series[0], span)
    if not rows:
        return f"**{style.title}:** the data does not go back far enough for this."
    said = [_latest(view, rows), _run(view, rows)]
    return f"**{style.title}:** {' '.join(s for s in said if s)}"


def _latest(view: str, rows: Sequence[PeriodRow]) -> str:
    row = rows[0]
    where = f"in the 12 months to {row.label}" if view == TTM else f"in {row.label}"
    moves = []
    if view in (QOQ, MOM) and row.change is not None and len(rows) > 1:
        moves.append(f"{signed_percent(row.change)} on {rows[1].label}")
    if row.yoy is not None:
        same = "the same months" if row.partial else "the same period"
        moves.append(f"{signed_percent(row.yoy)} on {same} a year earlier")
    text = f"premium was {money(row.value)} {where}"
    text = f"{text}, {' and '.join(moves)}." if moves else f"{text}."
    if row.partial:
        text += (
            " That quarter is not finished, so it is not compared with the last one."
        )
    return text


def _run(view: str, rows: Sequence[PeriodRow]) -> str:
    """How often it rose, and the biggest moves."""
    stepped = view in (QOQ, MOM)
    moves = [(r.change if stepped else r.yoy, r.label) for r in rows]
    known = [(m, label) for m, label in moves if m is not None]
    if len(known) < 2:
        return ""
    count = len(known)
    rose = sum(round(m, 1) > 0 for m, _label in known)
    (top, top_at), (low, low_at) = max(known), min(known)
    compared = "" if stepped else " year on year"
    every = "both" if count == 2 else f"all {count}"
    if not rose:
        return f"It did not rise in any of the {count} {STYLES[view].unit}s compared."
    often = every if rose == count else f"{rose} of the {count}"
    return (
        f"It rose{compared} in {often} {STYLES[view].unit}s compared: "
        f"strongest {top_at} ({signed_percent(top)}), "
        f"weakest {low_at} ({signed_percent(low)})."
    )


def _across_names(view: str, all_series: Sequence[MonthlySeries], span: Span) -> str:
    """For several products or markets: who moved most in the latest period."""
    latest = [
        (s.name, rows[0]) for s in all_series if (rows := rows_for(view, s, span))
    ]
    if not latest:
        return "the data does not go back far enough for this."
    stepped = view in (QOQ, MOM) and any(r.change is not None for _n, r in latest)
    moves = [
        (move, name)
        for name, row in latest
        if (move := row.change if stepped else row.yoy) is not None
    ]
    period = latest[0][1].label
    period = f"the 12 months to {period}" if view == TTM else period
    if not moves:
        return f"figures for {period} are below; there is no earlier period to compare."
    (top, best), (low, worst) = max(moves), min(moves)
    against = f"on the {STYLES[view].unit} before" if stepped else "on a year earlier"
    if signed_percent(top) == signed_percent(low):
        who = best if len(moves) == 1 else "each of them"
        return f"in {period}, {who} moved {signed_percent(top)} {against}."
    return (
        f"in {period}, {best} moved most favourably ({signed_percent(top)} {against}) "
        f"and {worst} least ({signed_percent(low)})."
    )
