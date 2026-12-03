"""The production wiring for Chat mode: real matcher, warehouse, clock and models.

``make_chat_deps`` is the one factory the UI calls. Tests and the browser fixture
build their own ``ChatDeps`` instead.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

from core.analytics.types import PrimitiveArgs
from core.chat_mode.clock import today
from core.chat_mode.contracts import ChatDeps, DataCoverage
from core.chat_mode.memory import ProfilePreferenceStore


def stored_values(flow: str, column: str) -> list[str]:
    """Every stored value of a column: the registry's list, else a DISTINCT query."""
    from core.mcp.tools import get_distinct_values, get_valid_values

    listed = get_valid_values(flow).get(column)
    return [str(v) for v in listed] if listed else get_distinct_values(flow, column)


def match_values(flow: str, column: str, term: str) -> list[str]:
    from core.mcp.tools import match_column_values

    return match_column_values(flow, column, term)


def data_coverage(flow: str, *, engine: Any = None) -> DataCoverage | None:
    """How far the data reaches: the latest month for premium, the latest year for survey."""
    from core.analytics.library import get_latest_quarter, get_latest_year

    args = PrimitiveArgs(flow=flow, metric="", group_by=(), filters={})
    if flow == "gpr":
        facts = get_latest_quarter(args, grain="month", engine=engine)
        if facts:
            dims = facts[0].dims
            return DataCoverage(
                latest_year=int(dims["year"]),
                grain="month",
                latest_position=int(dims["month"]),
            )
    facts = get_latest_year(args, engine=engine)
    return DataCoverage(latest_year=int(facts[0].value)) if facts else None


class MeteredClient:
    """A chat model whose structured-output and tool-bound forms keep the turn's meter.

    ``with_config(callbacks=...)`` on the model alone is lost once
    ``with_structured_output`` or ``bind_tools`` builds a new runnable, so the
    callbacks are attached to that new runnable instead.
    """

    def __init__(self, client: Any, callbacks: Sequence[Any]) -> None:
        self._client = client
        self._callbacks = list(callbacks)

    def with_structured_output(self, *args: Any, **kwargs: Any) -> Any:
        return self._client.with_structured_output(*args, **kwargs).with_config(
            callbacks=self._callbacks
        )

    def bind_tools(self, *args: Any, **kwargs: Any) -> Any:
        return self._client.bind_tools(*args, **kwargs).with_config(
            callbacks=self._callbacks
        )


def metered_client(tier: str, callbacks: Sequence[Any]) -> Any:
    """The tier's chat model, with the turn's usage meter attached."""
    from core.llm.predict import tier_client

    return MeteredClient(tier_client(tier), callbacks)


def make_chat_deps(
    *,
    callbacks: Sequence[Any] = (),
    engine: Any = None,
    on_step: Callable[[str], None] = lambda _step: None,
) -> ChatDeps:
    return ChatDeps(
        today=today,
        matcher=match_values,
        values=stored_values,
        coverage=partial(data_coverage, engine=engine),
        prefs=ProfilePreferenceStore(),
        engine=engine,
        understand_client=metered_client("balanced", callbacks) if callbacks else None,
        planner_client=metered_client("balanced", callbacks) if callbacks else None,
        writer_client=metered_client("balanced", callbacks) if callbacks else None,
        on_step=on_step,
    )
