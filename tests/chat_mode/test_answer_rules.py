"""Layers 4-5 rules and the answer: policies, query filters, shape, verify, transparency."""

from core.agents.common.peer_privacy import redactor_for
from core.analytics.periods import THROUGH_KEY
from core.analytics.types import AnalyticsFact
from core.chat_mode.contracts import (
    AnswerBody,
    ChatPlan,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    StepResult,
    Understanding,
)
from core.chat_mode.figures import fact_lines
from core.chat_mode.policies import MAX_STEPS, apply_policies
from core.chat_mode.query_filters import query_filters
from core.chat_mode.shape import build_kpi, build_table, choose_shape
from core.chat_mode.transparency import describe_scope
from core.chat_mode.verify import verify_answer

SCOPE = ResolvedScope(
    flow="gpr",
    filters=(
        ScopeFilter("carrier", "Carrier_Group", ("AIG",)),
        ScopeFilter("country", "Country", ("Singapore",)),
    ),
    period=ResolvedPeriod(
        years=(2025,),
        grain="month",
        first=1,
        last=11,
        label="Jan–Nov 2025 (year to date)",
    ),
)
REDACTOR = redactor_for("gpr", SCOPE.values_by_column())


def result(*facts: AnalyticsFact, name: str = "compute_breakdown") -> StepResult:
    from core.analytics.tools.rows import facts_to_rows, public_facts_digest

    return StepResult(
        step=PlanStep(name=name),
        facts=facts,
        rows=tuple(REDACTOR.rows(facts_to_rows(facts))),
        digest=tuple(public_facts_digest(facts, REDACTOR)),
    )


PREMIUM = AnalyticsFact("breakdown", 12_379_900.0, unit="Premium")
GROWTH = AnalyticsFact("yoy", 7.0, unit="%", rendered="+7.0%", dims={"year": 2025})


# ── Policies ────────────────────────────────────────────────────────────────


def test_the_scope_owns_its_columns_and_the_year():
    plan = ChatPlan(
        steps=(
            PlanStep(
                "compute_breakdown",
                filters={"Year": 2019, "country": "Japan", "Product_Line": "Cyber"},
            ),
        )
    )
    step = apply_policies(plan, Understanding(question="q"), SCOPE).steps[0]
    assert dict(step.filters) == {"Product_Line": "Cyber"}


def test_tools_from_another_dataset_are_dropped():
    plan = ChatPlan(steps=(PlanStep("compute_nps"), PlanStep("compute_breakdown")))
    checked = apply_policies(plan, Understanding(question="q"), SCOPE)
    assert [s.name for s in checked.steps] == ["compute_breakdown"]
    assert "compute_nps" in checked.dropped


def test_a_peer_comparison_always_gets_the_peer_average():
    plan = ChatPlan(steps=(PlanStep("compute_breakdown", metric="premium"),))
    checked = apply_policies(
        plan, Understanding(question="vs peers", mentions_peers=True), SCOPE
    )
    assert [s.name for s in checked.steps] == [
        "compute_breakdown",
        "compute_peer_average_total",
    ]


def test_the_plan_is_capped():
    plan = ChatPlan(
        steps=tuple(
            PlanStep("compute_breakdown", group_by=(f"c{i}",)) for i in range(10)
        )
    )
    assert (
        len(apply_policies(plan, Understanding(question="q"), SCOPE).steps) == MAX_STEPS
    )


def test_comparison_tools_get_the_prior_year_and_a_like_for_like_span():
    assert query_filters(SCOPE, "compute_breakdown")["Year"] == 2025
    filters = query_filters(SCOPE, "compute_yoy")
    assert filters["Year"] == [2024, 2025]
    assert (filters[THROUGH_KEY].first, filters[THROUGH_KEY].last) == (1, 11)
    assert filters["Carrier_Group"] == "AIG"


# ── Shape ───────────────────────────────────────────────────────────────────


def test_one_value_is_a_kpi_and_a_value_plus_growth_carries_a_delta():
    assert (
        choose_shape([result(PREMIUM)], Understanding(question="q"), {}, "gpr") == "kpi"
    )
    body = build_kpi(
        [result(PREMIUM), result(GROWTH, name="compute_yoy")], "gpr", REDACTOR
    )
    assert body.kpi.value == "$12.4M"
    assert body.kpi.delta == "+7% YoY growth" and body.kpi.delta_sign == 1


def test_a_list_is_a_table_with_formatted_cells():
    facts = [
        AnalyticsFact("breakdown", v, unit="Premium", dims={"Product_Line": p})
        for p, v in (
            ("Property", 4.0e6),
            ("Casualty", 2.6e6),
            ("Marine", 1.4e6),
            ("Cyber", 0.9e6),
        )
    ]
    assert (
        choose_shape([result(*facts)], Understanding(question="q"), {}, "gpr")
        == "table"
    )
    body = build_table([result(*facts)], "gpr", REDACTOR)
    assert body.columns == ("Product", "Premium")
    assert body.rows[0] == {"Product": "Property", "Premium": "$4.0M"}


def test_a_saved_table_preference_turns_two_rows_into_a_table():
    facts = [
        AnalyticsFact("breakdown", 1e6, unit="Premium", dims={"Product_Line": p})
        for p in ("A", "B")
    ]
    prefs = {"chat.pref.answer_format": "table"}
    assert (
        choose_shape([result(*facts)], Understanding(question="q"), prefs, "gpr")
        == "table"
    )


# ── Verify ──────────────────────────────────────────────────────────────────


def test_figures_from_the_facts_pass_and_invented_ones_fail():
    lines = fact_lines([result(PREMIUM)], "gpr")
    body = AnswerBody(shape="kpi")
    ok = verify_answer(
        "AIG's premium in Singapore in Jan–Nov 2025 was $12.4M.",
        lines,
        SCOPE,
        body,
        REDACTOR,
    )
    assert ok.ok
    bad = verify_answer(
        "AIG's premium was $15.2M, up 9%.", lines, SCOPE, body, REDACTOR
    )
    assert not bad.ok and set(bad.unsupported) == {"15.2"}


def test_peer_names_are_scrubbed_from_the_prose():
    peers = AnalyticsFact(
        "breakdown", 5e6, unit="Premium", dims={"Carrier_Group": "ZURICH GROUP"}
    )
    redactor = redactor_for("gpr", SCOPE.values_by_column())
    redactor.rows([{"Carrier_Group": "ZURICH GROUP"}])
    outcome = verify_answer(
        "ZURICH GROUP wrote $5.0M.",
        fact_lines([result(peers)], "gpr"),
        SCOPE,
        AnswerBody(),
        redactor,
    )
    assert "ZURICH" not in outcome.text


# ── Transparency ────────────────────────────────────────────────────────────


def test_every_filter_and_the_timeframe_are_stated_with_their_source():
    scope = ResolvedScope(
        flow="gpr",
        filters=(ScopeFilter("carrier", "Carrier_Group", ("CHUBB LIMITED",)),),
        period=ResolvedPeriod(
            years=(2025,),
            label="Jan–Nov 2025 (year to date)",
            note="2026 is not in the data yet.",
            source="asked",
        ),
    )
    shown = describe_scope(scope, Understanding(question="q", metric="premium"))
    assert [(f.label, f.value, f.source) for f in shown.filters] == [
        ("Carrier", "CHUBB LIMITED", "asked"),
        ("Country", "All markets", "default"),
    ]
    assert shown.timeframe == "Jan–Nov 2025 (year to date)"
    assert shown.notes == ("2026 is not in the data yet.",)
    assert shown.measure == "Premium · Premium data"
