"""Chat mode end to end over the fixture warehouse, with only the three model calls scripted.

question -> understanding -> mapping -> clarification -> plan + policies -> real
analytics tools -> shape -> writer + verify -> transparency -> memory.
"""

import pytest

from core.chat_mode.builder import UNSUPPORTED_TEXT, ChatResultBuilder
from core.chat_mode.contracts import ChatRequest
from core.chat_mode.memory import next_chat_state, pending_of
from core.chat_mode.pipeline import answer_chat_question, resume_after_clarification
from tests.chat_mode.fakes import MemoryPrefs, fixture_deps, understanding
from tests.e2e.chat_server import fixture_engine


@pytest.fixture(scope="module")
def engine():
    return fixture_engine()


def ask(question, deps, chat_state=None):
    return answer_chat_question(
        ChatRequest(question, user_id=7, chat_state=chat_state or {}), deps
    )


def test_a_single_value_question_is_a_kpi_with_filters_and_timeframe(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[
                    {"kind": "carrier", "text": "aig"},
                    {"kind": "country", "text": "SG"},
                ],
                time_phrase="2026",
            )
        ],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
        writes=["AIG's premium in Singapore for Jan–Nov 2025 was $12.4M."],
    )
    result = ask("Premium for AIG in SG for 2026", deps)
    assert result.status == "answered"
    assert result.body.shape == "kpi" and result.body.kpi.value == "$12.4M"
    assert result.text == "AIG's premium in Singapore for Jan–Nov 2025 was $12.4M."
    shown = result.transparency
    assert [(f.label, f.value) for f in shown.filters] == [
        ("Carrier", "AIG"),
        ("Country", "Singapore"),
    ]
    assert shown.timeframe == "Jan–Nov 2025 (year to date)"
    assert any("2026 is not in the data yet" in note for note in shown.notes)


def test_an_invented_figure_is_rewritten_then_replaced_by_the_template(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[
                    {"kind": "carrier", "text": "aig"},
                    {"kind": "country", "text": "SG"},
                ],
                time_phrase="2025",
            )
        ],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
        writes=["AIG wrote $99.9M.", "Still $88.8M."],
    )
    result = ask("Premium for AIG in SG in 2025", deps)
    assert "99.9" not in result.text and "88.8" not in result.text
    assert "$12.4M" in result.text


def test_a_list_question_is_a_table(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[{"kind": "country", "text": "Singapore"}],
                wants_list=True,
                time_phrase="2025",
            )
        ],
        plans=[
            [
                {
                    "name": "compute_breakdown",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                }
            ]
        ],
        writes=["AIG leads the Singapore book for Jan–Nov 2025."],
    )
    result = ask("Top carriers in Singapore in 2025", deps)
    assert result.body.shape == "table"
    assert result.body.columns == ("Carrier", "Premium")
    assert [row["Carrier"] for row in result.body.rows] == ["AIG", "GENERALI", "AXA"]


def test_a_two_round_question_uses_round_one_results(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[{"kind": "country", "text": "Singapore"}],
                wants_list=True,
                time_phrase="2025",
            )
        ],
        plans=[
            [
                {
                    "name": "compute_breakdown",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                    "top_n": 2,
                },
                {"name": "continue_after_results"},
            ],
            [
                {
                    "name": "compute_yoy",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                    "filters": {"Carrier_Group": ["AIG", "GENERALI"]},
                }
            ],
        ],
        writes=["Here are the top two carriers and their growth."],
    )
    result = ask("Top 2 carriers in Singapore and their growth", deps)
    assert len(deps.planner_client.calls) == 2
    assert "YoY growth %" in result.body.columns
    assert {row["Carrier"] for row in result.body.rows} >= {"AIG", "GENERALI"}


def test_a_peer_comparison_never_names_a_peer(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[
                    {"kind": "carrier", "text": "chubb"},
                    {"kind": "country", "text": "Canada"},
                ],
                time_phrase="2025",
                mentions_peers=True,
            )
        ],
        plans=[
            [
                {
                    "name": "compute_breakdown",
                    "metric": "premium",
                    "group_by": ["Carrier_Group"],
                }
            ]
        ],
        writes=["Chubb compared with its peers in Canada."],
    )
    result = ask("Chubb vs peers in Canada in 2025", deps)
    shown = (
        " ".join(str(v) for row in result.body.rows for v in row.values()) + result.text
    )
    assert "ZURICH" not in shown and "AIG" not in shown


