"""A small hand-made book, and one conversation over it, for the end-to-end tests.

The model calls are scripted. The chat state goes through JSON between turns, as it does
when the transcript is saved, so a field that does not survive storage fails here.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

from core.chat_mode.contracts import ChatRequest, ChatResult
from core.chat_mode.memory import next_chat_state, pending_of
from core.chat_mode.pipeline import answer_chat_question, resume_after_clarification
from tests.chat_mode.fakes import fixture_deps, understanding

ROWS = [
    # carrier, country, product line, industry, year, premium in millions
    ("ZURICH", "Singapore", "Property", "Energy", 2025, 40),
    ("ZURICH", "Singapore", "Marine", "Retail", 2025, 30),
    ("ZURICH", "Singapore", "Cyber", "Retail", 2025, 20),
    ("ZURICH", "Singapore", "Energy", "Energy", 2025, 10),
    ("ZURICH", "Singapore", "Property", "Energy", 2024, 35),
    ("ZURICH", "Hong Kong", "Cyber", "Retail", 2025, 9),
    ("ZURICH", "Hong Kong", "Property", "Retail", 2025, 8),
    ("ZURICH", "Hong Kong", "Marine", "Retail", 2025, 7),
    ("ZURICH", "Hong Kong", "Energy", "Energy", 2025, 6),
    ("CHUBB", "Singapore", "Property", "Energy", 2025, 90),
    ("CHUBB", "Japan", "Property", "Energy", 2025, 50),
]


def make_book() -> Any:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE GPR (Carrier_Group TEXT, Country TEXT, Product_Line TEXT, "
                "SIC_Major_Class TEXT, Year INTEGER, Premium REAL, Billing_Date TEXT)"
            )
        )
        for carrier, country, product, industry, year, millions in ROWS:
            conn.execute(
                text("INSERT INTO GPR VALUES (:c, :m, :p, :i, :y, :v, :d)"),
                {
                    "c": carrier,
                    "m": country,
                    "p": product,
                    "i": industry,
                    "y": year,
                    "v": millions * 1e6,
                    "d": f"{year}-12-15",
                },
            )
    return engine


def name(kind: str, value: str) -> dict[str, str]:
    return {"kind": kind, "text": value}


def premium(**args: Any) -> dict[str, Any]:
    return {"name": "compute_breakdown", "metric": "premium", **args}


class Conversation:
    """Asks in order, carrying the stored state from one turn to the next."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.state: dict[str, Any] = {}
        self.deps: Any = None

    def ask(self, question: str, *names: dict, plan: tuple = (), **read: Any):
        self.deps = fixture_deps(
            self.engine,
            understand=[understanding(entities=list(names), **read)],
            plans=[plan],
        )
        request = ChatRequest(question, user_id=1, chat_state=self.state)
        return self._keep(question, answer_chat_question(request, self.deps))

    def reply(self, answer: str) -> ChatResult:
        question, clarification, understood, scope = pending_of(self.state)
        request = ChatRequest(question, user_id=1, chat_state=self.state)
        result = resume_after_clarification(
            request, self.deps, understood, scope, clarification, answer
        )
        return self._keep(question, result)

    def _keep(self, question: str, result: ChatResult) -> ChatResult:
        state = next_chat_state(self.state, question, result)
        self.state = json.loads(json.dumps(state))
        return result

    @property
    def planner_was_called(self) -> bool:
        return bool(self.deps.planner_client.calls)

    @property
    def planner_message(self) -> str:
        return str(self.deps.planner_client.calls[0][-1].content)


def shown_filters(result: ChatResult) -> dict[str, str]:
    return {line.label: line.value for line in result.transparency.filters}
