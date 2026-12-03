"""Replies to messages that are not data questions: hello, help, preferences, off-topic.

Picked by ``Understanding.kind`` from the reply table at the bottom, so adding a
kind of message is one function and one dictionary line.
"""

from __future__ import annotations

from collections.abc import Callable

from core.chat_mode.contracts import ChatDeps, ChatRequest, ChatResult, Understanding
from core.chat_mode.preferences import SLOTS
from core.chat_mode.vocabulary import columns_for

_WHAT_I_DO = (
    "I answer questions about Marsh's placed premium and the carrier survey, "
    "in plain English or as a short table."
)
_EXAMPLES = (
    'For example: "Premium for Chubb in Singapore in 2025", '
    '"Top 5 carriers in Hong Kong this year" or "Zurich NPS in Japan".'
)
_PREFERENCE_HINT = (
    'You can also say "remember my market is Singapore" and I will use it '
    "whenever a question doesn't name a market."
)
_ANALYST_HINT = "For charts and deeper analysis, switch to Analyst."


def reply_greeting(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    return ChatResult(status="reply", text=f"Hi! {_WHAT_I_DO} {_EXAMPLES}")


def reply_help(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    return ChatResult(
        status="reply",
        text=f"{_WHAT_I_DO} {_EXAMPLES} {_PREFERENCE_HINT} {_ANALYST_HINT}",
    )


def reply_off_topic(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    return ChatResult(
        status="reply",
        text=f"I can only answer questions about premium and survey data. {_EXAMPLES}",
    )


def save_preference(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    slot, value = understanding.preference_slot, understanding.preference_value
    if slot not in SLOTS or not value:
        return ChatResult(
            status="reply",
            text='I can remember your market, your carrier, or whether you prefer tables. Try "remember my market is Singapore".',
        )
    stored = stored_preference_value(slot, value, deps)
    if not stored:
        return ChatResult(
            status="reply",
            text=f"I couldn't find \"{value}\" in the data, so I didn't save it.",
        )
    deps.prefs.save(request.user_id, slot, stored)
    return ChatResult(
        status="reply",
        text=f'Saved: I will use {stored} as {SLOTS[slot]} when a question doesn\'t say. Say "forget my preferences" to clear it.',
    )


def clear_preferences(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    deps.prefs.clear(request.user_id)
    return ChatResult(status="reply", text="Done: I've cleared your saved preferences.")


def stored_preference_value(slot: str, value: str, deps: ChatDeps) -> str:
    """The exact value to save: a market or carrier is matched to the premium data."""
    if slot == "answer_format":
        return "table" if "table" in value.lower() else "text"
    columns = columns_for("gpr", slot)
    hits = deps.matcher("gpr", columns[0], value) if columns else []
    return hits[0] if hits else ""


REPLIES: dict[str, Callable[[Understanding, ChatRequest, ChatDeps], ChatResult]] = {
    "greeting": reply_greeting,
    "help": reply_help,
    "off_topic": reply_off_topic,
    "set_preference": save_preference,
    "clear_preferences": clear_preferences,
}


def reply_to(
    understanding: Understanding, request: ChatRequest, deps: ChatDeps
) -> ChatResult:
    reply = REPLIES.get(understanding.kind, reply_off_topic)
    return reply(understanding, request, deps)
