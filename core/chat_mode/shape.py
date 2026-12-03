"""Choose how an answer is laid out, and build the deterministic part of it.

    one value (or one value plus its growth)   -> KPI card
    a list, a breakdown, or more than 3 rows   -> table
    anything else                              -> plain text

The model never builds the KPI or the table. They come straight from the facts,
so what is shown is what was computed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from core.agents.common.peer_privacy import PeerRedactor
from core.analytics import columns
from core.analytics.tools.rows import column_label as fact_column
from core.analytics.tools.rows import facts_to_rows
from core.chat_mode.contracts import (
    AnswerBody,
    AnswerShape,
    KpiFigure,
    StepResult,
    Understanding,
)
from core.chat_mode.figures import (
    FactLine,
    answer_facts,
    display,
    fact_lines,
    kinds_for,
    measure_label,
)
from core.chat_mode.preferences import saved_value
from core.chat_mode.vocabulary import column_label

_TABLE_ROW_LIMIT = 50
_TEXT_ROW_LIMIT = 3
_DELTA_KINDS = {columns.SIGNED_PERCENT}


def choose_shape(
    results: Sequence[StepResult],
    understanding: Understanding,
    prefs: Mapping[str, str],
    flow: str,
) -> AnswerShape:
    lines = fact_lines(results, flow)
    if not lines:
        return "text"
    rows = facts_to_rows(answer_facts(results))
    if saved_value(prefs, "answer_format") == "table" and len(rows) > 1:
        return "table"
    if kpi_pair(lines) is not None and not understanding.wants_list:
        return "kpi"
    if understanding.wants_list or len(rows) > _TEXT_ROW_LIMIT:
        return "table"
    return "text"


def kpi_pair(lines: Sequence[FactLine]) -> tuple[FactLine, FactLine | None] | None:
    """One figure, or one figure plus one growth figure for the same cut."""
    if len(lines) == 1:
        return lines[0], None
    if len(lines) == 2:
        deltas = [line for line in lines if line.kind in _DELTA_KINDS]
        mains = [line for line in lines if line.kind not in _DELTA_KINDS]
        if len(deltas) == 1 and len(mains) == 1:
            return mains[0], deltas[0]
    return None


# ── Body builders, one per shape ────────────────────────────────────────────


def build_kpi(
    results: Sequence[StepResult], flow: str, redactor: PeerRedactor
) -> AnswerBody:
    pair = kpi_pair(fact_lines(results, flow))
    if pair is None:
        return AnswerBody(shape="text")
    main, delta = pair
    figure = KpiFigure(
        label=main.measure,
        value=main.value,
        delta=f"{delta.value} {delta.measure.split(' %')[0]}".strip() if delta else "",
        delta_sign=_sign(delta.raw) if delta else 0,
    )
    return AnswerBody(shape="kpi", kpi=figure)


def build_table(
    results: Sequence[StepResult], flow: str, redactor: PeerRedactor
) -> AnswerBody:
    facts = answer_facts(results)
    kinds = kinds_for(flow, facts)
    rendered = {fact_column(f): f.rendered for f in facts if f.rendered}
    rows = redactor.rows(facts_to_rows(facts))[:_TABLE_ROW_LIMIT]
    keys = visible_columns(rows)
    headers = tuple(header_for(key, kinds) for key in keys)
    table = tuple(
        {
            header: cell_text(row.get(key), kinds.get(key, ""), rendered.get(key, ""))
            for key, header in zip(keys, headers)
        }
        for row in rows
    )
    return AnswerBody(shape="table", columns=headers, rows=table)


def build_text(
    results: Sequence[StepResult], flow: str, redactor: PeerRedactor
) -> AnswerBody:
    return AnswerBody(shape="text")


SHAPE_BUILDERS: dict[
    str, Callable[[Sequence[StepResult], str, PeerRedactor], AnswerBody]
] = {
    "kpi": build_kpi,
    "table": build_table,
    "text": build_text,
}


# ── Table helpers ───────────────────────────────────────────────────────────


def visible_columns(rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Every column in first-seen order, minus the rank fact's duplicate 'entity'."""
    keys: list[str] = []
    for row in rows:
        keys.extend(k for k in row if k not in keys)
    if "entity" in keys and any(k in keys for k in ("Carrier_Group", "Carrier")):
        keys.remove("entity")
    return tuple(keys)


def header_for(key: str, kinds: Mapping[str, str]) -> str:
    return (
        measure_label(key)
        if key in kinds or key not in _DIMENSION_KEYS
        else column_label(key)
    )


def cell_text(value: Any, kind: str, rendered: str) -> str:
    if kind:
        return display(value, kind, rendered if kind == columns.RANK else "")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "—" if value is None else str(value)


def _sign(value: float | None) -> int:
    if value is None or value == 0:
        return 0
    return 1 if value > 0 else -1


_DIMENSION_KEYS = frozenset(
    {
        "Carrier_Group",
        "Carrier",
        "Country",
        "SurveyCountry",
        "Region",
        "Product_Line",
        "Business_Line",
        "Cover_Line",
        "Client_Segment",
        "SIC_Major_Class",
        "SIC_Minor_Class",
        "SurveyPractice",
        "Year",
        "Survey_Year",
        "year",
        "entity",
        "quarter",
        "month",
        "period",
    }
)
