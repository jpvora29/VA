"""Follow-up questions inherit what the user did not restate.

"Premium for Chubb in Singapore in 2025" then "what about Hong Kong?" keeps Chubb
and 2025 and swaps the country; "compare with AXA" keeps Chubb beside it. Only a
follow-up inherits, and only within one flow: a survey question never borrows a premium
question's carrier column.
"""

from __future__ import annotations

from dataclasses import replace

from core.chat_mode.contracts import ResolvedScope, Understanding
from core.chat_mode.follow_up import adds_to_previous, joined


def carry_forward(
    prior: ResolvedScope | None,
    scope: ResolvedScope,
    understanding: Understanding,
) -> ResolvedScope:
    if prior is None or not understanding.is_follow_up or prior.flow != scope.flow:
        return scope
    restated = {f.kind for f in scope.filters} | {
        m.kind for m in (*scope.ambiguous, *scope.unmatched)
    }
    if adds_to_previous(understanding):
        before = {f.column: f for f in prior.filters}
        kept = tuple(
            joined(before[f.column], f) if f.column in before else f
            for f in scope.filters
        )
        scope = replace(scope, filters=kept)
    inherited = tuple(
        replace(f, source="inherited") for f in prior.filters if f.kind not in restated
    )
    period = scope.period
    if period is None and not understanding.time_phrase and prior.period is not None:
        period = replace(prior.period, source="inherited", note="")
    return replace(scope, filters=(*scope.filters, *inherited), period=period)
