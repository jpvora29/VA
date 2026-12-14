"""The filters and timeframe shown under every answer, built from the scope.

Never written by the model, so the strip always says exactly what the numbers
were computed under, and where each value came from: asked, carried over from
the last question, a saved preference, or a default.
"""

from __future__ import annotations

from core.chat_mode.contracts import (
    FilterLine,
    ResolvedScope,
    Transparency,
    Understanding,
)
from core.chat_mode.period_table import STYLES
from core.chat_mode.vocabulary import FLOW_LABELS, columns_for, kind_label

#: Shown as "All …" when the question set no filter of that kind.
_ALWAYS_SHOWN = (("carrier", "All carriers"), ("country", "All markets"))

_PERIOD_SOURCE_NOTES = {
    "inherited": "Timeframe carried over from your previous question.",
    "preference": "Timeframe from your saved preferences.",
}


def describe_scope(
    scope: ResolvedScope, understanding: Understanding | None, *extra_notes: str
) -> Transparency:
    return Transparency(
        filters=filter_lines(scope),
        measure=measure_text(scope, understanding),
        timeframe=scope.period.label if scope.period else "All years in the data",
        notes=(
            *period_notes(scope),
            *skipped_notes(scope),
            *(n for n in extra_notes if n),
        ),
    )


def filter_lines(scope: ResolvedScope) -> tuple[FilterLine, ...]:
    lines = [
        FilterLine(kind_label(f.kind), ", ".join(f.values), f.source)
        for f in scope.filters
    ]
    for kind, everything in _ALWAYS_SHOWN:
        covered = scope.has_kind(kind) or (
            kind == "country" and scope.has_kind("region")
        )
        if not covered and columns_for(scope.flow, kind):
            lines.append(FilterLine(kind_label(kind), everything, "default"))
    return tuple(lines)


def measure_text(scope: ResolvedScope, understanding: Understanding | None) -> str:
    if understanding is not None and understanding.compares_survey:
        return "Premium and survey score · Premium and Survey data"
    if understanding is not None and understanding.period_views:
        views = ", ".join(STYLES[v].title.lower() for v in understanding.period_views)
        return f"Premium, {views} · Premium data"
    metric = (understanding.metric if understanding else "") or "premium"
    dataset = FLOW_LABELS.get(scope.flow, scope.flow)
    return f"{metric[:1].upper()}{metric[1:]} · {dataset} data"


def skipped_notes(scope: ResolvedScope) -> tuple[str, ...]:
    """A name the user skipped is not in the figures, so the strip says so."""
    return tuple(
        f"“{name}” was skipped, so it was not applied as a filter."
        for name in scope.skipped
        if name
    )


def period_notes(scope: ResolvedScope) -> tuple[str, ...]:
    period = scope.period
    if period is None:
        return ()
    notes = [_PERIOD_SOURCE_NOTES.get(period.source, ""), period.note]
    return tuple(n for n in notes if n)
