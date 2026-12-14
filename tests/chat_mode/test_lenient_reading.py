"""One odd label from the model never costs the user their answer.

"Top 5 accounts for Chubb" failed with "1 validation error for
UnderstandSignatureResponse". These go through the real response model, with parsing
failures reported the way LangChain reports them.
"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from core.chat_mode.contracts import ChatMemory
from core.chat_mode.lenient import is_a_name
from core.chat_mode.understand import UnderstandSignature, understand_question
from core.llm.predict import build_response_model
from tests.chat_mode.fakes import understanding

CHUBB = {"kind": "carrier", "text": "chubb"}


class ParsingModel:
    """Replies with raw tool arguments; a string stands for an unparseable reply."""

    def __init__(self, *replies) -> None:
        self.replies, self.calls = list(replies), 0

    def with_structured_output(self, model, method=None, include_raw=False):
        self.model = model
        return self

    def invoke(self, messages):
        self.calls += 1
        reply = self.replies.pop(0)
        raw = SimpleNamespace(usage_metadata=None, response_metadata={})
        if isinstance(reply, str):
            return {"parsed": None, "raw": raw, "parsing_error": ValueError(reply)}
        try:
            parsed, error = self.model(**reply), None
        except ValidationError as failure:
            parsed, error = None, failure
        return {"parsed": parsed, "raw": raw, "parsing_error": error}


def read(*replies, question="top 5 accounts for chubb"):
    model = ParsingModel(*replies)
    return understand_question(
        question, ChatMemory(), date(2026, 12, 14), client=model
    ), model


@pytest.mark.parametrize("kind", ["account", "accounts", "client", "insured", "xyz"])
def test_accounts_labelled_as_a_name_still_reads(kind):
    asked = understanding(
        entities=[{"kind": kind, "text": "accounts"}, CHUBB], wants_list=True
    )
    result, model = read(asked)
    assert [(e.kind, e.text) for e in result.entities] == [("carrier", "chubb")]
    assert result.wants_list and model.calls == 1


@pytest.mark.parametrize("field", sorted(understanding()))
def test_any_one_field_may_be_null_or_left_out(field):
    answer = understanding(entities=[CHUBB])
    assert read({**answer, field: None})[0].question
    answer.pop(field)
    assert read(answer)[0].question


def test_a_named_client_is_kept_so_the_answer_can_say_it_was_not_applied():
    result, _ = read(understanding(entities=[{"kind": "account", "text": "Acme"}]))
    assert [(e.kind, e.text) for e in result.entities] == [("client", "Acme")]


def test_an_unreadable_reply_is_tried_once_more():
    result, model = read("cut off", understanding(entities=[CHUBB]))
    assert result.entities[0].text == "chubb" and model.calls == 2
    with pytest.raises(ValueError, match="did not parse"):
        read("cut off", "cut off")


def test_the_model_is_still_shown_the_strict_schema():
    schema = build_response_model(UnderstandSignature).model_json_schema()
    assert set(schema["required"]) == set(schema["properties"])
    assert "client" in json.dumps(schema["$defs"]["Mention"]["properties"]["kind"])


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("accounts", False),
        ("top 5 accounts", False),
        ("products", False),
        ("Marine lines", True),
        ("Acme account", True),
    ],
)
def test_words_for_what_to_list_are_not_names(text, named):
    assert is_a_name(text) is named
