"""Ask ICG Chat mode UI: the Chat | Analyst rail tabs and the plain answer card.

The answer card is deliberately small: the answer (a KPI card, a table or plain
text), then a strip that always states the filters and the timeframe it was
computed under. No charts, no evidence panel, no follow-up suggestions.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from dash import dash_table, dcc, html

from ui.components.turn import assistant_header

CHAT, ANALYST = "chat", "analyst"
MODES = ((CHAT, "Chat", "bi-chat-left-text"), (ANALYST, "Analyst", "bi-graph-up-arrow"))

_SOURCE_TAGS = {
    "inherited": "from last question",
    "preference": "saved preference",
    "default": "default",
}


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
            render(message.get("content") or "", body),
            transparency_strip(message.get("transparency")),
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
    kpi = body.get("kpi") or {}
    sign = int(kpi.get("delta_sign") or 0)
    delta_class = {1: "is-up", -1: "is-down"}.get(sign, "is-flat")
    return html.Div(
        [
            html.Div(
                [
                    html.Div(kpi.get("label") or "", className="chat-kpi-label"),
                    html.Div(kpi.get("value") or "—", className="chat-kpi-value"),
                    html.Div(
                        kpi.get("delta"), className=f"chat-kpi-delta {delta_class}"
                    )
                    if kpi.get("delta")
                    else None,
                ],
                className="chat-kpi",
            ),
            dcc.Markdown(text, className="md-block chat-plain-text"),
        ],
        className="chat-plain-body",
    )


def answer_table(text: str, body: Mapping[str, Any]) -> html.Div:
    columns = list(body.get("columns") or [])
    return html.Div(
        [
            dcc.Markdown(text, className="md-block chat-plain-text"),
            dash_table.DataTable(
                columns=[{"name": c, "id": c} for c in columns],
                data=list(body.get("rows") or []),
                sort_action="native",
                page_size=15,
                style_as_list_view=True,
                style_table={"overflowX": "auto"},
                style_cell={
                    "textAlign": "left",
                    "padding": "6px 10px",
                    "fontFamily": "inherit",
                },
                style_header={"fontWeight": "600"},
                css=[
                    {
                        "selector": ".dash-spreadsheet td",
                        "rule": "font-variant-numeric: tabular-nums;",
                    }
                ],
            ),
        ],
        className="chat-plain-body chat-plain-table",
    )


BODY_RENDERERS: dict[str, Callable[[str, Mapping[str, Any]], html.Div]] = {
    "kpi": kpi_card,
    "table": answer_table,
    "text": answer_text,
}


def transparency_strip(transparency: Mapping[str, Any] | None) -> html.Div | None:
    """Filters, measure and timeframe — stated on every answer."""
    if not transparency:
        return None
    chips = [filter_chip(line) for line in transparency.get("filters") or ()]
    return html.Div(
        [
            html.Div(
                [
                    html.Span("Filters", className="chat-scope-key"),
                    html.Div(chips, className="chat-scope-chips"),
                ],
                className="chat-scope-row",
            ),
            html.Div(
                [
                    html.Span("Timeframe", className="chat-scope-key"),
                    html.Span(
                        transparency.get("timeframe") or "", className="chat-scope-time"
                    ),
                ],
                className="chat-scope-row",
            ),
            html.Div(
                [
                    html.Span("Measure", className="chat-scope-key"),
                    html.Span(
                        transparency.get("measure") or "",
                        className="chat-scope-measure",
                    ),
                ],
                className="chat-scope-row",
            ),
            *[
                html.Div(note, className="chat-scope-note")
                for note in transparency.get("notes") or ()
            ],
        ],
        className="chat-scope",
    )


def filter_chip(line: Mapping[str, Any]) -> html.Span:
    tag = _SOURCE_TAGS.get(str(line.get("source") or ""))
    return html.Span(
        [
            html.Span(f"{line.get('label')}: ", className="chat-chip-label"),
            html.Span(str(line.get("value") or ""), className="chat-chip-value"),
            html.Span(tag, className="chat-chip-tag") if tag else None,
        ],
        className=f"chat-chip chat-chip-{line.get('source') or 'asked'}",
    )


def copy_row(text: str) -> html.Div:
    return html.Div(
        dcc.Clipboard(content=text, title="Copy answer", className="chat-plain-copy"),
        className="chat-plain-actions",
    )
