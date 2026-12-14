"""Layers 1 + 3: one model call reads the question.

It extracts every name verbatim (carrier, country, product…) and says what the
question asks: which dataset, which measure, which timeframe words, whether it
is a follow-up, and whether it is a data question at all. Matching those names
to the database is the next layer's job, without a model.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from core.chat_mode.contracts import ChatMemory, EntityMention, Understanding
from core.chat_mode.follow_up import describe_shape
from core.chat_mode.preferences import PREFIX
from core.llm.predict import Predictor
from core.llm.signature import InputField, OutputField, Signature


class Mention(BaseModel):
    kind: Literal[
        "carrier",
        "country",
        "region",
        "product",
        "segment",
        "industry",
        "practice",
        "section",
        "attribute",
    ] = Field(description="What kind of name this is.")
    text: str = Field(
        description="The name exactly as the user wrote it, e.g. 'SG', 'chubb'."
    )


class UnderstandSignature(Signature):
    """You read one question to an insurance data assistant and describe it. You never answer it.

    Datasets:
    - "gpr": Marsh's placed premium (GWP) by carrier, country, region, product line,
      client segment, industry, year, quarter and month. Measures: premium, rank, share of
      wallet, share of portfolio (appetite), growth / YoY, peer average, whitespace.
    - "survey": the broker survey of carriers. Measures: average score, NPS, scores by
      practice, section and attribute, peer average, service gaps.
    Pick "survey" only for survey words (score, NPS, rating, survey, attribute, service).

    Rules:
    - entities: every carrier, country, region, product, segment, industry, practice,
      section or attribute named, copied verbatim. Do not correct spelling, expand
      codes or add names the user did not write. Marsh is the broker, never a carrier.
      Words like "peers", "market" or "all carriers" are not names.
    - metric: the measure asked for in a few plain words ("premium", "rank",
      "yoy growth", "share of wallet", "nps").
    - time_phrase: the timeframe words exactly as written ("this quarter", "2024",
      "last 3 years", "ytd"). Empty when none.
    - is_follow_up: true when the question leans on the previous turn ("what about
      Hong Kong?", "and last year?", "how about Zurich?").
    - mentions_own_carrier: true for "we", "us", "our", "my carrier".
    - mentions_peers: true when the user compares with peers or competitors.
    - wants_list: true for top-N, rankings, "by product", "list", "table", "breakdown".
    - sub_questions: split a question with several asks into plain sub-questions, in
      order. One item for a simple question.
    - "Performance", "how is X doing" or an overview means the premium picture
      (premium, growth, rank) in "gpr" unless survey words are used: metric
      "performance". "Accounts", "clients" and "insureds" are clients: metric
      "premium", wants_list true for "top" clients; they are not names.
    - metric on a follow-up that names none ("what about Hong Kong?"): the previous
      turn's measure, not "premium".
    - clarify_question / clarify_options: when the question has two readings that would
      give DIFFERENT figures and neither is clearly meant, or when it contradicts
      itself ("total premium per client, not split by client"). Two to four options,
      each a measure or reading this data supports. Leave empty when one reading is
      the natural one. Never ask about names or dates: those are checked separately.
    - kind: "data_question" for anything answerable from the data; "greeting";
      "help" ("what can you do?"); "set_preference" ("remember my market is
      Singapore", "always show tables"); "clear_preferences" ("forget my
      preferences"); "off_topic" for anything else.
    - preference_slot / preference_value: for set_preference only. Slots: "country",
      "carrier", "answer_format" (value "table" or "text").
    """

    question: str = InputField(desc="The user's question.")
    today: str = InputField(desc="Today's date, for words like 'this quarter'.")
    previous_turns: str = InputField(
        desc="Earlier questions in this chat and what they were filtered by."
    )
    saved_preferences: str = InputField(desc="Preferences the user saved.")

    kind: Literal[
        "data_question",
        "greeting",
        "help",
        "set_preference",
        "clear_preferences",
        "off_topic",
    ] = OutputField(desc="What kind of message this is.")
    flow: Literal["gpr", "survey"] = OutputField(desc="Which dataset answers it.")
    metric: str = OutputField(desc="The measure asked for, in a few plain words.")
    entities: list[Mention] = OutputField(desc="Every name in the question, verbatim.")
    time_phrase: str = OutputField(desc="The timeframe words as written, or empty.")
    is_follow_up: bool = OutputField(desc="Leans on the previous turn.")
    mentions_own_carrier: bool = OutputField(desc="Says we / our / my carrier.")
    mentions_peers: bool = OutputField(desc="Compares with peers.")
    wants_list: bool = OutputField(desc="Asks for a list, ranking or breakdown.")
    sub_questions: list[str] = OutputField(desc="The asks in order.")
    clarify_question: str = OutputField(
        desc="Only when the meaning is unclear; else empty."
    )
    clarify_options: list[str] = OutputField(
        desc="Options for clarify_question; else empty."
    )
    preference_slot: str = OutputField(
        desc="For set_preference: country, carrier or answer_format."
    )
    preference_value: str = OutputField(desc="For set_preference: the value to save.")


UNDERSTAND = Predictor(
    UnderstandSignature, tier="balanced", label="chat_mode_understand", node="chat_mode"
)


def understand_question(
    question: str,
    memory: ChatMemory,
    day: date,
    *,
    client: Any = None,
) -> Understanding:
    prediction = UNDERSTAND(
        client=client,
        question=question,
        today=day.isoformat(),
        previous_turns=describe_recent(memory),
        saved_preferences=describe_prefs(memory),
    )
    return to_understanding(question, prediction)


def to_understanding(question: str, prediction: Any) -> Understanding:
    """The model's answer as the pipeline's frozen contract."""
    return Understanding(
        question=question,
        kind=prediction.kind,
        flow=prediction.flow,
        metric=(prediction.metric or "premium").strip(),
        entities=tuple(
            EntityMention(kind=m.kind, text=m.text) for m in prediction.entities or ()
        ),
        time_phrase=(prediction.time_phrase or "").strip(),
        wants_list=bool(prediction.wants_list),
        is_follow_up=bool(prediction.is_follow_up),
        mentions_peers=bool(prediction.mentions_peers),
        mentions_own_carrier=bool(prediction.mentions_own_carrier),
        sub_questions=tuple(prediction.sub_questions or ()),
        clarify_question=(prediction.clarify_question or "").strip(),
        clarify_options=tuple(o for o in prediction.clarify_options or () if o.strip()),
        preference_slot=(prediction.preference_slot or "").strip(),
        preference_value=(prediction.preference_value or "").strip(),
    )


def describe_recent(memory: ChatMemory) -> str:
    """The last few turns as short lines: question, then what it was filtered by."""
    if not memory.recent:
        return "(none)"
    lines = []
    for turn in memory.recent[-3:]:
        scope = turn.scope
        filters = {f.column: list(f.values) for f in scope.filters} if scope else {}
        period = scope.period.label if scope and scope.period else ""
        lines.append(
            f"Q: {turn.question} | filters: {json.dumps(filters)} | period: {period}"
            + (f" | {describe_shape(turn.asked)}" if turn.asked else "")
        )
    return "\n".join(lines)


def describe_prefs(memory: ChatMemory) -> str:
    saved = {
        k.removeprefix(PREFIX): v
        for k, v in memory.prefs.items()
        if k.startswith(PREFIX)
    }
    return json.dumps(saved) if saved else "(none)"
