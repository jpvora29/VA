"""Check a written answer before it is shown: every number must come from a fact.

Deterministic and cheap. A figure is allowed when it appears in a fact's
formatted value, in a fact's cut (a year, a rank), in the timeframe, or in the
table. Anything else is an invented number and fails the draft. Peer names the
redactor hid are scrubbed from the prose as a last line of defence.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from core.agents.common.peer_privacy import PeerRedactor
from core.chat_mode.contracts import AnswerBody, ResolvedScope
from core.chat_mode.figures import FactLine

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
#: Small counts ("the top 3", "2 markets") are safe to say without a fact.
_SMALL_COUNT = 10


@dataclass(frozen=True)
class VerifyOutcome:
    ok: bool
    text: str
    unsupported: tuple[str, ...] = ()


def verify_answer(
    text: str,
    lines: Sequence[FactLine],
    scope: ResolvedScope,
    body: AnswerBody,
    redactor: PeerRedactor,
) -> VerifyOutcome:
    scrubbed = redactor.text(text)
    allowed = allowed_numbers(lines, scope, body)
    unsupported = tuple(n for n in numbers_in(scrubbed) if not is_allowed(n, allowed))
    return VerifyOutcome(
        ok=bool(scrubbed.strip()) and not unsupported,
        text=scrubbed,
        unsupported=unsupported,
    )


def numbers_in(text: str) -> list[str]:
    return [_canonical(m) for m in _NUMBER.findall(text or "")]


def allowed_numbers(
    lines: Sequence[FactLine], scope: ResolvedScope, body: AnswerBody
) -> set[str]:
    sources: list[str] = []
    for line in lines:
        sources.append(line.value)
        sources.extend(str(v) for v in line.dims.values())
    if scope.period is not None:
        sources.append(scope.period.label)
        sources.extend(str(y) for y in scope.period.years)
        # A growth sentence names the year it compares with ("up 7% on 2024").
        sources.extend(str(y - 1) for y in scope.period.years)
    sources.extend(_body_text(body))
    return {n for source in sources for n in numbers_in(source)}


def is_allowed(number: str, allowed: set[str]) -> bool:
    if number in allowed:
        return True
    try:
        value = float(number)
    except ValueError:
        return False
    return value.is_integer() and 0 < value <= _SMALL_COUNT


def _body_text(body: AnswerBody) -> Iterable[str]:
    if body.kpi is not None:
        yield body.kpi.value
        yield body.kpi.delta
    for row in body.rows:
        yield from row.values()


def _canonical(number: str) -> str:
    text = number.replace(",", "")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text
