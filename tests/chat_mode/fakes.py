"""Fakes for Chat mode tests: scripted models, a fixture warehouse, an in-memory preference store."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace
from typing import Any

from rapidfuzz import fuzz, process

from core.chat_mode.contracts import ChatDeps
from core.chat_mode.deps import data_coverage


class _Raw:
    usage_metadata = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def understanding(**fields: Any) -> dict[str, Any]:
    """A full Understand answer; tests override only what they care about."""
    base = {
        "kind": "data_question",
        "flow": "gpr",
        "metric": "premium",
        "entities": [],
        "time_phrase": "",
        "is_follow_up": False,
        "mentions_own_carrier": False,
        "mentions_peers": False,
        "wants_list": False,
        "compares_survey": False,
        "sub_questions": [],
        "clarify_question": "",
        "clarify_options": [],
        "preference_slot": "",
        "preference_value": "",
    }
    return {**base, **fields}


class StructuredModel:
    """Answers each structured-output call with the next scripted answer."""

    def __init__(self, answers: Sequence[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.calls: list[Any] = []
        self._schema: Any = None

    def with_structured_output(
        self, model: Any, method: Any = None, include_raw: bool = False
    ) -> StructuredModel:
        self._schema = model
        return self

    def invoke(self, messages: Any) -> dict[str, Any]:
        self.calls.append(messages)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"parsed": self._schema(**answer), "raw": _Raw(), "parsing_error": None}


class ToolModel:
    """Returns one scripted round of tool calls per invoke."""

    def __init__(self, rounds: Sequence[Sequence[dict[str, Any]]]) -> None:
        self.rounds = [list(r) for r in rounds]
        self.calls: list[Any] = []

    def bind_tools(self, schemas: Any) -> ToolModel:
        self.schemas = schemas
        return self

    def invoke(self, messages: Any) -> Any:
        self.calls.append(messages)
        calls = self.rounds.pop(0) if self.rounds else []
        return SimpleNamespace(
            tool_calls=[
                {"name": c["name"], "args": {k: v for k, v in c.items() if k != "name"}}
                for c in calls
            ],
            usage_metadata=_Raw.usage_metadata,
        )


@dataclass
class MemoryPrefs:
    saved: dict[Any, dict[str, str]] = field(default_factory=dict)

    def load(self, user_id: Any) -> dict[str, str]:
        return dict(self.saved.get(user_id, {}))

    def save(self, user_id: Any, slot: str, value: str) -> None:
        self.saved.setdefault(user_id, {})[f"chat.pref.{slot}"] = value

    def clear(self, user_id: Any) -> None:
        self.saved.pop(user_id, None)


def fixture_values(engine: Any):
    """Stored values straight from the fixture warehouse."""
    from sqlalchemy import text

    tables = {"gpr": "GPR", "survey": "Carriers"}

    def values(flow: str, column: str) -> list[str]:
        try:
            with engine.connect() as conn:
                rows = conn.execute(
                    text(
                        f'SELECT DISTINCT "{column}" FROM {tables[flow]} '
                        f'WHERE "{column}" IS NOT NULL'
                    )
                )
                return sorted(str(r[0]) for r in rows)
        except Exception:
            return []

    return values


def fixture_matcher(values):
    """Exact, then alias, then fuzzy — the same order as the production matcher."""
    from core.registry.loader import get_flow_registry

    def match(flow: str, column: str, term: str) -> list[str]:
        pool = values(flow, column)
        spec = get_flow_registry().get(flow)
        term = (spec.canonical_value(column, term) if spec else None) or term
        exact = [v for v in pool if v.lower() == term.lower()]
        if exact:
            return exact
        found = process.extract(
            term, pool, scorer=fuzz.WRatio, limit=4, score_cutoff=85
        )
        return [choice for choice, _score, _i in found]

    return match


def fixture_deps(
    engine: Any,
    *,
    understand: Sequence[dict[str, Any]] = (),
    plans: Sequence[Sequence[dict[str, Any]]] = (),
    writes: Sequence[str] = ("",),
    prefs: MemoryPrefs | None = None,
    day: date = date(2026, 11, 29),
) -> ChatDeps:
    values = fixture_values(engine)
    return ChatDeps(
        today=lambda: day,
        matcher=fixture_matcher(values),
        values=values,
        coverage=lambda flow: data_coverage(flow, engine=engine),
        prefs=prefs or MemoryPrefs(),
        engine=engine,
        understand_client=StructuredModel(list(understand) or [understanding()]),
        planner_client=ToolModel(plans),
        writer_client=StructuredModel([{"answer": w} for w in writes]),
    )
