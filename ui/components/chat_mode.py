"""Ask ICG Chat mode UI: the Chat | Analyst rail tabs and the plain answer card.

The answer card is deliberately small: a row of pills stating the filters, the
timeframe and the measure it was computed under, then the answer (KPI tiles, a
table or plain text). No charts, no evidence panel, no follow-up suggestions.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from dash import dcc, html

from ui.components.turn import assistant_header

CHAT, ANALYST = "chat", "analyst"
MODES = ((CHAT, "Chat", "bi-chat-left-text"), (ANALYST, "Analyst", "bi-graph-up-arrow"))

_SOURCE_TAGS = {
    "inherited": "from last question",
    "preference": "saved preference",
    "default": "default",
}

#: The icon on a filter pill, by the filter's label.
_FILTER_ICONS = {
    "Carrier": "bi-building",
    "Country": "bi-geo-alt",
    "Region": "bi-globe2",
    "Product": "bi-box-seam",
    "Segment": "bi-people",
    "Industry": "bi-briefcase",
    "Practice": "bi-diagram-3",
    "Section": "bi-list-check",
    "Attribute": "bi-list-check",
}

#: A cell that is a figure ("$5.6M", "+7%", "12,400", "#2 of 12"): right-aligned.
_FIGURE = re.compile(
    r"^(?:[+\-−]?[$€£¥]?[\d.,]+\s?[%KMB]?|#\d+(?: of \d+)?|\d+ of \d+|—)$"
)
#: A change with no unit ("-0.4" on a survey score); money keeps its own colour.
_PLAIN_FALL = re.compile(r"^[-−][\d.,]+%?$")
#: The verdict column's words, and how each reads.
_VERDICTS = {
    "Strong": "is-good",
    "Mixed": "is-mixed",
    "Needs improvement": "is-weak",
}
_RANK = re.compile(r"^#(\d+)(?: of (\d+))?$")
_MONEY = re.compile(r"^([\-−])?[$€£¥]([\d.,]+)\s?([KMB]?)$", re.IGNORECASE)
_MONEY_SCALE = {"K": 1e3, "M": 1e6, "B": 1e9}


# ── The mode tabs (top of the Ask ICG rail) ────────────────────────────────


def mode_tabs(active: str = CHAT) -> html.Div:
    """Chat | Analyst tabs at the top of the rail; each mode keeps its own chats.

    Holds the ``chat-mode`` store. ``assets/typewriter.js`` reads the active tab
    (``.chat-mode-btn.is-active``) for the composer placeholder.
    """
    return html.Div(
        [
            dcc.Store(id="chat-mode", data=active),
            html.Div(
                [mode_button(mode, label, icon, active) for mode, label, icon in MODES],
                className="chat-mode-tabs",
                role="tablist",
                **{"aria-label": "Ask ICG mode"},
            ),
        ],
        className="chat-mode-bar",
    )


def mode_button(mode: str, label: str, icon: str, active: str) -> html.Button:
    return html.Button(
        [html.I(className=f"bi {icon}"), html.Span(label, className="chat-mode-label")],
        id=f"chat-mode-{mode}",
        n_clicks=0,
        className=mode_button_class(mode, active),
        role="tab",
        title=f"{label}: {mode_hint(mode)}",
        **{"aria-selected": "true" if mode == active else "false"},
    )


def mode_button_class(mode: str, active: str) -> str:
    return "chat-mode-btn is-active" if mode == active else "chat-mode-btn"


def mode_hint(mode: str) -> str:
    if mode == ANALYST:
        return "Full analysis with charts, evidence and drivers"
    return "Straight answers in plain English or a short table"


def conversations_in_mode(
    conversations: Sequence[dict[str, Any]] | None, mode: str | None
) -> list[dict[str, Any]]:
    """The saved chats the rail lists under one mode tab."""
    wanted = mode or CHAT
    return [
        row for row in conversations or () if (row.get("mode") or ANALYST) == wanted
    ]


def ask_icg_pane_class(mode: str | None) -> str:
    """The Ask ICG pane's class; CSS shows the active mode's welcome screen."""
    return f"va-pane-split ask-icg-pane is-mode-{mode or CHAT}"


# ── The plain answer card ───────────────────────────────────────────────────


def plain_answer(message: Mapping[str, Any]) -> html.Div:
    """One Chat mode answer: body by shape, then the filters + timeframe strip."""
    body = message.get("chat_body") or {}
    shape = body.get("shape") or "text"
    render = BODY_RENDERERS.get(shape, answer_text)
    card = html.Div(
        [
            transparency_strip(message.get("transparency")),
            render(message.get("content") or "", body),
            copy_row(message.get("content") or ""),
        ],
        className=f"chat-plain chat-plain-{shape}",
    )
    return html.Div(
        [assistant_header(ts=message.get("ts") or ""), card],
        className="turn turn-assistant",
    )


def answer_text(text: str, body: Mapping[str, Any]) -> html.Div:
    return html.Div(
        dcc.Markdown(text, className="md-block chat-plain-text"),
        className="chat-plain-body",
    )


def kpi_card(text: str, body: Mapping[str, Any]) -> html.Div:
    tiles = [kpi_tile(body.get("kpi") or {}, main=True)]
    tiles += [kpi_tile(figure) for figure in body.get("more") or ()]
    return html.Div(
        [
            html.Div(tiles, className="chat-kpis"),
            dcc.Markdown(text, className="md-block chat-plain-text"),
        ],
        className="chat-plain-body",
    )


def kpi_tile(kpi: Mapping[str, Any], *, main: bool = False) -> html.Div:
    sign = int(kpi.get("delta_sign") or 0)
    delta_class = {1: "is-up", -1: "is-down"}.get(sign, "is-flat")
    arrow = {1: "bi-arrow-up-right", -1: "bi-arrow-down-right"}.get(sign)
    delta = (
        html.Div(
            [html.I(className=f"bi {arrow}") if arrow else None, kpi.get("delta")],
            className=f"chat-kpi-delta {delta_class}",
        )
        if kpi.get("delta")
        else None
    )
    return html.Div(
        [
            html.Div(kpi.get("label") or "", className="chat-kpi-label"),
            html.Div(
                kpi_value(str(kpi.get("value") or "—")), className="chat-kpi-value"
            ),
            delta,
        ],
        className="chat-kpi is-main" if main else "chat-kpi",
    )


def kpi_value(value: str) -> Any:
    """A rank tile reads '#1' large with 'of 3' quiet beside it; other values as-is."""
    match = _RANK.match(value.strip())
    if not match or not match.group(2):
        return value
    return [
        f"#{match.group(1)}",
        html.Span(f"of {match.group(2)}", className="chat-kpi-of"),
    ]


def answer_table(text: str, body: Mapping[str, Any]) -> html.Div:
    """The sentences, then the table; or several titled ones ("QoQ and MoM")."""
    tables = body.get("tables") or []
    drawn = [titled_table(table) for table in tables] or table_parts(body)
    return html.Div(
        [dcc.Markdown(text, className="md-block chat-plain-text"), *drawn],
        className="chat-plain-body chat-plain-table",
    )


def titled_table(table: Mapping[str, Any]) -> html.Div:
    title = html.H4(table.get("title") or "", className="chat-table-title")
    return html.Div([title, *table_parts(table)], className="chat-table-block")


def table_parts(table: Mapping[str, Any]) -> list[Any]:
    columns = list(table.get("columns") or [])
    rows = list(table.get("rows") or [])
    ranked = bool(table.get("ranked"))
    bars = bar_scale(columns, rows)
    return [
        html.Div(
            html.Table(
                [
                    table_head(columns, rows, ranked, bars),
                    html.Tbody(
                        [
                            table_row(row, columns, index, ranked, bars)
                            for index, row in enumerate(rows, start=1)
                        ]
                    ),
                ],
                className="chat-table",
            ),
            className=f"chat-table-wrap {table_size(columns, rows)}".strip(),
        ),
        html.Div(
            f"{len(rows)} row{'s' if len(rows) != 1 else ''}",
            className="chat-table-foot",
        )
        if len(rows) > 8
        else None,
    ]


#: Past these, the table keeps its names in view and scrolls inside its own frame.
_WIDE_FROM_COLUMNS = 6
_LONG_FROM_ROWS = 16


def table_size(columns: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> str:
    wide = "is-wide" if len(columns) >= _WIDE_FROM_COLUMNS else ""
    long = "is-long" if len(rows) >= _LONG_FROM_ROWS else ""
    return " ".join(size for size in (wide, long) if size)


def table_head(
    columns: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    ranked: bool,
    bars: tuple[str, float] | None = None,
) -> html.Thead:
    cells = [html.Th("#", className="chat-th-rank")] if ranked else []
    cells += [
        html.Th(column, className=head_class(column, rows, bars)) for column in columns
    ]
    return html.Thead(html.Tr(cells))


def head_class(
    column: str,
    rows: Sequence[Mapping[str, Any]],
    bars: tuple[str, float] | None,
) -> str:
    if bars and column == bars[0]:
        return "chat-th-num chat-th-bar"
    return "chat-th-num" if is_figure_column(column, rows) else "chat-th-name"


def is_figure_column(column: str, rows: Sequence[Mapping[str, Any]]) -> bool:
    """A column of figures, so its header lines up right with them."""
    values = [str(row.get(column, "—")).strip() for row in rows]
    return bool(values) and all(_FIGURE.match(v) for v in values)


def table_row(
    row: Mapping[str, Any],
    columns: Sequence[str],
    index: int,
    ranked: bool,
    bars: tuple[str, float] | None = None,
) -> html.Tr:
    cells = (
        [
            html.Td(
                html.Span(str(index), className="chat-rank"), className="chat-td-rank"
            )
        ]
        if ranked
        else []
    )
    for column in columns:
        value = str(row.get(column, "—"))
        share = bar_share(value, bars) if bars and column == bars[0] else None
        cells.append(table_cell(value, share))
    return html.Tr(cells)


def table_cell(value: str, share: float | None = None) -> html.Td:
    text = value.strip()
    if text in _VERDICTS:
        pill = html.Span(text, className=f"chat-verdict {_VERDICTS[text]}")
        return html.Td(pill, className="chat-td-name chat-td-verdict")
    if not _FIGURE.match(text):
        return html.Td(value, className="chat-td-name")
    if _RANK.match(text):
        return rank_cell(text)
    sign = "is-up" if value.startswith("+") else ""
    if _PLAIN_FALL.match(text):
        sign = "is-down"
    content: Any = value
    cell = f"chat-td-num {sign}".strip()
    if share is not None:
        cell = f"{cell} chat-td-bar"
        content = html.Div(
            [
                html.Span(
                    html.Span(
                        className="chat-bar-fill", style={"width": f"{share:.0%}"}
                    ),
                    className="chat-bar",
                ),
                html.Span(value, className="chat-bar-value"),
            ],
            className="chat-bar-cell",
        )
    return html.Td(content, className=cell)


def rank_cell(text: str) -> html.Td:
    """'#2 of 12' as a badge: the position bold, the field size quiet."""
    match = _RANK.match(text)
    position, field_size = match.group(1), match.group(2)
    top = " is-top" if position == "1" else ""
    return html.Td(
        html.Span(
            [
                html.Span(f"#{position}", className="chat-rank-pos"),
                html.Span(f"of {field_size}", className="chat-rank-of")
                if field_size
                else None,
            ],
            className=f"chat-rank-pill{top}",
        ),
        className="chat-td-num chat-td-rankcell",
    )


def bar_scale(
    columns: Sequence[str], rows: Sequence[Mapping[str, Any]]
) -> tuple[str, float] | None:
    """The first money column and its largest value, so each row draws a share bar."""
    if len(rows) < 2:
        return None
    for column in columns:
        values = [money_value(str(row.get(column, ""))) for row in rows]
        if all(v is not None and v >= 0 for v in values):
            largest = max(values)
            return (column, largest) if largest > 0 else None
    return None


def bar_share(value: str, bars: tuple[str, float]) -> float | None:
    amount = money_value(value)
    return None if amount is None else min(amount / bars[1], 1.0)


def money_value(text: str) -> float | None:
    """'$5.6M' -> 5_600_000. Only money figures; anything else is None."""
    match = _MONEY.match(text.strip())
    if not match:
        return None
    number = float(match.group(2).replace(",", ""))
    scale = _MONEY_SCALE.get(match.group(3).upper(), 1.0)
    return -number * scale if match.group(1) else number * scale


BODY_RENDERERS: dict[str, Callable[[str, Mapping[str, Any]], html.Div]] = {
    "kpi": kpi_card,
    "table": answer_table,
    "text": answer_text,
}


def transparency_strip(transparency: Mapping[str, Any] | None) -> html.Div | None:
    """Filters, timeframe and measure as one row of pills — stated on every answer."""
    if not transparency:
        return None
    pills = [filter_chip(line) for line in transparency.get("filters") or ()]
    if transparency.get("timeframe"):
        pills.append(
            context_pill("bi-calendar3", "Timeframe", transparency["timeframe"])
        )
    if transparency.get("measure"):
        pills.append(context_pill("bi-bar-chart", "Measure", transparency["measure"]))
    notes = [
        html.Div(
            [html.I(className="bi bi-info-circle"), html.Span(note)],
            className="chat-scope-note",
        )
        for note in transparency.get("notes") or ()
    ]
    return html.Div(
        [html.Div(pills, className="chat-pills"), *notes],
        className="chat-scope",
    )


def filter_chip(line: Mapping[str, Any]) -> html.Span:
    source = str(line.get("source") or "asked")
    label = str(line.get("label") or "")
    tag = _SOURCE_TAGS.get(source)
    return html.Span(
        [
            html.I(className=f"bi {_FILTER_ICONS.get(label, 'bi-funnel')}"),
            html.Span(label, className="chat-chip-label"),
            html.Span(str(line.get("value") or ""), className="chat-chip-value"),
            html.Span(tag, className="chat-chip-tag") if tag else None,
        ],
        className=f"chat-chip chat-chip-{source}",
        title=f"{label}: {line.get('value')}" + (f" ({tag})" if tag else ""),
    )


def context_pill(icon: str, label: str, value: str) -> html.Span:
    return html.Span(
        [
            html.I(className=f"bi {icon}"),
            html.Span(label, className="chat-chip-label"),
            html.Span(value, className="chat-chip-value"),
        ],
        className=f"chat-chip chat-chip-context chat-chip-{label.lower()}",
        title=f"{label}: {value}",
    )


def copy_row(text: str) -> html.Div:
    return html.Div(
        dcc.Clipboard(content=text, title="Copy answer", className="chat-plain-copy"),
        className="chat-plain-actions",
    )
