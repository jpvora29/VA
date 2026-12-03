"""Callbacks for the Ask ICG Chat | Analyst rail tabs.

A conversation keeps the mode it started in. Picking the other tab always lands
on that mode's empty welcome screen (a new conversation), like a product
switcher; the rail then lists only that mode's chats.
Opening a saved conversation shows the mode it was held in (conversations saved
before modes existed are Analyst).
"""

from __future__ import annotations

from typing import Any

from dash import Input, Output, State, callback, ctx, no_update

from ui.components.chat_mode import ANALYST, CHAT, ask_icg_pane_class, mode_button_class


def conversation_mode(chat_history: dict[str, Any] | None) -> str:
    return (chat_history or {}).get("mode") or ANALYST


@callback(
    Output("chat-mode", "data"),
    Output("chat-store", "data", allow_duplicate=True),
    Output("active-conversation", "data", allow_duplicate=True),
    Input("chat-mode-chat", "n_clicks"),
    Input("chat-mode-analyst", "n_clicks"),
    State("chat-mode", "data"),
    State("chat-store", "data"),
    prevent_initial_call=True,
)
def pick_chat_mode(
    chat_clicks: int | None,
    analyst_clicks: int | None,
    current: str | None,
    chat_history: dict[str, Any] | None,
) -> tuple[Any, Any, Any]:
    if not (chat_clicks or analyst_clicks):
        return no_update, no_update, no_update
    picked = CHAT if ctx.triggered_id == "chat-mode-chat" else ANALYST
    if picked == (current or CHAT):
        return no_update, no_update, no_update
    if (chat_history or {}).get("messages"):
        return picked, {}, None
    return picked, no_update, no_update


@callback(
    Output("chat-mode", "data", allow_duplicate=True),
    Input("chat-store", "data"),
    State("chat-mode", "data"),
    prevent_initial_call=True,
)
def follow_conversation_mode(
    chat_history: dict[str, Any] | None, current: str | None
) -> Any:
    if not (chat_history or {}).get("messages"):
        return no_update
    mode = conversation_mode(chat_history)
    return mode if mode != current else no_update


@callback(
    Output("chat-mode-chat", "className"),
    Output("chat-mode-analyst", "className"),
    Output("chat-mode-chat", "aria-selected"),
    Output("chat-mode-analyst", "aria-selected"),
    Output("ask-icg-pane", "className"),
    Input("chat-mode", "data"),
)
def show_chat_mode(mode: str | None) -> tuple[str, str, str, str, str]:
    """The tabs' selected state and the pane's mode class.

    The pane class picks the welcome screen in CSS; ``assets/typewriter.js``
    follows the active tab for the composer placeholder.
    """
    mode = mode or CHAT
    return (
        mode_button_class(CHAT, mode),
        mode_button_class(ANALYST, mode),
        "true" if mode == CHAT else "false",
        "true" if mode == ANALYST else "false",
        ask_icg_pane_class(mode),
    )
