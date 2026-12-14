"""Chat mode in the UI: the transcript it commits, the clarify card it reuses, the plain card."""

from dataclasses import asdict

from core.chat_mode.contracts import (
    AnswerBody,
    ChatResult,
    Clarification,
    FilterLine,
    KpiFigure,
    ResolvedScope,
    Transparency,
)
from ui.chat_mode_callbacks import conversation_mode
from ui.chat_mode_turn import (
    clarify_message,
    commit_chat_mode_turn,
    result_payload,
    resume_answer_of,
    turn_question,
)
from ui.chat_turn import TurnRequest, finish_transcript
from ui.components.chat_mode import money_value, plain_answer, table_size
from ui.components.chatbot import clarify_card, clarify_questions_of
from ui.jobs import Job


def answered() -> ChatResult:
    return ChatResult(
        status="answered",
        text="AIG's premium was $12.4M.",
        body=AnswerBody(shape="kpi", kpi=KpiFigure("Premium", "$12.4M")),
        transparency=Transparency(
            filters=(
                FilterLine("Carrier", "AIG"),
                FilterLine("Country", "Singapore", "inherited"),
            ),
            measure="Premium · Premium data",
            timeframe="Jan–Nov 2025 (year to date)",
            notes=("2026 is not in the data yet.",),
        ),
        scope=ResolvedScope(flow="gpr"),
    )


def text_of(component) -> str:
    """Every string in a Dash component tree."""
    if isinstance(component, str):
        return component
    children = getattr(component, "children", None)
    if children is None:
        return ""
    if isinstance(children, (list, tuple)):
        return " ".join(text_of(c) for c in children if c is not None)
    return text_of(children)


def test_an_answer_is_committed_as_a_chat_message_with_its_body_and_scope():
    state = {
        "chat_mode_result": result_payload(answered(), "Premium for AIG"),
        "chat_mode_state": {"recent": []},
    }
    chat = commit_chat_mode_turn(
        {"messages": [{"type": "HumanMessage", "content": "Premium for AIG"}]}, state
    )
    message = chat["messages"][-1]
    assert chat["mode"] == "chat"
    assert (
        message["mode"] == "chat" and message["chat_body"]["kpi"]["value"] == "$12.4M"
    )
    assert message["transparency"]["timeframe"] == "Jan–Nov 2025 (year to date)"


def test_a_clarification_is_committed_as_the_shared_clarify_card():
    result = ChatResult(
        status="clarify",
        text="Which market?",
        clarification=Clarification(
            qid="scope:Country",
            question="Which market?",
            options=("Singapore", "China"),
        ),
    )
    chat = commit_chat_mode_turn(
        {"messages": []}, {"chat_mode_result": result_payload(result, "total premium")}
    )
    card = chat["messages"][-1]
    assert chat["awaiting_clarification"] is True and card["type"] == "ClarifyCard"
    questions = clarify_questions_of(card["payload"])
    assert questions[0]["id"] == "scope:Country"
    assert [o["label"] for o in questions[0]["options"]] == ["Singapore", "China"]
    assert "Which market?" in text_of(clarify_card(card["payload"]))


def test_the_plain_card_states_the_answer_filters_and_timeframe():
    state = {"chat_mode_result": result_payload(answered(), "q")}
    message = commit_chat_mode_turn({"messages": []}, state)["messages"][-1]
    shown = text_of(plain_answer(message))
    for expected in (
        "$12.4M",
        "Carrier",
        "AIG",
        "Singapore",
        "from last question",
        "Jan–Nov 2025 (year to date)",
        "2026 is not in the data yet.",
    ):
        assert expected in shown


def test_filters_timeframe_and_measure_are_one_row_of_pills_above_the_answer():
    state = {"chat_mode_result": result_payload(answered(), "q")}
    message = commit_chat_mode_turn({"messages": []}, state)["messages"][-1]
    card = plain_answer(message).children[1]
    strip, body = card.children[0], card.children[1]
    pills = strip.children[0]
    assert pills.className == "chat-pills"
    classes = [pill.className for pill in pills.children]
    assert classes == [
        "chat-chip chat-chip-asked",
        "chat-chip chat-chip-inherited",
        "chat-chip chat-chip-context chat-chip-timeframe",
        "chat-chip chat-chip-context chat-chip-measure",
    ]
    assert "$12.4M" in text_of(body)


def test_a_performance_answer_shows_side_tiles_beside_the_main_figure():
    body = AnswerBody(
        shape="kpi",
        kpi=KpiFigure("Premium", "$12.4M", "+7% YoY growth", 1),
        more=(KpiFigure("Rank", "#3 of 12"),),
    )
    message = {"content": "x", "chat_body": asdict(body)}
    tiles = plain_answer(message).children[1].children[1].children[0].children
    assert [t.className for t in tiles] == ["chat-kpi is-main", "chat-kpi"]
    assert "#3 of 12" in text_of(tiles[1]) and "+7% YoY growth" in text_of(tiles[0])
    rank_value = tiles[1].children[1].children
    assert rank_value[0] == "#3" and rank_value[1].className == "chat-kpi-of"


