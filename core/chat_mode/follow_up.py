"""A follow-up keeps the shape of the question it follows.

"Top 3 products for Zurich in Singapore" then "what about Hong Kong?" means the same
list for another market. The scope already carried over; the calculations did not, so the
answer came back as one total. Now a follow-up that only changes the scope re-runs the
previous calculations as they were, with no planning call, and any other follow-up tells
the planner what came before.
"""

from __future__ import annotations

import re
from dataclasses import replace

from core.chat_mode.contracts import (
    AskedShape,
    ChatMemory,
    ChatPlan,
    PlanStep,
    ResolvedScope,
    ScopeFilter,
    Understanding,
)
from core.chat_mode.period_views import names_view
from core.chat_mode.vocabulary import columns_for

_OPENERS = re.compile(
    r"^\s*(?:(?:ok|okay|so|now|then)[\s,]+)?"
    r"(?:and\b|what about|how about|same (?:for|in|but)|what if|now for|compared? (?:that |it )?(?:with|to))",
    re.IGNORECASE,
)
_ADDS = re.compile(
    r"\b(?:compared?|versus|vs\.?|against|alongside|add|include|together with|as well as)\b",
    re.IGNORECASE,
)
#: Words that carry no new ask, so "and what about ... then?" is still only a new scope.
_FILLER = frozenset(
    """a about add again against all alongside also and are as at but can compare compared
    could did do does for give going happened how i if in include instead is it just look
    looking market me now of ok okay on only please same see show so that the their them
    then these this those to too us versus vs was well were what whats which with would
    year years you""".split()
)


def lean_on_previous(understanding: Understanding, memory: ChatMemory) -> Understanding:
    """Trust the opening words over the model: "what about ..." always leans back.

    A follow-up with no measure of its own also stays on the previous data: "what about
    Hong Kong?" after a survey score is a survey question.
    """
    if memory.last_scope is None:
        return understanding
    leans = understanding.is_follow_up or bool(_OPENERS.match(understanding.question))
    understanding = replace(understanding, is_follow_up=leans)
    flow = memory.last_scope.flow
    fits = all(columns_for(flow, mention.kind) for mention in understanding.entities)
    if not fits or not changes_only_scope(understanding):
        return understanding
    return replace(understanding, flow=flow)


def carry_question(
    understanding: Understanding, previous: AskedShape | None
) -> Understanding:
    """A scope-only follow-up asks for the previous measure, and its peers, again."""
    if previous is None or not changes_only_scope(understanding):
        return understanding
    return replace(
        understanding,
        metric=previous.metric or understanding.metric,
        compares_survey=previous.compares_survey or understanding.compares_survey,
        mentions_peers=previous.mentions_peers or understanding.mentions_peers,
    )


def changes_only_scope(understanding: Understanding) -> bool:
    """See ``_names_only``. "Now month on month" changes the calculation, not the scope."""
    return not names_view(understanding.question) and _names_only(understanding)


def _names_only(understanding: Understanding) -> bool:
    """True when nothing is left of the question but names, a timeframe and filler."""
    if not understanding.is_follow_up or understanding.kind != "data_question":
        return False
    text = understanding.question.lower()
    named = [mention.text for mention in understanding.entities]
    for phrase in sorted([*named, understanding.time_phrase], key=len, reverse=True):
        if phrase.strip():
            text = text.replace(phrase.strip().lower(), " ")
    left = set(re.findall(r"[a-z]+", text.replace("'s", " ").replace("’s", " ")))
    return bool(named or understanding.time_phrase) and left <= _FILLER


def repeat_plan(
    understanding: Understanding, scope: ResolvedScope, previous: AskedShape | None
) -> ChatPlan | None:
    """The previous calculations, to run again under the new scope; None to plan afresh.

    A plan that needed two rounds is planned again: its second round was filtered to the
    names round one found, which are the wrong names for another market. So is a
    follow-up that names what the list was cut by ("top products", then "what about
    Property?") or several names at once, since those need a different cut.
    """
    if previous is None or previous.two_rounds or not previous.steps:
        return None
    if not changes_only_scope(understanding) or adds_to_previous(understanding):
        return None
    cuts = {column for step in previous.steps for column in step.group_by}
    asked = [f for f in scope.filters if f.source == "asked"]
    if any(len(f.values) > 1 or f.column in cuts for f in asked):
        return None
    return ChatPlan(steps=previous.steps)


def adds_to_previous(understanding: Understanding) -> bool:
    """ "Compare with Chubb" keeps the carrier already there; "what about Chubb" swaps."""
    return understanding.is_follow_up and bool(_ADDS.search(understanding.question))


def joined(before: ScopeFilter, added: ScopeFilter) -> ScopeFilter:
    values = tuple(dict.fromkeys((*before.values, *added.values)))
    asked_as = ", ".join(t for t in (before.asked_as, added.asked_as) if t)
    return replace(added, values=values, asked_as=asked_as)


def asked_shape(
    understanding: Understanding,
    steps: tuple[PlanStep, ...],
    two_rounds: bool,
    previous: AskedShape | None,
) -> AskedShape:
    """What to remember of this turn for the next one."""
    repeated = previous is not None and changes_only_scope(understanding)
    return AskedShape(
        topic=previous.topic if repeated else understanding.question,
        metric=understanding.metric,
        wants_list=understanding.wants_list,
        mentions_peers=understanding.mentions_peers,
        steps=steps,
        two_rounds=two_rounds,
        compares_survey=understanding.compares_survey,
    )


def question_in_context(question: str, shape: AskedShape | None) -> str:
    """The question as the writer should read it: "what about Japan?" needs its topic."""
    if shape is None or not shape.topic or shape.topic == question:
        return question
    return f'{question} (a follow-up to: "{shape.topic}")'


def describe_shape(shape: AskedShape) -> str:
    """The previous calculations in words, for the models."""
    steps = []
    for step in shape.steps:
        top = step.options.get("top_n")
        parts = [step.name, f"top {top}" if top else "", ", ".join(step.group_by)]
        steps.append(" / ".join(p for p in parts if p))
    return f"measure: {shape.metric}; calculations: {'; '.join(steps) or 'none'}"
