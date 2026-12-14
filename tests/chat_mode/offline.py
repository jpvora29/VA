"""An offline Chat mode for the browser fixture: keyword rules stand in for the models.

Only the three model calls are faked. Mapping, clarification, policies, the
analytics tools, shape, verification and transparency all run for real against
the fixture warehouse. The writer is left unavailable on purpose, so answers use
the templated sentence, which is enough to check layout and wiring.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date
from types import SimpleNamespace
from typing import Any

from core.chat_mode.contracts import ChatDeps
from core.chat_mode.deps import data_coverage
from tests.chat_mode.fakes import (
    MemoryPrefs,
    fixture_matcher,
    fixture_values,
    understanding,
)

_CARRIERS = ("aig", "axa", "generali", "chubb", "swiss")
_COUNTRIES = {
    "singapore": "Singapore",
    "sg": "SG",
    "hong kong": "Hong Kong",
    "hk": "HK",
    "china": "China",
    "canada": "Canada",
}


def question_of(messages: Sequence[Any]) -> str:
    text = str(getattr(messages[-1], "content", ""))
    match = re.search(r"\[QUESTION\][^\n]*\n(.*?)(?:\n\n\[|\Z)", text, re.S)
    return (match.group(1) if match else text).strip()


def read_question(question: str) -> dict[str, Any]:
    """A keyword reading of the question, shaped like the Understand model's answer."""
    q = question.lower()
    if "failure" in q:
        raise RuntimeError("Intentional fixture failure")
    if re.search(r"\b(hi|hello|hey)\b", q) and len(q) < 20:
        return understanding(kind="greeting")
    if q.startswith("remember"):
        country = next((v for k, v in _COUNTRIES.items() if k in q), "")
        return understanding(
            kind="set_preference", preference_slot="country", preference_value=country
        )
    if "forget" in q:
        return understanding(kind="clear_preferences")
    entities = [
        {"kind": "carrier", "text": c} for c in _CARRIERS if re.search(rf"\b{c}\b", q)
    ]
    entities += [
        {"kind": "country", "text": v}
        for k, v in _COUNTRIES.items()
        if re.search(rf"\b{k}\b", q)
    ]
    years = re.findall(r"\b20\d{2}\b", q)
    time_phrase = " ".join(years) or next(
        (p for p in ("this year", "last year", "this quarter", "recently") if p in q),
        "",
    )
    return understanding(
        entities=entities,
        time_phrase=time_phrase,
        metric="yoy growth"
        if "growth" in q
        else "performance"
        if re.search(r"perform|doing", q)
        else "premium",
        wants_list=bool(re.search(r"\btop\b|\bby product\b|\blist\b|\btable\b", q)),
        is_follow_up=q.startswith(("what about", "and ", "how about")),
        mentions_peers="peer" in q,
        mentions_own_carrier=bool(re.search(r"\b(?:we|our|my)\b", q)),
    )


def plan_for(question: str) -> list[dict[str, Any]]:
    q = question.lower()
    if "client" in q or "account" in q:
        return [
            {
                "name": "compute_breakdown",
                "metric": "premium",
                "group_by": ["CLIENT_NAME"],
                "top_n": 5,
            }
        ]
    top_products = re.search(r"top (\d+) products", q)
    if top_products:
        return [
            {
                "name": "compute_breakdown",
                "metric": "premium",
                "group_by": ["Product_Line"],
                "top_n": int(top_products.group(1)),
            }
        ]
    if "top" in q:
        return [
            {
                "name": "compute_breakdown",
                "metric": "premium",
                "group_by": ["Carrier_Group"],
                "top_n": 5,
            }
        ]
    if "by product" in q:
        return [
            {
                "name": "compute_breakdown",
                "metric": "premium",
                "group_by": ["Product_Line"],
            }
        ]
    calls = [{"name": "compute_breakdown", "metric": "premium"}]
    if "growth" in q:
        calls.append({"name": "compute_yoy", "metric": "premium"})
    return calls


class OfflineUnderstand:
    def with_structured_output(
        self, model: Any, method: Any = None, include_raw: bool = False
    ) -> Any:
        self._model = model
        return self

    def invoke(self, messages: Sequence[Any]) -> dict[str, Any]:
        answer = read_question(question_of(messages))
        return {"parsed": self._model(**answer), "raw": None, "parsing_error": None}


class OfflinePlanner:
    def bind_tools(self, schemas: Any) -> OfflinePlanner:
        return self

    def invoke(self, messages: Sequence[Any]) -> Any:
        text = str(getattr(messages[-1], "content", ""))
        question = text.splitlines()[0].removeprefix("Question: ")
        calls = plan_for(question)
        return SimpleNamespace(
            tool_calls=[{"name": c.pop("name"), "args": c} for c in calls]
        )


class UnavailableWriter:
    def with_structured_output(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("No writer in the offline fixture; the template answers.")


def offline_chat_deps_factory(engine: Any, *, day: date = date(2026, 11, 29)):
    prefs = MemoryPrefs()
    values = fixture_values(engine)

    def factory(*, callbacks: Sequence[Any] = (), on_step: Any = None) -> ChatDeps:
        return ChatDeps(
            today=lambda: day,
            matcher=fixture_matcher(values),
            values=values,
            coverage=lambda flow: data_coverage(flow, engine=engine),
            prefs=prefs,
            engine=engine,
            understand_client=OfflineUnderstand(),
            planner_client=OfflinePlanner(),
            writer_client=UnavailableWriter(),
            on_step=on_step or (lambda _step: None),
        )

    return factory