def test_a_top_n_table_numbers_its_rows_and_colours_growth():
    body = AnswerBody(
        shape="table",
        columns=("Client", "Premium", "YoY growth %"),
        rows=(
            {"Client": "Acme", "Premium": "$5.6M", "YoY growth %": "+7%"},
            {"Client": "Beta", "Premium": "$3.1M", "YoY growth %": "-2.5%"},
        ),
        ranked=True,
    )
    message = {"content": "x", "chat_body": asdict(body)}
    table = plain_answer(message).children[1].children[1].children[1].children
    head, rows = table.children[0], table.children[1].children
    assert [th.children for th in head.children.children] == [
        "#",
        "Client",
        "Premium",
        "YoY growth %",
    ]
    first, second = rows[0].children, rows[1].children
    assert first[0].children.children == "1"
    assert first[1].className == "chat-td-name"
    assert first[2].className == "chat-td-num chat-td-bar"
    assert first[3].className == "chat-td-num is-up"
    assert second[3].className == "chat-td-num is-down"


def rank_table_rows():
    body = AnswerBody(
        shape="table",
        columns=("Product", "Premium", "Rank"),
        rows=(
            {"Product": "Property", "Premium": "$13.1M", "Rank": "#1 of 4"},
            {"Product": "Cyber", "Premium": "$3.0M", "Rank": "#4 of 4"},
        ),
    )
    message = {"content": "x", "chat_body": asdict(body)}
    table = plain_answer(message).children[1].children[1].children[1].children
    return [row.children for row in table.children[1].children]


def test_a_rank_cell_is_a_badge_and_the_leader_is_highlighted():
    first, last = rank_table_rows()
    leader, trailer = first[2].children, last[2].children
    assert first[2].className == "chat-td-num chat-td-rankcell"
    assert leader.className == "chat-rank-pill is-top"
    assert [part.children for part in leader.children] == ["#1", "of 4"]
    assert trailer.className == "chat-rank-pill"


def test_the_money_column_draws_each_rows_share_of_the_largest():
    first, last = rank_table_rows()
    widths = [
        row[1].children.children[0].children.style["width"] for row in (first, last)
    ]
    assert widths == ["100%", "23%"]


def test_money_values_read_their_scale():
    assert money_value("$5.6M") == 5_600_000
    assert money_value("$1.2B") == 1_200_000_000
    assert money_value("+7%") is None and money_value("Property") is None


def test_a_resume_answers_the_pending_question():
    state = {"pending": {"question": "What is total premium?"}}
    transcript = {"messages": [{"type": "HumanMessage", "content": "Singapore"}]}
    assert turn_question(transcript, state, "Singapore") == "What is total premium?"
    assert turn_question(transcript, {}, None) == "Singapore"
    assert resume_answer_of({"scope:Country": "Singapore"}) == "Singapore"


def test_conversations_saved_before_modes_are_analyst():
    assert conversation_mode({"messages": [{}]}) == "analyst"
    assert conversation_mode({"mode": "chat"}) == "chat"


def test_the_question_card_says_why_and_what_each_choice_means():
    clarification = Clarification(
        qid="measure:share",
        question="Which share do you mean?",
        options=("Share of wallet", "Share of portfolio"),
        kind="meaning",
        why="Each one gives a different answer.",
        hints={"Share of wallet": "Its part of all the premium Marsh places here"},
        effects={"Share of wallet": "metric:share of wallet"},
    )
    card = text_of(clarify_card(clarify_message(asdict(clarification))["payload"]))
    assert "Which measure?" in card and "Each one gives a different answer." in card
    assert "Its part of all the premium Marsh places here" in card


def test_only_a_wide_or_long_table_scrolls_inside_its_frame():
    short = [{"Product": "Cyber", "Premium": "$1.0M"}]
    assert table_size(["Product", "Premium"], short) == ""
    assert table_size([f"c{i}" for i in range(6)], short) == "is-wide"
    assert table_size(["Product", "Premium"], short * 16) == "is-long"


def test_a_failed_turn_is_drawn_as_a_chat_mode_card():
    request = TurnRequest("t", 1, {"mode": "chat", "messages": []}, None)
    chat = finish_transcript(request, Job("t", error="boom"), commit=None)
    message = chat["messages"][-1]
    assert message["mode"] == "chat" and "went wrong" in message["content"]
    card = plain_answer(message).children[1]
    assert card.className == "chat-plain chat-plain-text"


def test_a_failed_analyst_turn_is_left_as_it_was():
    request = TurnRequest("t", 1, {"messages": []}, None)
    chat = finish_transcript(request, Job("t", error="boom"), commit=None)
    assert "mode" not in chat["messages"][-1]
