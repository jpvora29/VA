"""Chat mode answers the questions Analyst does, without the analysis.

Growth, performance, a carrier's rank, top-N lists and a carrier's top clients all
run end to end over the fixture warehouse, with only the model calls scripted:

question -> understanding -> scope -> plan -> POLICIES -> real tools -> shape
"""

import pandas as pd
import pytest
from sqlalchemy import text

from core.analytics import PrimitiveArgs, compute_breakdown, compute_rank
from core.analytics.frames import frame_source
from core.analytics.tools.catalog import tool_schemas
from core.analytics.tools.grounding import RANKED_TOP_N_DEFAULT, ground_call
from core.chat_mode.contracts import (
    ChatPlan,
    ChatRequest,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    Understanding,
)
from core.chat_mode.pipeline import answer_chat_question
from core.chat_mode.policies import apply_policies
from core.chat_mode.query_filters import comparison_years, query_filters
from tests.chat_mode.fakes import fixture_deps, understanding
from tests.e2e.chat_server import fixture_engine

AIG_SG = [{"kind": "carrier", "text": "aig"}, {"kind": "country", "text": "SG"}]
SCOPE = ResolvedScope(
    flow="gpr",
    filters=(
        ScopeFilter(kind="carrier", column="Carrier_Group", values=("AIG",)),
        ScopeFilter(kind="country", column="Country", values=("Singapore",)),
    ),
    period=ResolvedPeriod(years=(2025,), label="2025"),
)


@pytest.fixture(scope="module")
def engine():
    """The chat fixture warehouse plus a client column (16 clients per market)."""
    eng = fixture_engine()
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE GPR ADD COLUMN CLIENT_NAME TEXT"))
        conn.execute(
            text(
                "UPDATE GPR SET CLIENT_NAME = Product_Line || ' Client ' || "
                "substr(Billing_Date, 6, 2)"
            )
        )
    return eng


def ask(engine, question, *, understood, plans):
    deps = fixture_deps(engine, understand=[understood], plans=plans, writes=["x"])
    return answer_chat_question(ChatRequest(question, user_id=7, chat_state={}), deps)


def asked(question, metric="premium"):
    return Understanding(question=question, metric=metric)


# ── Policies: deterministic, whatever the planner picked ──────────────────────


def test_growth_always_uses_the_scoped_yoy_and_shows_the_value_beside_it():
    plan = ChatPlan(steps=(PlanStep(name="compute_yoy_to_date", metric="premium"),))
    steps = apply_policies(plan, asked("AIG growth", metric="yoy growth"), SCOPE).steps
    assert [s.name for s in steps] == ["compute_breakdown", "compute_yoy"]


def test_a_growth_question_the_planner_missed_still_gets_growth():
    plan = ChatPlan(
        steps=(
            PlanStep(
                name="compute_breakdown", metric="premium", group_by=("Product_Line",)
            ),
        )
    )
    steps = apply_policies(plan, asked("How did AIG grow by product?"), SCOPE).steps
    assert ("compute_yoy", ("Product_Line",)) in [(s.name, s.group_by) for s in steps]


def test_growth_waits_for_round_two_when_the_planner_asked_for_it():
    plan = ChatPlan(
        steps=(
            PlanStep(
                name="compute_breakdown",
                group_by=("Carrier_Group",),
                options={"top_n": 3},
            ),
        ),
        needs_second_round=True,
    )
    steps = apply_policies(plan, asked("Top 3 carriers and their growth"), SCOPE).steps
    assert [s.name for s in steps] == ["compute_breakdown"]


def test_performance_means_premium_growth_and_rank():
    plan = ChatPlan(steps=(PlanStep(name="compute_breakdown", metric="premium"),))
    steps = apply_policies(
        plan, asked("How is AIG performing?", metric="performance"), SCOPE
    ).steps
    assert {s.name for s in steps} == {
        "compute_breakdown",
        "compute_yoy",
        "compute_rank",
    }


def test_round_two_does_not_repeat_the_performance_set():
    earlier = (PlanStep(name="compute_breakdown"), PlanStep(name="compute_yoy"))
    plan = ChatPlan(steps=(PlanStep(name="compute_rank", metric="premium"),))
    steps = apply_policies(
        plan, asked("How is AIG doing?"), SCOPE, earlier=earlier
    ).steps
    assert [s.name for s in steps] == ["compute_rank"]


def test_a_rank_reads_the_whole_market_not_only_the_named_carrier():
    filters = query_filters(SCOPE, "compute_rank")
    assert "Carrier_Group" not in filters and filters["Country"] == "Singapore"
    assert query_filters(SCOPE, "compute_breakdown")["Carrier_Group"] == "AIG"


def test_growth_over_several_years_reads_the_year_before_the_first():
    assert comparison_years((2024, 2025), "compute_yoy") == (2023, 2024, 2025)
    assert comparison_years((2025,), "compute_contribution") == (2024, 2025)
    assert comparison_years((2024, 2025), "compute_breakdown") == (2024, 2025)


