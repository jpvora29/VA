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
_FIGURE = re.compile(r"^(?:[+\-−]?[$€£¥]?[\d.,]+\s?[%KMB]?|#\d+(?: of \d+)?|—)$")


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
            html.Div(kpi.get("value") or "—", className="chat-kpi-value"),
            delta,
        ],
        className="chat-kpi is-main" if main else "chat-kpi",
    )


def answer_table(text: str, body: Mapping[str, Any]) -> html.Div:
    columns = list(body.get("columns") or [])
    rows = list(body.get("rows") or [])
    ranked = bool(body.get("ranked"))
    return html.Div(
        [
            dcc.Markdown(text, className="md-block chat-plain-text"),
            html.Div(
                html.Table(
                    [
                        table_head(columns, rows, ranked),
                        html.Tbody(
                            [
                                table_row(row, columns, index, ranked)
                                for index, row in enumerate(rows, start=1)
                            ]
                        ),
                    ],
                    className="chat-table",
                ),
                className="chat-table-wrap",
            ),
            html.Div(
                f"{len(rows)} row{'s' if len(rows) != 1 else ''}",
                className="chat-table-foot",
            )
            if len(rows) > 8
            else None,
        ],
        className="chat-plain-body chat-plain-table",
    )


def table_head(
    columns: Sequence[str], rows: Sequence[Mapping[str, Any]], ranked: bool
) -> html.Thead:
    cells = [html.Th("#", className="chat-th-rank")] if ranked else []
    cells += [
        html.Th(
            column, className="chat-th-num" if is_figure_column(column, rows) else ""
        )
        for column in columns
    ]
    return html.Thead(html.Tr(cells))


def is_figure_column(column: str, rows: Sequence[Mapping[str, Any]]) -> bool:
    """A column of figures, so its header lines up right with them."""
    values = [str(row.get(column, "—")).strip() for row in rows]
    return bool(values) and all(_FIGURE.match(v) for v in values)


def table_row(
    row: Mapping[str, Any], columns: Sequence[str], index: int, ranked: bool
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
    cells += [table_cell(str(row.get(column, "—"))) for column in columns]
    return html.Tr(cells)


def table_cell(value: str) -> html.Td:
    if not _FIGURE.match(value.strip()):
        return html.Td(value, className="chat-td-name")
    sign = "is-up" if value.startswith("+") else ""
    if value.startswith(("-", "−")) and value.rstrip().endswith("%"):
        sign = "is-down"
    return html.Td(value, className=f"chat-td-num {sign}".strip())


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
