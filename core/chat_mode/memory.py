"""Layer 6: memory.

Short term lives in the conversation blob (``data["chat_mode"]``): the last few
questions with the scope each resolved to, so a follow-up can inherit it, plus a
clarification waiting for its answer. Long term is the user's explicit saved
preferences, kept in the ``profile`` table.

The chat-state functions are pure. They take the old blob and return a new one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from core.chat_mode.contracts import (
    ChatMemory,
    ChatResult,
    Clarification,
    PreferenceStore,
    RecentTurn,
    ResolvedScope,
    Understanding,
)
from core.chat_mode.preferences import PREFIX, pref_key
from core.chat_mode.serialize import (
    asked_from_dict,
    clarification_from_dict,
    scope_from_dict,
    to_dict,
    understanding_from_dict,
)

RECENT_LIMIT = 5
_ANSWER_CHARS = 300


# ── Long term: saved preferences ────────────────────────────────────────────


class ProfilePreferenceStore:
    """Preferences in the ``profile`` table, under ``chat.pref.*`` keys."""

    def load(self, user_id: Any) -> dict[str, str]:
        from core.memory.semantic import get_profile

        if user_id is None:
            return {}
        return {k: v for k, v in get_profile(user_id).items() if k.startswith(PREFIX)}

    def save(self, user_id: Any, slot: str, value: str) -> None:
        from core.memory.semantic import set_fact

        set_fact(user_id, pref_key(slot), value)

    def clear(self, user_id: Any) -> None:
        from core.memory.semantic import delete_facts

        delete_facts(user_id, prefix=PREFIX)


# ── Short term: the conversation's recent turns ─────────────────────────────


def load_memory(
    chat_state: Mapping[str, Any], prefs: PreferenceStore, user_id: Any
) -> ChatMemory:
    recent = tuple(
        RecentTurn(
            question=str(item.get("question") or ""),
            answer=str(item.get("answer") or ""),
            scope=scope_from_dict(item.get("scope")),
            asked=asked_from_dict(item.get("asked")),
        )
        for item in chat_state.get("recent") or ()
    )
    return ChatMemory(recent=recent, prefs=prefs.load(user_id))


def remember_turn(
    chat_state: Mapping[str, Any], question: str, result: ChatResult
) -> dict[str, Any]:
    """The blob with this answered turn added (and any pending question cleared)."""
    entry = {
        "question": question,
        "answer": result.text[:_ANSWER_CHARS],
        "scope": to_dict(result.scope) if result.status == "answered" else None,
        "asked": to_dict(result.asked) if result.status == "answered" else None,
    }
    recent = [*(chat_state.get("recent") or ()), entry][-RECENT_LIMIT:]
    return {**chat_state, "recent": recent, "pending": None}


def save_pending(
    chat_state: Mapping[str, Any], question: str, result: ChatResult
) -> dict[str, Any]:
    """The blob holding a clarification until the user answers it."""
    pending = {
        "question": question,
        "clarification": to_dict(result.clarification),
        "understanding": to_dict(result.understanding),
        "scope": to_dict(result.scope),
    }
    return {**chat_state, "pending": pending}


def pending_of(
    chat_state: Mapping[str, Any],
) -> tuple[str, Clarification, Understanding, ResolvedScope] | None:
    pending = chat_state.get("pending") or {}
    clarification = clarification_from_dict(pending.get("clarification"))
    understanding = understanding_from_dict(pending.get("understanding"))
    scope = scope_from_dict(pending.get("scope"))
    if clarification is None or understanding is None or scope is None:
        return None
    return str(pending.get("question") or ""), clarification, understanding, scope


def next_chat_state(
    chat_state: Mapping[str, Any], question: str, result: ChatResult
) -> dict[str, Any]:
    """The blob after a turn: a clarification waits, anything else is remembered."""
    if result.status == "clarify":
        return save_pending(chat_state, question, result)
    return remember_turn(chat_state, question, result)
