"""Contracts to JSON-safe dicts and back, for the conversation blob.

The chat transcript is stored as JSON, and so is Chat mode's memory: the last
few resolved scopes, and a clarification waiting for its answer.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from core.chat_mode.contracts import (
    AskedShape,
    Clarification,
    EntityMention,
    OpenMention,
    PlanStep,
    ResolvedPeriod,
    ResolvedScope,
    ScopeFilter,
    Understanding,
)


def to_dict(value: Any) -> dict[str, Any] | None:
    return asdict(value) if value is not None else None


def scope_from_dict(data: dict[str, Any] | None) -> ResolvedScope | None:
    if not data:
        return None
    return ResolvedScope(
        flow=data.get("flow", "gpr"),
        filters=tuple(_scope_filter(f) for f in data.get("filters") or ()),
        period=period_from_dict(data.get("period")),
        ambiguous=tuple(_open_mention(m) for m in data.get("ambiguous") or ()),
        unmatched=tuple(_open_mention(m) for m in data.get("unmatched") or ()),
        settled=tuple(data.get("settled") or ()),
        skipped=tuple(data.get("skipped") or ()),
    )


def period_from_dict(data: dict[str, Any] | None) -> ResolvedPeriod | None:
    if not data:
        return None
    return ResolvedPeriod(
        **{**data, "years": tuple(int(y) for y in data.get("years") or ())}
    )


def understanding_from_dict(data: dict[str, Any] | None) -> Understanding | None:
    if not data:
        return None
    return Understanding(
        **{
            **data,
            "entities": tuple(EntityMention(**e) for e in data.get("entities") or ()),
            "sub_questions": tuple(data.get("sub_questions") or ()),
            "period_views": tuple(data.get("period_views") or ()),
            "clarify_options": tuple(data.get("clarify_options") or ()),
        }
    )


def clarification_from_dict(data: dict[str, Any] | None) -> Clarification | None:
    if not data:
        return None
    return Clarification(**{**data, "options": tuple(data.get("options") or ())})


def asked_from_dict(data: dict[str, Any] | None) -> AskedShape | None:
    if not data:
        return None
    return AskedShape(**{**data, "steps": tuple(map(_step, data.get("steps") or ()))})


def _step(data: dict[str, Any]) -> PlanStep:
    return PlanStep(**{**data, "group_by": tuple(data.get("group_by") or ())})


def _scope_filter(data: dict[str, Any]) -> ScopeFilter:
    return ScopeFilter(**{**data, "values": tuple(data.get("values") or ())})


def _open_mention(data: dict[str, Any]) -> OpenMention:
    return OpenMention(**{**data, "options": tuple(data.get("options") or ())})