# ── Clients: rankable, never an open-ended cut ──────────────────────────────


def test_clients_are_offered_only_to_the_top_n_breakdown(engine):
    enums = {
        s["function"]["name"]: s["function"]["parameters"]["properties"]
        .get("group_by", {})
        .get("items", {})
        .get("enum", [])
        for s in tool_schemas("gpr", engine=engine)
    }
    assert "CLIENT_NAME" in enums["compute_breakdown"]
    assert "CLIENT_NAME" not in enums["compute_rank"]
    assert "CLIENT_NAME" not in enums["compute_yoy"]
    assert "Carrier_Name" not in enums["compute_breakdown"]


def test_a_client_list_without_n_is_still_a_short_top_list(engine):
    call = {"name": "compute_breakdown", "group_by": ["CLIENT_NAME"]}
    grounded, rejected = ground_call("gpr", call, engine=engine)
    assert rejected is None and grounded.options["top_n"] == RANKED_TOP_N_DEFAULT


def test_a_client_cut_on_any_other_tool_is_rejected(engine):
    call = {"name": "compute_yoy", "group_by": ["CLIENT_NAME"]}
    grounded, rejected = ground_call("gpr", call, engine=engine)
    assert grounded is None and "CLIENT_NAME" in rejected.reason


@pytest.mark.parametrize("executor", ["sql", "pandas"])
def test_top_n_keeps_the_largest_cuts_on_both_executors(engine, executor):
    source = engine
    if executor == "pandas":
        frame = pd.read_sql("SELECT * FROM GPR", engine.connect())
        source = frame_source({"GPR": frame})
    args = PrimitiveArgs(
        flow="gpr",
        metric="premium",
        group_by=("CLIENT_NAME",),
        filters={"Carrier_Group": "AIG", "Country": "Singapore", "Year": 2025},
    )
    every = compute_breakdown(args, engine=source)
    top = compute_breakdown(args, top_n=3, engine=source)
    assert len(every) == 16 and [f.dims for f in top] == [f.dims for f in every[:3]]
    assert top[0].value >= top[1].value >= top[2].value


@pytest.mark.parametrize("executor", ["sql", "pandas"])
def test_rank_by_ranks_any_dimension_on_both_executors(engine, executor):
    source = engine
    if executor == "pandas":
        frame = pd.read_sql("SELECT * FROM GPR", engine.connect())
        source = frame_source({"GPR": frame})
    args = PrimitiveArgs(
        flow="gpr",
        metric="premium",
        group_by=("Product_Line",),  # the ranked column itself is not a cut
        filters={"Country": "Singapore", "Year": 2025},
    )
    facts = compute_rank(args, rank_by="Product_Line", engine=source)
    assert [(f.dims["entity"], f.rendered) for f in facts] == [
        ("Property", "#1 of 4"),
        ("Casualty", "#2 of 4"),
        ("Marine", "#3 of 4"),
        ("Cyber", "#4 of 4"),
    ]
    assert compute_rank(args, rank_by="Not_A_Column", engine=source) == []


def test_rank_by_is_grounded_against_the_dimensions(engine):
    ok, _ = ground_call(
        "gpr",
        {
            "name": "compute_rank",
            "rank_by": "Product_Line",
            "group_by": ["Product_Line"],
        },
        engine=engine,
    )
    assert ok.options == {"rank_by": "Product_Line"} and ok.group_by == ()
    _, rejected = ground_call(
        "gpr", {"name": "compute_rank", "rank_by": "CLIENT_NAME"}, engine=engine
    )
    assert "CLIENT_NAME" in rejected.reason


def test_a_rank_gets_the_measure_it_ranks_beside_it():
    by_product = PlanStep(name="compute_rank", group_by=("Product_Line",))
    products = PlanStep(name="compute_rank", options={"rank_by": "Product_Line"})
    steps = apply_policies(
        ChatPlan(steps=(by_product, products)), asked("AIG rank"), SCOPE
    ).steps
    assert [(s.name, s.group_by) for s in steps] == [
        ("compute_breakdown", ("Product_Line",)),
        ("compute_rank", ("Product_Line",)),
        ("compute_rank", ()),
    ]


def test_a_rank_lifts_only_the_filter_on_the_ranked_column():
    products = query_filters(SCOPE, "compute_rank", "Product_Line")
    carriers = query_filters(SCOPE, "compute_rank")
    assert products["Carrier_Group"] == "AIG" and "Country" in products
    assert "Carrier_Group" not in carriers and "Country" in carriers


# ── End to end ────────────────────────────────────────────────────────────────


