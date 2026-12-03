"""Saved-conversation persistence.

A conversation is the full ``chat-store`` dict (messages, followups, thread_id…)
serialized as a single JSON blob, keyed by ``id == thread_id``. The sidebar lists
conversations per user; reopening one rehydrates ``chat-store`` and — because the
id is the LangGraph thread_id — the agent's graph memory lines up too.
"""
from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.store.chat_summary import summarize_chat
from core.store.db import app_engine, conversations
from logger import get_logger

logger = get_logger(__name__)

_TITLE_MAX = 60


def _derive_title(chat_history: dict[str, Any]) -> str:
    """Keep saved titles; derive new ones from the first question without an LLM."""
    cached = (chat_history.get("title") or "").strip()
    if cached:
        return cached if len(cached) <= _TITLE_MAX else cached[: _TITLE_MAX - 1] + "…"
    for msg in chat_history.get("messages", []) or []:
        if msg.get("type") == "HumanMessage" and (msg.get("content") or "").strip():
            text = msg["content"].strip().replace("\n", " ")
            return text if len(text) <= _TITLE_MAX else text[: _TITLE_MAX - 1] + "…"
    return "New chat"


def _summary_values(chat_history: dict[str, Any]) -> dict[str, str]:
    """The sidebar columns for one chat (``core.store.chat_summary``)."""
    summary = summarize_chat(chat_history)
    return {
        "client": summary.client,
        "preview": summary.preview,
        "status": summary.status,
        "mode": chat_mode_of(chat_history),
    }


def chat_mode_of(chat_history: dict[str, Any]) -> str:
    """The Ask ICG mode a chat was held in; chats saved before modes are Analyst."""
    return chat_history.get("mode") or "analyst"


def backfill_summaries(user_id: int | str) -> int:
    """Summarise a user's chats saved before the sidebar columns existed.

    Only rows whose ``status`` or ``mode`` is NULL are read, and each is written once, so
    after the first listing this is one empty query. Returns the rows filled.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return 0
    unsummarised = (conversations.c.user_id == uid) & (
        conversations.c.status.is_(None) | conversations.c.mode.is_(None)
    )
    with app_engine.begin() as conn:
        rows = conn.execute(
            select(conversations.c.id, conversations.c.data).where(unsummarised)
        ).all()
        for row in rows:
            try:
                chat = json.loads(row.data or "{}")
            except (TypeError, ValueError):
                chat = {}
            # updated_at is written back to itself: summarising is not activity,
            # and the column's onupdate would move every old chat to "Today".
            conn.execute(
                update(conversations)
                .where(conversations.c.id == row.id)
                .values(**_summary_values(chat), updated_at=conversations.c.updated_at)
            )
    return len(rows)


def list_conversations(user_id: int | str) -> list[dict[str, Any]]:
    """Conversations for a user, newest-updated first.

    ``[{id, title, updated_at, pinned, client, preview, status, mode}]``;
    ``updated_at`` is SQLite's ``CURRENT_TIMESTAMP``, i.e. UTC with no offset.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return []
    backfill_summaries(uid)
    with app_engine.connect() as conn:
        rows = conn.execute(
            select(
                conversations.c.id,
                conversations.c.title,
                conversations.c.updated_at,
                conversations.c.pinned,
                conversations.c.client,
                conversations.c.preview,
                conversations.c.status,
                conversations.c.mode,
            )
            .where(conversations.c.user_id == uid)
            .order_by(conversations.c.updated_at.desc())
        ).all()
    return [
        {
            "id": r.id,
            "title": r.title or "New chat",
            "updated_at": str(r.updated_at),
            "pinned": bool(r.pinned),
            "client": r.client or "",
            "preview": r.preview or "",
            "status": r.status or "",
            "mode": r.mode or "analyst",
        }
        for r in rows
    ]


def toggle_conversation_pin(user_id: int | str, conv_id: str) -> bool:
    """Flip a conversation's pin. Returns True when a row owned by the user changed.

    ``updated_at`` is written back to itself: pinning is not activity, and
    letting the column's ``onupdate`` fire would move the chat to "Today".
    """
    from sqlalchemy import update

    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    stmt = (
        update(conversations)
        .where((conversations.c.id == conv_id) & (conversations.c.user_id == uid))
        .values(pinned=1 - conversations.c.pinned, updated_at=conversations.c.updated_at)
    )
    with app_engine.begin() as conn:
        return conn.execute(stmt).rowcount == 1


def save_conversation(
    user_id: int | str, conv_id: str, chat_history: dict[str, Any]
) -> bool:
    """Upsert the full transcript for ``conv_id`` under ``user_id``.

    No-ops when there is nothing worth saving (no id, no messages) so empty
    "New chat" shells don't clutter the sidebar.
    """
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    if not conv_id or not (chat_history or {}).get("messages"):
        return False

    title = _derive_title(chat_history)
    data = json.dumps(chat_history, default=str)
    summary = _summary_values(chat_history)
    stmt = sqlite_insert(conversations).values(
        id=conv_id, user_id=uid, title=title, data=data, **summary
    )
    # On conflict, refresh title/data/summary/updated_at (SQLite ON CONFLICT upsert).
    stmt = stmt.on_conflict_do_update(
        index_elements=[conversations.c.id],
        set_={"title": title, "data": data, **summary, "updated_at": func.now()},
        where=conversations.c.user_id == uid,
    )
    try:
        with app_engine.begin() as conn:
            result = conn.execute(stmt)
        return result.rowcount == 1
    except Exception:  # pragma: no cover - persistence must never break a turn
        logger.exception("Failed to save conversation %s", conv_id)
        return False


def save_chat_edit(user_id: int | str, conv_id: str, chat: dict, *, recovering: bool = False) -> bool:
    """Update an existing turn only. A stale browser cannot overwrite a newer job.

    The data equality predicate also guards changes between reading and writing;
    deletion is never treated as an instruction to recreate a conversation.
    """
    from sqlalchemy import update
    with app_engine.begin() as conn:
        where = (conversations.c.id == conv_id) & (conversations.c.user_id == int(user_id))
        previous = conn.execute(select(conversations.c.data).where(where)).scalar_one_or_none()
        if previous is None:
            return False
        stored = json.loads(previous)
        if stored.get("_job_id") != chat.get("_job_id") or (stored.get("_running") and not recovering):
            return False
        data = json.dumps(chat, default=str)
        if data == previous:
            # Opening a chat re-publishes the store it was just loaded from;
            # rewriting an identical blob (and bumping updated_at, which also
            # reorders the sidebar) was pure cost on every open.
            return True
        result = conn.execute(update(conversations).where(where & (conversations.c.data == previous)).values(
            data=data, title=_derive_title(chat), **_summary_values(chat), updated_at=func.now()))
        return result.rowcount == 1


def load_conversation(user_id: int | str, conv_id: str) -> Optional[dict[str, Any]]:
    """Return the stored ``chat-store`` dict for a conversation, or ``None``."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return None
    with app_engine.connect() as conn:
        row = conn.execute(
            select(conversations.c.data).where(
                (conversations.c.id == conv_id) & (conversations.c.user_id == uid)
            )
        ).first()
    if row is None:
        return None
    try:
        return json.loads(row.data)
    except (TypeError, ValueError):
        logger.warning("Corrupt conversation blob for %s", conv_id)
        return None


def delete_conversation(user_id: int | str, conv_id: str) -> None:
    """Remove a conversation owned by ``user_id``."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return
    with app_engine.begin() as conn:
        conn.execute(
            delete(conversations).where(
                (conversations.c.id == conv_id) & (conversations.c.user_id == uid)
            )
        )
