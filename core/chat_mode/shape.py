"""Choose how an answer is laid out, and build the deterministic part of it.

    one value (or one value plus its growth)   -> KPI card
    a few headline figures (premium, growth,
    rank) for the same scope                   -> KPI card with side figures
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
_KPI_LIMIT = 4
_DELTA_KINDS = {columns.SIGNED_PERCENT}
#: Dims a headline figure carries without being a slice: its year, and the
#: carrier a rank is for.
_SCOPE_DIMS = frozenset({"year", "through", "grain", "entity"})
_HELPER_DIMS = frozenset({"through", "grain"})
#: Context columns that are noise when every row says the same thing: the period,
#: and the one carrier a per-product rank is for (the filter pills name both).
_CONSTANT_DIMS = frozenset(
    {"year", "Year", "Survey_Year", "quarter", "month", "period", "entity"}
)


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
    if kpi_set(lines) is not None and not understanding.wants_list:
        return "kpi"
    if understanding.wants_list or len(rows) > _TEXT_ROW_LIMIT:
        return "table"
    return "text"


def kpi_set(
    lines: Sequence[FactLine],
) -> tuple[FactLine, FactLine | None, tuple[FactLine, ...]] | None:
    """The main figure, its growth, and up to two more headline figures.

    One line is always a KPI. Two to four lines are a KPI set only when each is a
    single headline figure for the whole scope (no product or market cut) and no
    measure repeats: "How is AIG doing?" is premium + growth + rank.
    """
    if len(lines) == 1:
        return lines[0], None, ()
    if not 2 <= len(lines) <= _KPI_LIMIT or any(is_cut(line) for line in lines):
        return None
    if len({line.measure for line in lines}) != len(lines):
        return None
    deltas = [line for line in lines if line.kind in _DELTA_KINDS]
    mains = [line for line in lines if line.kind not in _DELTA_KINDS]
    if not mains or len(deltas) > 1:
        return None
    return mains[0], (deltas[0] if deltas else None), tuple(mains[1:])


def is_cut(line: FactLine) -> bool:
    """True when the fact belongs to one slice (a product, a market), not the scope."""
    return any(key not in _SCOPE_DIMS for key in line.dims)


# ── Body builders, one per shape ────────────────────────────────────────────


def build_kpi(
    results: Sequence[StepResult], flow: str, redactor: PeerRedactor
) -> AnswerBody:
    figures = kpi_set(fact_lines(results, flow))
    if figures is None:
        return AnswerBody(shape="text")
    main, delta, more = figures
    figure = KpiFigure(
        label=main.measure,
        value=main.value,
        delta=f"{delta.value} {delta.measure.split(' %')[0]}".strip() if delta else "",
        delta_sign=_sign(delta.raw) if delta else 0,
    )
    side = tuple(KpiFigure(label=line.measure, value=line.value) for line in more)
    return AnswerBody(shape="kpi", kpi=figure, more=side)


def build_table(
    results: Sequence[StepResult], flow: str, redactor: PeerRedactor
) -> AnswerBody:
    facts = answer_facts(results)
    kinds = kinds_for(flow, facts)
    raw_rows = facts_to_rows(facts)[:_TABLE_ROW_LIMIT]
    rendered = [rendered_cells(row, facts) for row in raw_rows]
    rows = redactor.rows(raw_rows)
    keys = without_constant_context(visible_columns(rows), rows)
    headers = tuple(header_for(key, kinds) for key in keys)
    table = tuple(
        {
            header: cell_text(row.get(key), kinds.get(key, ""), texts.get(key, ""))
            for key, header in zip(keys, headers)
        }
        for row, texts in zip(rows, rendered)
    )
    ranked = any(r.step.options.get("top_n") for r in results if r.facts)
    return AnswerBody(shape="table", columns=headers, rows=table, ranked=ranked)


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


def without_constant_context(
    keys: tuple[str, ...], rows: Sequence[Mapping[str, Any]]
) -> tuple[str, ...]:
    """Drop period columns that say the same thing on every row.

    The timeframe strip already names the year; "Year 2025" on each of ten rows,
    or the to-date tool's "through" and "grain" helpers, is noise.
    """
    if len(rows) < 2:
        return tuple(k for k in keys if k not in _HELPER_DIMS)
    return tuple(
        k
        for k in keys
        if k not in _HELPER_DIMS
        and not (k in _CONSTANT_DIMS and len({str(r.get(k)) for r in rows}) == 1)
    )


def rendered_cells(row: Mapping[str, Any], facts: Sequence[Any]) -> dict[str, str]:
    """Each figure's own rendering for THIS row ("#3 of 9" differs row to row).

    A fact belongs to the row when every dim it carries that the row also has
    agrees, which is how ``facts_to_rows`` folded it there.
    """
    texts: dict[str, str] = {}
    for fact in facts:
        if not fact.rendered:
            continue
        dims = dict(fact.dims or {})
        if all(str(row.get(k)) == str(v) for k, v in dims.items() if k in row):
            texts[fact_column(fact)] = fact.rendered
    return texts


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
        "CLIENT_NAME",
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
