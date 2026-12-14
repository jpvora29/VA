"""Layer 2 and HITL: names to stored values, follow-ups, preferences, clarification."""

from core.chat_mode.carry_forward import carry_forward
from core.chat_mode.clarify import decide_clarification
from core.chat_mode.clarify_answer import SKIP_ANSWER, apply_answer
from core.chat_mode.contracts import (
    EntityMention,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    Understanding,
)
from core.chat_mode.deps import match_values
from core.chat_mode.mapping import map_entities
from core.chat_mode.preferences import apply_preferences

MARKETS = ["Canada", "China", "Hong Kong", "Singapore"]


def values(flow: str, column: str) -> list[str]:
    return {
        "Country": MARKETS,
        "Carrier_Group": ["CHUBB LIMITED", "SWISS RE", "SWISS LIFE"],
    }.get(column, [])


def ask(*mentions: tuple[str, str], **fields) -> Understanding:
    entities = tuple(EntityMention(kind, text) for kind, text in mentions)
    return Understanding(question="q", entities=entities, **fields)


# ── Aliases and fuzzy matching (the production matcher) ─────────────────────


def test_codes_and_short_names_resolve_to_stored_values():
    scope = map_entities(
        ask(("country", "SG"), ("carrier", "chubb"), ("region", "APAC")),
        match_values,
        values,
    )
    assert scope.values_by_column() == {
        "Country": ["Singapore"],
        "Carrier_Group": ["CHUBB LIMITED"],
        "Region": ["Asia"],
    }
    assert map_entities(
        ask(("country", "HK")), match_values, values
    ).values_by_column() == {"Country": ["Hong Kong"]}


def test_a_name_matching_several_carriers_is_ambiguous_not_guessed():
    scope = map_entities(ask(("carrier", "Swiss")), match_values, values)
    assert not scope.filters
    assert scope.ambiguous[0].text == "Swiss"
    assert {"SWISS RE", "SWISS LIFE"} <= set(scope.ambiguous[0].options)


def test_a_name_equal_to_one_value_without_noise_words_is_picked():
    scope = map_entities(ask(("carrier", "Tokio Marine")), match_values, values)
    assert scope.values_by_column() == {"Carrier_Group": ["TOKIO MARINE GROUP"]}


def test_marsh_is_never_a_carrier_filter():
    assert map_entities(ask(("carrier", "Marsh")), match_values, values).filters == ()


def test_an_unknown_name_is_unmatched_with_nearest_suggestions():
    scope = map_entities(ask(("country", "Singapur")), lambda *_: [], values)
    assert scope.unmatched[0].options[0] == "Singapore"


def test_two_countries_become_one_filter():
    scope = map_entities(
        ask(("country", "SG"), ("country", "HK")), match_values, values
    )
    assert scope.values_by_column() == {"Country": ["Singapore", "Hong Kong"]}


# ── Follow-ups ──────────────────────────────────────────────────────────────

PRIOR = ResolvedScope(
    flow="gpr",
    filters=(
        ScopeFilter("carrier", "Carrier_Group", ("CHUBB LIMITED",)),
        ScopeFilter("country", "Country", ("Singapore",)),
    ),
    period=ResolvedPeriod(years=(2025,), label="2025"),
)


def test_a_follow_up_keeps_what_it_did_not_restate():
    new = ResolvedScope(
        flow="gpr", filters=(ScopeFilter("country", "Country", ("Hong Kong",)),)
    )
    scope = carry_forward(
        PRIOR, new, Understanding(question="what about HK?", is_follow_up=True)
    )
    assert scope.values_by_column() == {
        "Country": ["Hong Kong"],
        "Carrier_Group": ["CHUBB LIMITED"],
    }
    assert [f.source for f in scope.filters] == ["asked", "inherited"]
    assert scope.period.source == "inherited"


def test_a_new_question_inherits_nothing():
    new = ResolvedScope(flow="gpr")
    assert carry_forward(PRIOR, new, Understanding(question="top carriers")) is new


# ── Preferences ─────────────────────────────────────────────────────────────


def test_a_saved_market_fills_a_missing_market_only():
    prefs = {"chat.pref.country": "Singapore", "chat.pref.carrier": "CHUBB LIMITED"}
    scope = apply_preferences(
        ResolvedScope(flow="gpr"), prefs, Understanding(question="q")
    )
    assert scope.values_by_column() == {"Country": ["Singapore"]}
    assert scope.filters[0].source == "preference"
    asked = ResolvedScope(
        flow="gpr", filters=(ScopeFilter("country", "Country", ("China",)),)
    )
    assert apply_preferences(asked, prefs, Understanding(question="q")) is asked


def test_a_saved_carrier_applies_only_when_the_user_says_we():
    prefs = {"chat.pref.carrier": "CHUBB LIMITED"}
    scope = apply_preferences(
        ResolvedScope(flow="gpr"),
        prefs,
        Understanding(question="q", mentions_own_carrier=True),
    )
    assert scope.values_by_column() == {"Carrier_Group": ["CHUBB LIMITED"]}


# ── Clarification ───────────────────────────────────────────────────────────


def test_no_scope_and_no_timeframe_asks_which_market():
    question = decide_clarification(
        Understanding(question="total premium"), ResolvedScope(flow="gpr"), values
    )
    assert question.question == "Which market should I look at?"
    assert question.options == tuple(MARKETS)


def test_a_timeframe_alone_is_enough_scope():
    scope = ResolvedScope(
        flow="gpr", period=ResolvedPeriod(years=(2024,), source="asked")
    )
    assert (
        decide_clarification(
            Understanding(question="q", time_phrase="2024"), scope, values
        )
        is None
    )


def test_an_ambiguous_name_is_asked_about_first_and_the_answer_is_applied():
    scope = map_entities(
        ask(("carrier", "Swiss"), ("country", "SG")), match_values, values
    )
    question = decide_clarification(ask(), scope, values)
    assert question.kind == "carrier" and "SWISS RE" in question.options
    _understanding, answered = apply_answer(
        question, "SWISS RE", ask(), scope, match_values
    )
    assert answered.values_by_column() == {
        "Country": ["Singapore"],
        "Carrier_Group": ["SWISS RE"],
    }
    assert not answered.ambiguous
    assert decide_clarification(ask(), answered, values) is None


def test_skipping_drops_the_open_name():
    scope = map_entities(
        ask(("carrier", "Swiss"), ("country", "SG")), match_values, values
    )
    question = decide_clarification(ask(), scope, values)
    _understanding, answered = apply_answer(
        question, SKIP_ANSWER, ask(), scope, match_values
    )
    assert not answered.ambiguous and answered.values_by_column() == {
        "Country": ["Singapore"]
    }


def test_a_meaning_question_rewrites_the_metric():
    understanding = Understanding(
        question="how is Zurich performing",
        clarify_question="Premium or survey score?",
        clarify_options=("premium", "survey score"),
    )
    scope = ResolvedScope(
        flow="gpr",
        filters=(ScopeFilter("carrier", "Carrier_Group", ("ZURICH GROUP",)),),
    )
    question = decide_clarification(understanding, scope, values)
    assert question.kind == "meaning"
    answered, _scope = apply_answer(
        question, "survey score", understanding, scope, match_values
    )
    assert answered.metric == "survey score" and not answered.clarify_question
