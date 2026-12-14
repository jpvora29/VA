"""Chat mode end to end: it never answers a different question than the one asked.

Scripted models, real pipeline, real calculations. Each test is a question that used to
get a confident wrong answer, or an answer with a part missing and nothing said.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from core.chat_mode.contracts import ChatRequest
from core.chat_mode.pipeline import answer_chat_question
from tests.chat_mode.fakes import fixture_deps, understanding

ROWS = [
    # carrier, product line, business line, year, premium
    ("Zurich", "Property", "Commercial Property", 2024, 30e6),
    ("Zurich", "Property", "Commercial Property", 2025, 40e6),
    ("Zurich", "Financial Lines", "D&O", 2024, 25e6),
    ("Zurich", "Financial Lines", "D&O", 2025, 20e6),
    ("Zurich", "Financial Lines", "Crime", 2025, 5e6),
    ("Chubb", "Property", "Commercial Property", 2024, 80e6),
    ("Chubb", "Property", "Commercial Property", 2025, 90e6),
]


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE GPR (Carrier_Group TEXT, Country TEXT, Product_Line TEXT, "
                "Business_Line TEXT, Year INTEGER, Premium REAL, Billing_Date TEXT)"
            )
        )
        for carrier, product, line, year, premium in ROWS:
            conn.execute(
                text("INSERT INTO GPR VALUES (:c, 'Singapore', :p, :l, :y, :m, :d)"),
                {
                    "c": carrier,
                    "p": product,
                    "l": line,
                    "y": year,
                    "m": premium,
                    "d": f"{year}-12-15",
                },
            )
    return eng


def name(kind: str, value: str) -> dict[str, str]:
    return {"kind": kind, "text": value}


def premium(**args) -> dict:
    return {"name": "compute_breakdown", "metric": "premium", **args}


def ask(engine, question, *steps, names=(), writes=("",), **read):
    read = understanding(
        entities=[name("carrier", "Zurich"), name("country", "Singapore"), *names],
        time_phrase="2025",
        **read,
    )
    deps = fixture_deps(engine, understand=[read], plans=[steps], writes=writes)
    return answer_chat_question(ChatRequest(question), deps)


def pills(result) -> dict[str, str]:
    return {line.label: line.value for line in result.transparency.filters}


# ── Names at different levels ───────────────────────────────────────────────


def test_a_product_and_a_business_line_are_each_answered_not_zero(engine):
    both = (name("product", "Property"), name("product", "D&O"))
    result = ask(engine, "Zurich premium for Property and D&O", premium(), names=both)
    assert "Property $40.0M" in result.text and "D&O $20.0M" in result.text
    assert any("different levels" in note for note in result.transparency.notes)


def test_a_line_inside_a_product_stays_one_figure(engine):
    both = (name("product", "Financial Lines"), name("product", "D&O"))
    result = ask(engine, "Zurich D&O in Financial Lines", premium(), names=both)
    assert result.body.kpi.value == "$20.0M"


# ── Every filter is shown ───────────────────────────────────────────────────


def test_a_filter_the_planner_invented_is_not_applied(engine):
    step = premium(filters={"Product_Line": "Property"})
    result = ask(engine, "What is Zurich's premium in Singapore?", step)
    assert result.body.kpi.value == "$65.0M"


def test_a_filter_only_the_planner_noticed_is_applied_and_shown(engine):
    step = premium(filters={"Product_Line": "Property"})
    result = ask(engine, "What is Zurich's Property premium?", step)
    assert result.body.kpi.value == "$40.0M"
    assert pills(result)["Product"] == "Property"


def test_a_name_the_data_cannot_filter_by_is_mentioned(engine):
    result = ask(
        engine,
        "Zurich premium for Placement",
        premium(),
        names=[name("practice", "Placement")],
    )
    assert any("Placement" in note for note in result.transparency.notes)


# ── Every part is answered or reported ──────────────────────────────────────


def test_a_part_the_data_does_not_hold_is_reported(engine):
    result = ask(engine, "Zurich's premium and loss ratio", premium())
    assert "$65.0M" in result.text and "couldn't answer loss ratio" in result.text


def test_a_part_the_planner_cannot_compute_is_reported_once(engine):
    missing = {"name": "cannot_answer", "part": "loss ratio"}
    result = ask(engine, "Zurich's premium and loss ratio", premium(), missing)
    assert result.text.count("loss ratio") == 1


def test_a_calculation_that_could_not_run_is_reported(engine):
    broken = {"name": "compute_rank", "metric": "premium", "group_by": ["Colour"]}
    result = ask(engine, "Zurich's premium and rank by colour", premium(), broken)
    assert "couldn't answer rank by colour" in result.text


def test_a_question_only_about_missing_data_is_not_answered_with_premium(engine):
    result = ask(engine, "What is Zurich's loss ratio?", premium(), metric="loss ratio")
    assert result.status == "unsupported"
    assert "$" not in result.text and "Analyst" not in result.text


# ── The measure asked for ───────────────────────────────────────────────────


def test_a_rank_question_gets_a_rank_even_when_only_premium_was_planned(engine):
    result = ask(engine, "What rank is Zurich?", premium(), metric="rank")
    assert "#2 of 2" in result.text


def test_a_part_a_rule_computed_is_not_also_reported_missing(engine):
    gave_up = {"name": "cannot_answer", "part": "rank"}
    result = ask(engine, "What rank is Zurich?", premium(), gave_up, metric="rank")
    assert "#2 of 2" in result.text and "couldn't" not in result.text


# ── The wording ─────────────────────────────────────────────────────────────


def test_a_wrong_draft_is_rewritten_with_the_reason(engine):
    wrong, right = "Zurich wrote $65B in 2025.", "Zurich wrote $65M in 2025."
    result = ask(engine, "Zurich premium?", premium(), writes=(wrong, right))
    assert result.text == right


def test_two_wrong_drafts_fall_back_to_named_figures(engine):
    result = ask(
        engine,
        "Zurich and Chubb premium?",
        premium(group_by=["Carrier_Group"]),
        names=[name("carrier", "Chubb")],
        writes=("Zurich wrote $90.0M and Chubb $65.0M in 2025.",),
    )
    assert "Chubb $90.0M" in result.text and "Zurich $65.0M" in result.text