def test_a_clarification_round_trip(engine):
    deps = fixture_deps(
        engine,
        understand=[understanding(metric="premium")],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
        writes=["Total premium in Singapore for Jan–Nov 2025 was $30.0M."],
    )
    asked = ask("What is total premium?", deps)
    assert asked.status == "clarify"
    assert asked.clarification.question == "Which market should I look at?"
    assert "Singapore" in asked.clarification.options

    state = next_chat_state({}, "What is total premium?", asked)
    question, clarification, understood, scope = pending_of(state)
    request = ChatRequest(question, user_id=7, chat_state=state)
    result = resume_after_clarification(
        request, deps, understood, scope, clarification, "Singapore"
    )
    assert result.status == "answered"
    assert result.body.kpi.value == "$30.0M"
    assert ("Country", "Singapore") in [
        (f.label, f.value) for f in result.transparency.filters
    ]


def test_a_follow_up_inherits_the_previous_scope(engine):
    first_deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[
                    {"kind": "carrier", "text": "aig"},
                    {"kind": "country", "text": "SG"},
                ],
                time_phrase="2025",
            )
        ],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
    )
    first = ask("Premium for AIG in SG in 2025", first_deps)
    state = next_chat_state({}, "Premium for AIG in SG in 2025", first)

    follow_deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[{"kind": "country", "text": "HK"}], is_follow_up=True
            )
        ],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
    )
    result = ask("What about Hong Kong?", follow_deps, state)
    filters = {f.label: (f.value, f.source) for f in result.transparency.filters}
    assert filters["Country"] == ("Hong Kong", "asked")
    assert filters["Carrier"] == ("AIG", "inherited")
    assert result.body.kpi.value == "$8.7M"


def test_a_saved_market_is_used_and_shown(engine):
    prefs = MemoryPrefs()
    save = fixture_deps(
        engine,
        understand=[
            understanding(
                kind="set_preference", preference_slot="country", preference_value="SG"
            )
        ],
        prefs=prefs,
    )
    saved = ask("Remember my market is SG", save)
    assert saved.status == "reply" and "Singapore" in saved.text
    assert prefs.load(7) == {"chat.pref.country": "Singapore"}

    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[{"kind": "carrier", "text": "aig"}], time_phrase="2025"
            )
        ],
        plans=[[{"name": "compute_breakdown", "metric": "premium"}]],
        prefs=prefs,
    )
    result = ask("Premium for AIG in 2025", deps)
    assert ("Country", "Singapore", "preference") in [
        (f.label, f.value, f.source) for f in result.transparency.filters
    ]
    assert result.body.kpi.value == "$12.4M"


def test_greetings_and_off_topic_messages_get_a_reply_without_tools(engine):
    for kind in ("greeting", "help", "off_topic"):
        deps = fixture_deps(engine, understand=[understanding(kind=kind)])
        result = ask("hello", deps)
        assert result.status == "reply" and result.text
        assert deps.planner_client.calls == []


def test_an_uncoverable_question_suggests_analyst_and_runs_nothing(engine):
    deps = fixture_deps(
        engine,
        understand=[
            understanding(
                entities=[{"kind": "country", "text": "SG"}], time_phrase="2025"
            )
        ],
        plans=[[]],
    )
    result = ask("Which broker placed the most cyber deals?", deps)
    assert result.status == "unsupported" and result.text == UNSUPPORTED_TEXT


def test_once_stopped_every_later_layer_is_a_no_op(engine):
    deps = fixture_deps(engine, understand=[understanding(kind="greeting")])
    builder = (
        ChatResultBuilder(ChatRequest("hi"), deps)
        .add_memory()
        .add_understanding()
        .add_non_data_reply()
    )
    stopped = builder.build()
    after = (
        builder.add_scope()
        .add_clarification()
        .add_results()
        .add_second_round_results()
        .add_answer()
        .add_transparency()
        .build()
    )
    assert after is stopped
    assert deps.planner_client.calls == []
