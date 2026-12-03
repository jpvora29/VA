"""Chat mode in the UI: the transcript it commits, the clarify card it reuses, the plain card."""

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
    commit_chat_mode_turn,
    result_payload,
    resume_answer_of,
    turn_question,
)
from ui.components.chat_mode import plain_answer
from ui.components.chatbot import clarify_card, clarify_questions_of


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
        "Carrier: ",
        "AIG",
        "Singapore",
        "from last question",
        "Jan–Nov 2025 (year to date)",
        "2026 is not in the data yet.",
    ):
        assert expected in shown


def test_a_resume_answers_the_pending_question():
    state = {"pending": {"question": "What is total premium?"}}
    transcript = {"messages": [{"type": "HumanMessage", "content": "Singapore"}]}
    assert turn_question(transcript, state, "Singapore") == "What is total premium?"
    assert turn_question(transcript, {}, None) == "Singapore"
    assert resume_answer_of({"scope:Country": "Singapore"}) == "Singapore"


def test_conversations_saved_before_modes_are_analyst():
    assert conversation_mode({"messages": [{}]}) == "analyst"
    assert conversation_mode({"mode": "chat"}) == "chat"
