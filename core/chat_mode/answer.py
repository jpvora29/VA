"""Write the answer sentence(s) from the computed facts. Plain English, nothing else.

The writer gets the facts already formatted ("$8.2M", "+7.0%") and is told to copy
figures exactly. It writes no insight, advice or speculation. ``fallback_text``
is the template used when the writer is unavailable or its figures fail the check.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from core.chat_mode.contracts import AnswerShape, ResolvedScope
from core.chat_mode.figures import FactLine
from core.llm.predict import Predictor
from core.llm.signature import InputField, OutputField, Signature
from logger import get_logger

logger = get_logger(__name__)

#: Matches the table, so the writer sees every row the reader does.
_FACT_LIMIT = 60
_FALLBACK_LIMIT = 6
#: Dims a templated sentence leaves out: the scope says them, or they are workings.
_UNNAMED_DIMS = frozenset(
    {
        "entity",
        "carrier",
        "year",
        "through",
        "grain",
        "peers",
        "prior_year",
        "percent",
        "scope",
        "position",
        "coverage",
        "comparable",
        "presence",
        "window",
        "contribution_pp",
    }
)


class WriteAnswerSignature(Signature):
    """You answer an insurance data question in plain English from computed facts.

    Rules:
    - Answer every part of what was asked, and nothing more: one short sentence per part,
      at most 5 sentences. No headings, no bullet points, no bold, no recommendations,
      no insight, no speculation about causes.
    - Use ONLY the facts given. Copy every figure exactly as written there ("$8.2M",
      "+7.0%", "#2 of 14"). Never compute, round or convert a number yourself.
    - Name the timeframe in the sentence, as given in "timeframe".
    - Labels like "Peer 1" stand for carriers that must stay anonymous: say "the peer
      average" or "a peer", never guess a name.
    - layout "kpi": state the figures shown, one sentence. layout "table": one sentence
      saying what the table below lists (you may name the top item and its figure).
      layout "text": answer directly.
    - Growth: say whether it rose or fell and by how much, with the comparison years.
    - Put each figure beside the name or year it belongs to, and never use "rose", "fell"
      or similar unless a growth fact says so.
    - A part of the question with no fact: leave it out. It is reported separately.
    - If the facts are empty, say plainly that no data matched the filters.
    """

    question: str = InputField(desc="The user's question.")
    facts: str = InputField(desc="The computed facts, already formatted.")
    filters: str = InputField(desc="The filters the facts were computed under.")
    timeframe: str = InputField(desc="The timeframe the facts cover.")
    layout: str = InputField(desc="kpi, table or text.")
    correction: str = InputField(desc="Empty, or why the previous draft was rejected.")

    answer: str = OutputField(desc="The plain-English answer.")


WRITE = Predictor(
    WriteAnswerSignature, tier="balanced", label="chat_mode_write", node="chat_mode"
)


def write_answer(
    question: str,
    lines: Sequence[FactLine],
    scope: ResolvedScope,
    shape: AnswerShape,
    *,
    correction: str = "",
    client: Any = None,
) -> str:
    prediction = WRITE(
        client=client,
        question=question,
        facts=facts_text(lines),
        filters=json.dumps(scope.values_by_column()),
        timeframe=scope.period.label if scope.period else "all years in the data",
        layout=shape,
        correction=correction,
    )
    return str(prediction.answer or "").strip()


def try_write_answer(
    question: str,
    lines: Sequence[FactLine],
    scope: ResolvedScope,
    shape: AnswerShape,
    *,
    correction: str = "",
    client: Any = None,
) -> str:
    """``write_answer``, or "" when the model call fails (the template then answers)."""
    try:
        return write_answer(
            question, lines, scope, shape, correction=correction, client=client
        )
    except Exception:  # noqa: BLE001 - a failed write falls back to the template
        logger.exception("Chat mode answer writer failed")
        return ""


def facts_text(lines: Sequence[FactLine]) -> str:
    if not lines:
        return "(no facts: nothing matched the filters)"
    items = [
        {"measure": line.measure, "value": line.value, "for": dict(line.dims)}
        for line in lines[:_FACT_LIMIT]
    ]
    text = json.dumps(items, default=str)
    left = len(lines) - len(items)
    return f"{text}\n({left} more facts are not listed here.)" if left > 0 else text


def fallback_text(
    lines: Sequence[FactLine], scope: ResolvedScope, shape: AnswerShape
) -> str:
    """A templated answer built only from the facts, used when the writer can't be trusted."""
    timeframe = scope.period.label if scope.period else "all years in the data"
    if not lines:
        return f"No data matched these filters for {timeframe}."
    if shape == "table":
        return f"Here are the results for {timeframe}."
    years = {line.dims["year"] for line in lines if line.dims.get("year")}
    by_measure: dict[str, list[str]] = {}
    for line in lines[:_FALLBACK_LIMIT]:
        name = line_name(line, with_year=len(years) > 1)
        figure = f"{name} {line.value}" if name else line.value
        by_measure.setdefault(line.measure, []).append(figure)
    said = [f"{m.removesuffix(' %')}: {', '.join(v)}" for m, v in by_measure.items()]
    return f"{said[0]} ({timeframe})." + "".join(f" {text}." for text in said[1:])


def line_name(line: FactLine, with_year: bool = False) -> str:
    """What a figure is for, when it is for one slice: "Chubb", "Cyber, 2024"."""
    named = [
        str(value)
        for key, value in line.dims.items()
        if key not in _UNNAMED_DIMS and value is not None
    ]
    if with_year and line.dims.get("year"):
        named.append(str(line.dims["year"]))
    return ", ".join(named)
