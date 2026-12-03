"""Turn a resolved scope into the filters the analytics tools take.

The scope is the single source of truth for carrier, market, product and period.
Tools that compare periods (YoY, contribution, change) also need the prior year,
so they get it here, never from the model.
"""

from __future__ import annotations

from typing import Any

from core.analytics.periods import THROUGH_KEY, PeriodsThrough
from core.analytics.sql import flow_spec
from core.chat_mode.contracts import ResolvedScope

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


def year_column(flow: str) -> str:
    return str(flow_spec(flow).date_columns.get("year") or "")


def query_filters(scope: ResolvedScope, tool_name: str) -> dict[str, Any]:
    filters: dict[str, Any] = {f.column: _one_or_many(f.values) for f in scope.filters}
    period = scope.period
    if period is None or not period.years:
        return filters
    years = period.years
    if tool_name in COMPARISON_TOOLS and len(years) == 1:
        years = (years[0] - 1, years[0])
    column = year_column(scope.flow)
    if column:
        filters[column] = _one_or_many(years)
    if period.grain and period.last:
        filters[THROUGH_KEY] = PeriodsThrough(
            period.grain, period.last, period.first or 1
        )
    return filters


def _one_or_many(values: tuple[Any, ...]) -> Any:
    return values[0] if len(values) == 1 else list(values)