def test_top_clients_for_a_carrier_lists_clients_not_segments(engine):
    result = ask(
        engine,
        "Top 5 clients for AIG in Singapore in 2025",
        understood=understanding(entities=AIG_SG, time_phrase="2025", wants_list=True),
        plans=[
            [
                {
                    "name": "compute_breakdown",
                    "metric": "premium",
                    "group_by": ["CLIENT_NAME"],
                    "top_n": 5,
                }
            ]
        ],
    )
    assert result.status == "answered" and result.body.shape == "table"
    assert result.body.columns == ("Client", "Premium")
    assert len(result.body.rows) == 5 and result.body.ranked
    assert result.body.rows[0]["Client"].startswith("Property Client")


def test_how_is_a_carrier_doing_shows_premium_growth_and_its_market_rank(engine):
    result = ask(
        engine,
        "How is AIG performing in Singapore?",
        understood=understanding(entities=AIG_SG, metric="performance"),
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
    )
    body = result.body
    assert result.status == "answered" and body.shape == "kpi"
    assert body.kpi.label == "Premium" and body.kpi.delta_sign == 1
    assert "YoY" in body.kpi.delta
    assert [(m.label, m.value) for m in body.more] == [("Rank", "#1 of 3")]


def test_year_to_date_growth_is_a_like_for_like_kpi(engine):
    result = ask(
        engine,
        "What is AIG's growth in Singapore?",
        understood=understanding(entities=AIG_SG, metric="yoy growth"),
        plans=[[{"name": "compute_yoy_to_date", "metric": "premium"}]],
    )
    assert result.status == "answered" and result.body.shape == "kpi"
    assert result.body.kpi.value.startswith("$") and result.body.kpi.delta.startswith(
        "+"
    )


def test_growth_by_product_is_a_table_of_premium_and_growth(engine):
    result = ask(
        engine,
        "AIG growth by product in Singapore",
        understood=understanding(entities=AIG_SG, metric="yoy growth", wants_list=True),
        plans=[
            [
                {
                    "name": "compute_yoy",
                    "metric": "premium",
                    "group_by": ["Product_Line"],
                }
            ]
        ],
    )
    assert result.body.columns == ("Product", "Premium", "YoY growth %")
    assert len(result.body.rows) == 4


def test_top_carriers_and_their_growth_keeps_the_top_list(engine):
    singapore = [{"kind": "country", "text": "SG"}]
    result = ask(
        engine,
        "Top 2 carriers in Singapore and their growth",
        understood=understanding(
            entities=singapore, metric="yoy growth", wants_list=True
        ),
        plans=[
            [
                {
                    "name": "compute_breakdown",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                    "top_n": 2,
                },
                {
                    "name": "compute_yoy",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                },
            ]
        ],
    )
    assert len(result.body.rows) == 2 and "YoY growth %" in result.body.columns


def test_rank_the_products_is_a_table_of_premium_and_rank(engine):
    singapore = [{"kind": "country", "text": "SG"}]
    result = ask(
        engine,
        "Rank the products in Singapore",
        understood=understanding(entities=singapore, metric="rank", wants_list=True),
        plans=[[{"name": "compute_rank", "rank_by": "Product_Line"}]],
    )
    assert result.body.columns == ("Product", "Premium", "Rank")
    assert [(r["Product"], r["Rank"]) for r in result.body.rows] == [
        ("Property", "#1 of 4"),
        ("Casualty", "#2 of 4"),
        ("Marine", "#3 of 4"),
        ("Cyber", "#4 of 4"),
    ]


def test_a_ranked_carrier_list_shows_each_rows_own_rank(engine):
    singapore = [{"kind": "country", "text": "SG"}]
    result = ask(
        engine,
        "Rank the carriers in Singapore",
        understood=understanding(entities=singapore, metric="rank", wants_list=True),
        plans=[[{"name": "compute_rank"}]],
    )
    assert result.body.columns == ("Carrier", "Premium", "Rank")
    assert [r["Rank"] for r in result.body.rows] == ["#1 of 3", "#2 of 3", "#3 of 3"]


def test_a_carriers_rank_by_product_drops_the_constant_carrier_column(engine):
    result = ask(
        engine,
        "AIG's rank by product in Singapore",
        understood=understanding(entities=AIG_SG, metric="rank", wants_list=True),
        plans=[[{"name": "compute_rank", "group_by": ["Product_Line"]}]],
    )
    assert result.body.columns == ("Product", "Premium", "Rank")
    assert len(result.body.rows) == 4
    assert all(r["Rank"].endswith("of 3") for r in result.body.rows)


def test_where_a_named_product_ranks_is_a_kpi_with_its_premium(engine):
    entities = [*AIG_SG, {"kind": "product", "text": "Property"}]
    result = ask(
        engine,
        "Where does Property rank for AIG in Singapore?",
        understood=understanding(entities=entities, metric="rank"),
        plans=[[{"name": "compute_rank", "rank_by": "Product_Line"}]],
    )
    assert result.body.shape == "kpi" and result.body.kpi.label == "Premium"
    assert [(m.label, m.value) for m in result.body.more] == [("Rank", "#1 of 4")]
