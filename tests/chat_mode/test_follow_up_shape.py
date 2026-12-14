"""A follow-up is answered in the shape of the question it follows."""

from __future__ import annotations

import pytest

from core.chat_mode.contracts import EntityMention, Understanding
from core.chat_mode.follow_up import changes_only_scope
from tests.chat_mode.book import (
    Conversation,
    make_book,
    name,
    premium,
    shown_filters,
)

ZURICH, SINGAPORE = name("carrier", "Zurich"), name("country", "Singapore")
HONG_KONG = name("country", "Hong Kong")


@pytest.fixture
def chat():
    """A conversation that has just listed Zurich's top 3 products in Singapore."""
    talk = Conversation(make_book())
    first = talk.ask(
        "Top 3 products for Zurich in Singapore in 2025",
        ZURICH,
        SINGAPORE,
        plan=(premium(group_by=["Product_Line"], top_n=3),),
        time_phrase="2025",
        wants_list=True,
    )
    assert first.body.shape == "table" and len(first.body.rows) == 3
    return talk


def products(result) -> list[str]:
    return [row["Product"] for row in result.body.rows]


def test_another_market_gets_the_same_top_three(chat):
    result = chat.ask("What about Hong Kong?", HONG_KONG)
    assert products(result) == ["Cyber", "Property", "Marine"]
    assert shown_filters(result)["Country"] == "Hong Kong"
    assert shown_filters(result)["Carrier"] == "ZURICH"
    assert not chat.planner_was_called


def test_the_shape_survives_a_second_follow_up(chat):
    chat.ask("What about Hong Kong?", HONG_KONG)
    result = chat.ask("and Singapore?", SINGAPORE)
    assert products(result) == ["Property", "Marine", "Cyber"]
    assert chat.state["recent"][-1]["asked"]["topic"].startswith("Top 3 products")


def test_another_year_gets_the_same_list(chat):
    result = chat.ask("and 2024?", time_phrase="2024")
    assert products(result) == ["Property"] and result.body.shape == "table"


def test_the_opening_words_count_even_when_the_model_misses_the_follow_up(chat):
    result = chat.ask("What about Hong Kong?", HONG_KONG, is_follow_up=False)
    assert len(result.body.rows) == 3


def test_a_follow_up_with_its_own_ask_is_planned_knowing_the_last_one(chat):
    result = chat.ask(
        "and the growth?", plan=(premium(),), is_follow_up=True, metric="yoy growth"
    )
    assert result.status == "answered"
    assert 'Follow-up to: "Top 3 products for Zurich' in chat.planner_message
    assert "top 3" in chat.planner_message


def test_naming_what_was_listed_is_planned_again(chat):
    result = chat.ask(
        "What about Property?", name("product", "Property"), plan=(premium(),)
    )
    assert chat.planner_was_called and result.body.kpi.value == "$40.0M"


def test_compare_with_keeps_the_carrier_already_there(chat):
    result = chat.ask(
        "compare with Chubb",
        name("carrier", "Chubb"),
        plan=(premium(group_by=["Carrier_Group"]),),
    )
    assert shown_filters(result)["Carrier"] == "ZURICH, CHUBB"
    assert "ZURICH $100.0M" in result.text and "CHUBB $90.0M" in result.text


def test_a_fresh_question_does_not_lean_back(chat):
    result = chat.ask(
        "Total premium in Japan in 2025",
        name("country", "Japan"),
        plan=(premium(),),
        time_phrase="2025",
    )
    assert result.body.kpi.value == "$50.0M"
    assert shown_filters(result)["Carrier"] == "All carriers"


@pytest.mark.parametrize(
    ("question", "names", "only_scope"),
    [
        ("What about Hong Kong?", ["Hong Kong"], True),
        ("ok and how about Zurich's in Hong Kong?", ["Zurich", "Hong Kong"], True),
        ("same for Japan please", ["Japan"], True),
        ("What about the growth in Hong Kong?", ["Hong Kong"], False),
        ("And Hong Kong by segment?", ["Hong Kong"], False),
        ("What about it?", [], False),
    ],
)
def test_only_names_dates_and_filler_count_as_scope(question, names, only_scope):
    understood = Understanding(
        question=question,
        is_follow_up=True,
        entities=tuple(EntityMention("country", n) for n in names),
    )
    assert changes_only_scope(understood) is only_scope
