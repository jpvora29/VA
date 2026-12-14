"""Turn a resolved scope into the filters the analytics tools take.

The scope is the single source of truth for carrier, market, product and period.
Tools that compare periods (YoY, contribution, change) also need the prior year,
so they get it here, never from the model.
"""

from __future__ import annotations

from typing import Any

from core.analytics.periods import THROUGH_KEY, PeriodsThrough
from core.analytics.sql import flow_spec
from core.chat_mode.contracts import ResolvedScope, ScopeFilter

#: Tools that read across years and need the prior year in scope.
COMPARISON_TOOLS = frozenset(
    {
        "compute_yoy",
        "compute_yoy_to_date",
        "compute_contribution",
        "compute_aligned_periods",
        "compute_period_change",
    }
)


#: Tools that place one entity among all the others. A filter on the ranked column
#: picks whose row to show (``execute.keep_named_entities``); it must not narrow
#: the field being ranked, or every carrier is "#1 of 1".
MARKET_TOOLS = frozenset({"compute_rank"})


def year_column(flow: str) -> str:
    return str(flow_spec(flow).date_columns.get("year") or "")


def ranked_column(flow: str, rank_by: str = "") -> str:
    """The column a rank orders: ``rank_by`` when given, else the carrier column."""
    return rank_by or str(flow_spec(flow).entity_columns.get("carrier") or "")


def names_ranked_entity(f: ScopeFilter, rank_by: str = "") -> bool:
    """True when this scope filter names an entity of the ranked column."""
    return f.column == rank_by if rank_by else f.kind == "carrier"


def query_filters(
    scope: ResolvedScope, tool_name: str, rank_by: str = ""
) -> dict[str, Any]:
    filters: dict[str, Any] = {
        f.column: _one_or_many(f.values)
        for f in scope.filters
        if not (tool_name in MARKET_TOOLS and names_ranked_entity(f, rank_by))
    }
    period = scope.period
    if period is None or not period.years:
        return filters
    years = comparison_years(period.years, tool_name)
    column = year_column(scope.flow)
    if column:
        filters[column] = _one_or_many(years)
    if period.grain and period.last:
        filters[THROUGH_KEY] = PeriodsThrough(
            period.grain, period.last, period.first or 1
        )
    return filters


def comparison_years(years: tuple[int, ...], tool_name: str) -> tuple[int, ...]:
    """The years a call reads: a comparison also needs the year before the first.

    "Growth over 2023-2025" must show 2023's growth too, so YoY reads 2022 as well.
    The other comparison tools compare the span they are given, so only a single
    year is widened for them.
    """
    if tool_name not in COMPARISON_TOOLS:
        return years
    if len(years) == 1 or tool_name == "compute_yoy":
        return (min(years) - 1, *years)
    return years


def _one_or_many(values: tuple[Any, ...]) -> Any:
    return values[0] if len(values) == 1 else list(values)
