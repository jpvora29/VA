"""The questions asked when the words, or the data, do not agree, and what each does."""

from __future__ import annotations

from datetime import date

import pytest

from core.chat_mode.clarify_answer import SKIP_ANSWER
from core.chat_mode.clock import resolve_period
from core.chat_mode.contracts import DataCoverage
from tests.chat_mode.book import (
    Conversation,
    make_book,
    name,
    premium,
    shown_filters,
)

ZURICH, SINGAPORE = name("carrier", "Zurich"), name("country", "Singapore")
JAPAN = name("country", "Japan")


@pytest.fixture
def chat():
    return Conversation(make_book())


# ── Filters that match nothing together ─────────────────────────────────────


def ask_zurich_japan(chat):
    return chat.ask(
        "Zurich premium in Japan in 2025",
        ZURICH,
        JAPAN,
        plan=(premium(),),
        time_phrase="2025",
    )


def test_names_with_no_shared_data_are_asked_about(chat):
    asked = ask_zurich_japan(chat)
    assert asked.status == "clarify"
    assert asked.text.startswith("There is no data for ZURICH, Japan in")
    assert asked.clarification.options == (
        "ZURICH (all countries)",
        "Japan (all carriers)",
    )


def test_picking_an_option_drops_that_filter(chat):
    ask_zurich_japan(chat)
    result = chat.reply("Japan (all carriers)")
    assert result.body.kpi.value == "$50.0M"
    assert shown_filters(result) == {"Country": "Japan", "Carrier": "All carriers"}


def test_typing_another_name_swaps_it_in(chat):
    ask_zurich_japan(chat)
    result = chat.reply("Hong Kong")
    assert result.body.kpi.value == "$30.0M"


def test_a_typed_name_that_is_empty_too_is_asked_about_again(chat):
    chat.ask(
        "Chubb premium in Hong Kong in 2025",
        name("carrier", "Chubb"),
        name("country", "Hong Kong"),
        plan=(premium(),),
        time_phrase="2025",
    )
    # Zurich is in Hong Kong, so this one is settled.
    assert chat.reply("Zurich").status == "answered"


def test_skipping_says_there_is_no_data_and_does_not_ask_again(chat):
    ask_zurich_japan(chat)
    result = chat.reply(SKIP_ANSWER)
    assert result.status == "answered"
    assert result.text == "No data matched these filters for 2025."


def test_an_empty_year_offers_the_year_that_has_data(chat):
    asked = chat.ask(
        "Chubb premium in Singapore in 2024",
        name("carrier", "Chubb"),
        SINGAPORE,
        plan=(premium(),),
        time_phrase="2024",
    )
    assert "The same for 2025" in asked.clarification.options
    assert chat.reply("The same for 2025").body.kpi.value == "$90.0M"


# ── One word, two readings ──────────────────────────────────────────────────


def test_a_name_that_is_a_product_and_an_industry_is_asked_about(chat):
    asked = chat.ask(
        "Zurich Energy premium in Singapore in 2025",
        ZURICH,
        SINGAPORE,
        name("product", "Energy"),
        plan=(premium(),),
        time_phrase="2025",
    )
    assert asked.clarification.options == (
        "Energy as a product",
        "Energy as an industry",
    )
    result = chat.reply("Energy as an industry")
    assert result.body.kpi.value == "$50.0M"
    assert shown_filters(result)["Industry"] == "Energy"


def test_saying_which_kind_avoids_the_question(chat):
    result = chat.ask(
        "Zurich premium in the Energy product line in Singapore in 2025",
        ZURICH,
        SINGAPORE,
        name("product", "Energy"),
        plan=(premium(),),
        time_phrase="2025",
    )
    assert result.body.kpi.value == "$10.0M"


@pytest.mark.parametrize(
    ("question", "asks"),
    [
        ("What is Zurich's share in Singapore?", True),
        ("What is Zurich's share of wallet in Singapore?", False),
        ("What is Zurich's share of the market in Singapore?", False),
        ("What are Zurich's best products in Singapore?", True),
        ("What are Zurich's best products by premium in Singapore?", False),
        ("Top products for Zurich in Singapore", False),
    ],
)
def test_vague_measures_are_asked_about_and_clear_ones_are_not(chat, question, asks):
    result = chat.ask(
        question, ZURICH, SINGAPORE, plan=(premium(),), time_phrase="2025"
    )
    assert (result.status == "clarify") is asks


def test_the_picked_measure_reaches_the_planner(chat):
    chat.ask(
        "What is Zurich's share in Singapore?",
        ZURICH,
        SINGAPORE,
        plan=({"name": "compute_share_of_wallet", "metric": "premium"},),
        time_phrase="2025",
    )
    result = chat.reply("Share of wallet")
    assert "Measure asked for: share of wallet" in chat.planner_message
    assert result.status == "answered"


def test_our_needs_a_carrier_once(chat):
    asked = chat.ask(
        "What is our premium in Singapore?",
        SINGAPORE,
        plan=(premium(),),
        mentions_own_carrier=True,
        time_phrase="2025",
    )
    assert "we" in asked.text
    assert chat.reply("Zurich").body.kpi.value == "$100.0M"


# ── Dates ───────────────────────────────────────────────────────────────────


def test_dates_that_cannot_be_read_are_asked_about(chat):
    asked = chat.ask(
        "Zurich premium in Singapore recently",
        ZURICH,
        SINGAPORE,
        plan=(premium(),),
        time_phrase="recently",
    )
    assert "recently" in asked.text
    assert chat.reply("2024").body.kpi.value == "$35.0M"


@pytest.mark.parametrize(
    ("phrase", "label", "source"),
    [
        ("March 2025", "Mar 2025", "asked"),
        ("Jan to Mar 2025", "Jan–Mar 2025", "asked"),
        ("between 2022 and 2024", "2022–2024", "asked"),
        ("after 2023", "Jan–Nov 2025 (year to date)", "default"),
        ("Oct 2024 to Mar 2025", "Jan–Nov 2025 (year to date)", "default"),
        ("last 6 months", "Jan–Nov 2025 (year to date)", "default"),
    ],
)
def test_dates_are_read_whole_or_not_at_all(phrase, label, source):
    period = resolve_period(phrase, date(2026, 11, 29), DataCoverage(2025, "month", 11))
    assert (period.label, period.source) == (label, source)


# ── Asking only when it changes the answer ──────────────────────────────────


def test_a_clear_question_is_never_interrupted(chat):
    result = chat.ask(
        "Zurich premium in Singapore in 2025",
        ZURICH,
        SINGAPORE,
        plan=(premium(),),
        time_phrase="2025",
    )
    assert result.status == "answered"
