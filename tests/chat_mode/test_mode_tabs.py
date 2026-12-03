"""Ask ICG's Chat | Analyst rail tabs: each mode has its own chats and its own starters."""

import json

import pytest
from dash.development.base_component import Component
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from ui.chat_mode_callbacks import pick_chat_mode, show_chat_mode
from ui.components.chat_mode import ask_icg_pane_class, conversations_in_mode
from ui.components.chatbot import (
    CHAT_STARTER_SUGGESTIONS,
    STARTER_SUGGESTIONS,
    welcome_hero,
)
from ui.components.sidebar import app_sidebar

ROWS = [
    {"id": "c1", "title": "Chubb SG", "mode": "chat"},
    {"id": "a1", "title": "Zurich review", "mode": "analyst"},
    {"id": "old", "title": "Before modes"},
]


def walk(node):
    if isinstance(node, Component):
        yield node
        for child in node._traverse():
            if isinstance(child, Component):
                yield child
    elif isinstance(node, list | tuple):
        for item in node:
            yield from walk(item)


def with_class(node, name: str) -> list[Component]:
    return [
        n for n in walk(node) if name in (getattr(n, "className", "") or "").split()
    ]


def ids(node) -> list:
    return [n.id for n in walk(node) if getattr(n, "id", None) is not None]


# ── the rail ─────────────────────────────────────────────────────────────────


def test_the_tabs_sit_first_in_the_rail_and_hold_the_mode():
    rail = app_sidebar(ROWS, "jash")
    body = with_class(rail, "va-rail-body")[0]
    assert "chat-mode-bar" in body.children[0].className
    named = {i for i in ids(rail) if isinstance(i, str)}
    assert {"chat-mode", "chat-mode-chat", "chat-mode-analyst"} <= named
    [active] = with_class(rail, "is-active")
    assert active.id == "chat-mode-chat"


def test_each_tab_lists_only_its_own_chats():
    assert [r["id"] for r in conversations_in_mode(ROWS, "chat")] == ["c1"]
    assert [r["id"] for r in conversations_in_mode(ROWS, "analyst")] == ["a1", "old"]
    assert [r["id"] for r in conversations_in_mode(ROWS, None)] == ["c1"]


def test_the_rail_opens_on_chat_mode_chats():
    shown = str(app_sidebar(ROWS, "jash"))
    assert "Chubb SG" in shown
    assert "Zurich review" not in shown


# ── the welcome screens ──────────────────────────────────────────────────────


def screen(hero, mode: str):
    [block] = with_class(hero, f"welcome-mode-{mode}")
    return block


def outcomes(block) -> list[str]:
    return [n.children for n in with_class(block, "starter-chip-outcome")]


def test_each_mode_has_its_own_starters():
    hero = welcome_hero("Jash")
    assert outcomes(screen(hero, "chat")) == [
        row[1] for row in CHAT_STARTER_SUGGESTIONS
    ]
    assert outcomes(screen(hero, "analyst")) == [row[1] for row in STARTER_SUGGESTIONS]


def test_both_screens_can_be_mounted_without_an_id_clash():
    all_ids = ids(welcome_hero("Jash", conversations=ROWS))
    keys = [
        json.dumps(i, sort_keys=True) if isinstance(i, dict) else i for i in all_ids
    ]
    assert len(keys) == len(set(keys))


def test_pick_up_where_you_left_off_follows_the_mode():
    hero = welcome_hero("Jash", conversations=ROWS)
    assert "Chubb SG" in str(screen(hero, "chat"))
    assert "Chubb SG" not in str(screen(hero, "analyst"))
    assert "Zurich review" in str(screen(hero, "analyst"))


def test_the_pane_class_shows_one_screen():
    assert ask_icg_pane_class("analyst").endswith("is-mode-analyst")
    assert "va-pane-split" in ask_icg_pane_class(None)
    *_, pane = show_chat_mode("analyst")
    assert pane == ask_icg_pane_class("analyst")


# ── switching tabs ───────────────────────────────────────────────────────────


class _Ctx:
    def __init__(self, triggered_id: str) -> None:
        self.triggered_id = triggered_id


def test_switching_tab_mid_conversation_opens_a_fresh_chat(monkeypatch):
    import ui.chat_mode_callbacks as module

    monkeypatch.setattr(module, "ctx", _Ctx("chat-mode-analyst"))
    mode, store, active = pick_chat_mode(0, 1, "chat", {"messages": [{}]})
    assert (mode, store, active) == ("analyst", {}, None)


# ── storage ──────────────────────────────────────────────────────────────────


@pytest.fixture
def repository(monkeypatch):
    from core.store import conversations as repo
    from core.store.db import metadata

    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    metadata.create_all(engine)
    monkeypatch.setattr(repo, "app_engine", engine)
    yield repo
    engine.dispose()


def chat(mode: str | None) -> dict:
    data = {"messages": [{"type": "HumanMessage", "content": "Premium for Chubb?"}]}
    if mode:
        data["mode"] = mode
    return data


def test_a_saved_chat_keeps_its_mode(repository):
    assert repository.save_conversation(7, "c", chat("chat"))
    assert repository.save_conversation(7, "a", chat(None))
    modes = {row["id"]: row["mode"] for row in repository.list_conversations(7)}
    assert modes == {"c": "chat", "a": "analyst"}


def test_a_chat_saved_before_the_mode_column_is_backfilled(repository):
    with repository.app_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO conversations (id, user_id, title, data, status) "
                "VALUES ('x', 7, 'x', :data, 'answered')"
            ),
            {"data": json.dumps(chat("chat"))},
        )
    [row] = repository.list_conversations(7)
    assert row["mode"] == "chat"
    assert repository.backfill_summaries(7) == 0
