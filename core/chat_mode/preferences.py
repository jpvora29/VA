"""Saved preferences: what they are called, and how one fills a gap in the scope.

Preferences are explicit only — the user said "remember my market is Singapore".
A preference fills a slot the question left empty and is always shown as such.
It never overrides something the user asked for or a follow-up inherited.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from core.chat_mode.contracts import ResolvedScope, ScopeFilter, Understanding
from core.chat_mode.vocabulary import columns_for

PREFIX = "chat.pref."

#: Slot -> what it means. ``answer_format`` is not a filter: it steers the shape.
SLOTS: dict[str, str] = {
    "country": "your market",
    "carrier": "your carrier",
    "answer_format": "how answers are laid out",
}


def pref_key(slot: str) -> str:
    return f"{PREFIX}{slot}"


def saved_value(prefs: Mapping[str, str], slot: str) -> str:
    return str(prefs.get(pref_key(slot)) or "").strip()


def apply_preferences(
    scope: ResolvedScope,
    prefs: Mapping[str, str],
    understanding: Understanding,
) -> ResolvedScope:
    """Fill a missing market, and the user's own carrier when they say "we"/"my"."""
    added: list[ScopeFilter] = []
    market = saved_value(prefs, "country")
    if market and not scope.has_kind("country") and not scope.has_kind("region"):
        added.extend(_preference_filter(scope.flow, "country", market))
    carrier = saved_value(prefs, "carrier")
    if carrier and understanding.mentions_own_carrier and not scope.has_kind("carrier"):
        added.extend(_preference_filter(scope.flow, "carrier", carrier))
    return replace(scope, filters=(*scope.filters, *added)) if added else scope


def _preference_filter(flow: str, kind: str, value: str) -> tuple[ScopeFilter, ...]:
    columns = columns_for(flow, kind)
    if not columns:
        return ()
    return (
        ScopeFilter(kind=kind, column=columns[0], values=(value,), source="preference"),
    )
