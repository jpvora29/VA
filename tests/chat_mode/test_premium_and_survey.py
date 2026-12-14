"""Premium and survey score in one question: both datasets, one line per product."""

from __future__ import annotations

import pytest

from core.chat_mode.both_datasets import asks_for_both
from core.chat_mode.scorecard import (
    MIXED,
    NO_PREMIUM,
    NO_SCORE,
    STRONG,
    TOO_LITTLE,
    WEAK,
    ScoreLine,
    assess,
    scorecard_text,
)
from tests.chat_mode.book import Conversation, name
from tests.chat_mode.survey_book import make_survey_book

BEST_AND_WORST = (
    "give me premium vs survey score comparison for chubb and highlight best and "
    "worst performing products"
)
WHERE_TO_IMPROVE = (
    "How is the performance, include the premium vs survey score and tell me where "
    "chubb needs to improve an highlight areas where chubb is constantly performing "
    "well and areas where it needs improvements."
)
CHUBB = name("carrier", "chubb")


@pytest.fixture()
def chat():
    return Conversation(make_survey_book())


def by_product(result) -> dict[str, dict[str, str]]:
    return {row["Product"]: dict(row) for row in result.body.rows}


# ── The two questions that failed ───────────────────────────────────────────


def test_best_and_worst_products_use_both_datasets(chat):
    result = chat.ask(BEST_AND_WORST, CHUBB)
    assert result.status == "answered"
    rows = by_product(result)
    assert rows["Property"] == {
        "Product": "Property",
        "Premium": "$100.0M",
        "Premium growth": "+25.0%",
        "Survey score": "8.8",
        "Score change": "+0.6",
        "Vs peers": "+0.9",
        "Years ahead": "3 of 3",
        "Assessment": STRONG,
    }
    assert rows["Cyber"]["Assessment"] == WEAK
    assert "**Best: Property**" in result.text
    assert "**Weakest: Cyber**" in result.text
    assert not chat.planner_was_called


def test_strong_and_weak_areas_name_what_held_up_and_what_to_improve(chat):
    text = chat.ask(WHERE_TO_IMPROVE, CHUBB, metric="performance").text
    assert "in every survey from 2023 to 2025: Property." in text
    assert "Below the peer average in every survey from 2023 to 2025: Cyber." in text
    improve = next(p for p in text.split("\n\n") if p.startswith("**To improve:**"))
    assert "Cyber (premium down 20.0%, score down 0.7 on 2024, 1.8 below" in (improve)
    assert "Marine (premium down 10.0%)" in improve
    assert "Property" not in improve
    assert "highest is Underwriting (7.5), lowest is Claims handling (6.5)" in text


def test_the_model_need_not_flag_it_and_survey_as_the_dataset_still_works(chat):
    result = chat.ask(BEST_AND_WORST, CHUBB, flow="survey", metric="score")
    assert by_product(result)["Property"]["Premium"] == "$100.0M"


def test_products_named_differently_are_joined_and_the_rest_are_said(chat):
    result = chat.ask(BEST_AND_WORST, CHUBB)
    rows = by_product(result)
    assert rows["Financial Lines"]["Survey score"] == "7.4"
    assert rows["Marine"]["Assessment"] == NO_SCORE
    assert any("under that name here: Claims." in n for n in result.transparency.notes)


def test_no_peer_is_named(chat):
    result = chat.ask(WHERE_TO_IMPROVE, CHUBB)
    assert "AIG" not in result.text + str(result.body) + str(result.transparency)


# ── Other shapes ────────────────────────────────────────────────────────────


def test_two_carriers_are_compared_with_each_other(chat):
    result = chat.ask(
        "compare premium and survey score for Chubb and AIG",
        CHUBB,
        name("carrier", "AIG"),
    )
    assert {row["Carrier"] for row in result.body.rows} == {"CHUBB", "AIG"}
    assert "Vs peers" not in result.body.columns


def test_nps_is_used_and_named_when_only_nps_is_asked_for(chat):
    result = chat.ask("premium vs NPS for chubb", CHUBB)
    assert by_product(result)["Property"]["NPS score"] == "7.8"
    assert "survey score" not in result.text


def test_a_follow_up_keeps_both_datasets_and_the_cut(chat):
    chat.ask("premium vs NPS by market for chubb", CHUBB)
    result = chat.ask("what about AIG?", name("carrier", "AIG"), is_follow_up=True)
    assert result.body.columns[0] == "Country"
    assert "NPS score" in result.body.columns


def test_without_a_survey_the_premium_is_shown_and_the_gap_is_said():
    chat = Conversation(make_survey_book(surveyed=False))
    result = chat.ask(BEST_AND_WORST, CHUBB)
    assert "premium only" in result.text
    assert by_product(result)["Property"]["Premium"] == "$100.0M"


@pytest.mark.parametrize(
    ("question", "both"),
    [
        (BEST_AND_WORST, True),
        (WHERE_TO_IMPROVE, True),
        ("GWP against NPS for Zurich", True),
        ("premium for Chubb by product", False),
        ("survey score for Chubb", False),
    ],
)
def test_which_questions_need_both(question, both):
    assert asks_for_both(question) is both


def test_a_premium_only_question_is_not_affected(chat):
    plan = ({"name": "compute_breakdown", "metric": "premium"},)
    result = chat.ask("premium for chubb", CHUBB, plan=plan)
    assert chat.planner_was_called
    assert "survey" not in result.text.lower()


# ── The rule ────────────────────────────────────────────────────────────────


def line(growth=None, now=8.0, before=None, peers=None, premium=1e6) -> ScoreLine:
    scores = {2025: now, 2024: before}
    return ScoreLine(
        name="Cyber",
        premium=premium,
        growth=growth,
        scores={y: s for y, s in scores.items() if s is not None},
        peers={2025: peers} if peers is not None else {},
        year=2025,
    )


@pytest.mark.parametrize(
    ("given", "verdict"),
    [
        (line(growth=5, before=7.5, peers=7), STRONG),
        (line(growth=0.0, before=8.02, peers=8.04), STRONG),  # no visible move
        (line(growth=-5, before=7.5, peers=7), MIXED),
        (line(growth=-5, before=8.5, peers=7), WEAK),
        (line(growth=5), TOO_LITTLE),
        (line(growth=5, now=None), NO_SCORE),
        (line(growth=5, premium=None), NO_PREMIUM),
    ],
)
def test_the_verdict_rule(given, verdict):
    assert assess(given) == verdict


def test_level_survey_areas_are_not_ranked():
    areas = [ScoreLine(n, scores={2025: 7.2}, year=2025) for n in ("Claims", "Service")]
    text = scorecard_text([line(growth=5, peers=7)], areas, "Survey score")
    assert "every area scores about 7.2" in text
