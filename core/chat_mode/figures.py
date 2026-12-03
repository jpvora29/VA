"""How a computed fact reads: its label and its formatted value.

One place, so the KPI card, the table, the writer's input and the number check
all show "$8.2M" for the same fact, and never "8200000.0" in one spot and
"$8.2M" in another.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from core.analytics import columns
from core.analytics.tools.rows import column_kinds
from core.answers.facts import format_value
from core.chat_mode.contracts import StepResult

#: Facts that help plan (how far the data reaches) but are not an answer.
HELPER_FACTS = frozenset({"latest_year", "latest_quarter", "latest_month"})

_MONEY = {columns.MONEY, columns.MONEY_MILLIONS}
_PERCENT = {columns.PERCENT}
_SIGNED = {columns.SIGNED_PERCENT}
_LABEL_WORDS = {
    "YoY": "YoY growth",
    "Peer Avg": "Peer average",
    "TTM": "Trailing 12 months",
    "NPS": "NPS",
}


@dataclass(frozen=True)
class FactLine:
    """One fact as a reader (and the writer) sees it."""

    measure: str
    value: str
    dims: Mapping[str, Any] = field(default_factory=dict)
    kind: str = ""
    raw: float | None = None


def answer_facts(results: Iterable[StepResult]) -> list[Any]:
    return [f for r in results for f in r.facts if f.name not in HELPER_FACTS]


def kinds_for(flow: str, facts: Sequence[Any]) -> dict[str, str]:
    return column_kinds(flow, facts)


def display(value: Any, kind: str, rendered: str = "") -> str:
    """A number in the business's format, by the kind of column it sits in."""
    if value is None:
        return "—"
    if kind == columns.RANK:
        return rendered or f"#{int(value)}"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if kind in _MONEY:
        return format_value(number, "currency")
    if kind in _SIGNED:
        text = format_value(number, "percent")
        return text if text.startswith("-") else f"+{text}"
    if kind in _PERCENT:
        return format_value(number, "percent")
    if kind in {columns.COUNT, columns.SIGNED_COUNT}:
        return f"{int(round(number)):,}"
    return format_value(number, "number")


def measure_label(column: str) -> str:
    """'YoY_%' -> 'YoY growth %', 'Peer_Avg_Premium' -> 'Peer average Premium'."""
    text = column.replace("_%", " %").replace("_", " ").strip()
    for short, long in _LABEL_WORDS.items():
        if text.startswith(short):
            return long + text[len(short) :]
    return text


def fact_lines(results: Iterable[StepResult], flow: str) -> list[FactLine]:
    """Every answer fact, labelled and formatted, with peer names already hidden."""
    lines: list[FactLine] = []
    for result in results:
        facts = [f for f in result.facts if f.name not in HELPER_FACTS]
        kinds = kinds_for(flow, facts)
        digest = [d for d in result.digest if d.get("name") not in HELPER_FACTS]
        for item in digest:
            column = str(item.get("column") or item.get("name") or "")
            kind = kinds.get(column, "")
            lines.append(
                FactLine(
                    measure=measure_label(column),
                    value=display(
                        item.get("value"), kind, str(item.get("rendered") or "")
                    ),
                    dims=dict(item.get("dims") or {}),
                    kind=kind,
                    raw=_number(item.get("value")),
                )
            )
    return lines


def _number(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
