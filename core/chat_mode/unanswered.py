"""The parts of a question that got no figure, said out loud.

"Zurich's premium and loss ratio" used to return the premium and stop. Three things can
leave a part unanswered, and each is reported: the planner says no function covers it,
it asks for a measure the data does not hold, or its calculation returned nothing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from core.chat_mode.contracts import ChatPlan, PlanStep, StepResult, Understanding
from core.chat_mode.figures import HELPER_FACTS
from core.chat_mode.vocabulary import (
    FLOW_LABELS,
    TOOL_LABELS,
    UNAVAILABLE_MEASURES,
    column_label,
    columns_for,
)

#: A measure the data does hold, so the question is not ONLY about a missing one.
_HELD = re.compile(
    r"\b(?:premiums?|gwp|revenue|rank\w*|grow\w*|yoy|share|wallet|appetite|peers?"
    r"|whitespace|perform\w*|top|largest|biggest)\b",
    re.IGNORECASE,
)


def unavailable_measures(understanding: Understanding) -> tuple[str, ...]:
    """Measures the question names that this dataset has no figure for."""
    text = question_text(understanding)
    return tuple(
        name
        for name, pattern in UNAVAILABLE_MEASURES.get(understanding.flow, {}).items()
        if re.search(pattern, text, re.IGNORECASE)
    )


def asks_only_unavailable(understanding: Understanding) -> bool:
    """ "What is Zurich's loss ratio?": answering with its premium would mislead."""
    return bool(unavailable_measures(understanding)) and not _HELD.search(
        understanding.question
    )


def unanswered_parts(
    understanding: Understanding,
    asked: Sequence[PlanStep],
    plan: ChatPlan,
    results: Sequence[StepResult],
) -> tuple[str, ...]:
    """Every part with no figure. ``asked`` is the planner's own steps: a companion
    figure a policy added is a bonus, and its absence is not worth mentioning."""
    parts = [p for p in plan.unanswered if not is_covered(p, results)]
    said = " ".join(parts).lower()
    parts += [m for m in unavailable_measures(understanding) if m.lower() not in said]
    wanted = {(s.name, s.group_by) for s in asked}
    for result in results:
        key = (result.step.name, result.step.group_by)
        if key in wanted and not has_answer(result):
            wanted.discard(key)
            if not any(
                (r.step.name, r.step.group_by) == key and has_answer(r) for r in results
            ):
                parts.append(step_label(result.step))
    return tuple(dict.fromkeys(parts))


def is_covered(part: str, results: Sequence[StepResult]) -> bool:
    """The planner gave up on a part ("rank") that a policy then computed."""
    labels = {TOOL_LABELS.get(r.step.name, "") for r in results if has_answer(r)}
    return " by " not in part and any(
        label and label in part.lower() for label in labels
    )


def has_answer(result: StepResult) -> bool:
    """Facts that answer something; a "latest year" lookup is never missed."""
    if not result.facts:
        return result.step.name.startswith("get_latest")
    return any(
        f.name not in HELPER_FACTS for f in result.facts
    ) or result.step.name.startswith("get_latest")


def step_label(step: PlanStep) -> str:
    """compute_rank by Product_Line -> "rank by product"."""
    label = TOOL_LABELS.get(
        step.name, step.name.replace("compute_", "").replace("_", " ")
    )
    cuts = ", ".join(column_label(c).lower() for c in step.group_by)
    return f"{label} by {cuts}" if cuts else label


def unanswered_note(parts: Sequence[str]) -> str:
    if not parts:
        return ""
    listed = parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} or {parts[-1]}"
    return f"I couldn't answer {listed}: there is no figure for that here."


def worth_trying_analyst(understanding: Understanding, parts: Sequence[str]) -> bool:
    """Not when the data itself lacks the measure: Analyst reads the same data."""
    missing = " ".join(unavailable_measures(understanding))
    return any(part not in missing for part in parts)


def unused_names_note(understanding: Understanding) -> str:
    """A name this dataset has no column for: say it was not applied as a filter."""
    unused = [
        mention.text
        for mention in understanding.entities
        if mention.text.strip() and not columns_for(understanding.flow, mention.kind)
    ]
    if not unused:
        return ""
    data = FLOW_LABELS.get(understanding.flow, understanding.flow).lower()
    listed = ", ".join(f"“{name}”" for name in dict.fromkeys(unused))
    return f"{listed} is not something the {data} data can be filtered by, so it was not applied."


def question_text(understanding: Understanding) -> str:
    return " ".join(
        (understanding.question, understanding.metric, *understanding.sub_questions)
    )
