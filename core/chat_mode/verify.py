"""Check a written answer before it is shown: every claim must agree with the facts.

Deterministic and cheap. It is not enough for a figure's digits to exist somewhere in
the facts. The figure must have the right unit ("$8.2M" is not "$8.2B"), belong to the
carrier, product or year the sentence gives it to, and rise or fall the way the fact
does. The text may not name a carrier or market the answer does not cover, or a year it
was not computed for. Each rule returns what is wrong in plain words, which is also what
the writer is told when it is asked to try again.

A claim is rejected only when it CONTRADICTS the facts. When a sentence does not say who
a figure belongs to, it passes. Peer names the redactor hid are scrubbed from the prose
as a last line of defence.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from core.agents.common.peer_privacy import PeerRedactor
from core.chat_mode.claims import (
    PERCENT,
    PLAIN,
    POINTS,
    YEAR,
    Figure,
    Name,
    figures_in,
    is_compared_with,
    owner_of,
    sentences,
    years_in,
)
from core.chat_mode.contracts import ResolvedScope
from core.chat_mode.fact_sheet import YEAR_OWNER, Evidence, FactSheet, build_fact_sheet
from core.chat_mode.figures import FactLine

#: Small counts ("the top 3", "2 markets") are safe to say without a fact. Only bare
#: numbers: "#3" and "3%" are claims.
_SMALL_COUNT = 10

_UP = r"rose|rising|rises?|risen|up|grew|grows?|grown|growing|growth|increas\w*|gain\w*|climb\w*|jump\w*|expand\w*|higher"
_DOWN = r"fell|fall(?:s|ing|en)?|down|declin\w*|decreas\w*|drop\w*|shrank|shrunk|shrink\w*|contract(?:ed|ion|ing)|reduc\w*|lower|negative"
_DIRECTION = re.compile(rf"\b(?:(?P<up>{_UP})|(?P<down>{_DOWN}))\b", re.IGNORECASE)
#: Verbs that claim a movement on their own, with or without a percentage.
_MOVED_UP = re.compile(r"\b(?:rose|grew|increased|climbed|jumped)\b", re.IGNORECASE)
_MOVED_DOWN = re.compile(
    r"\b(?:fell|declined|decreased|dropped|shrank)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class VerifyOutcome:
    ok: bool
    text: str
    #: What contradicts the facts, in words the writer can act on.
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Reading:
    """One sentence, read: its figures and the known names in it."""

    text: str
    figures: tuple[Figure, ...]
    names: tuple[Name, ...]


Rule = Callable[[Reading, FactSheet], Iterable[str]]


def verify_answer(
    text: str,
    lines: Sequence[FactLine],
    scope: ResolvedScope,
    redactor: PeerRedactor,
    known_names: Mapping[str, Sequence[str]] | None = None,
) -> VerifyOutcome:
    """``known_names`` is every stored carrier and market, to spot one that is not covered."""
    scrubbed = redactor.text(text)
    sheet = build_fact_sheet(lines, scope, known_names or {})
    problems: list[str] = []
    for sentence in sentences(scrubbed):
        reading = read_sentence(sentence, sheet)
        problems.extend(p for rule in RULES for p in rule(reading, sheet))
    return VerifyOutcome(
        ok=bool(scrubbed.strip()) and not problems,
        text=scrubbed,
        problems=tuple(dict.fromkeys(problems)),
    )


def read_sentence(sentence: str, sheet: FactSheet) -> Reading:
    return Reading(
        text=sentence,
        figures=tuple(figures_in(sentence)),
        names=tuple(sheet.names.read(sentence)),
    )


# ── The rules ───────────────────────────────────────────────────────────────


def check_figures_exist(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """Every figure is a computed one, in the same unit."""
    inside_names = [(name.start, name.end) for name in reading.names]
    for figure in reading.figures:
        if any(start <= figure.start < end for start, end in inside_names):
            continue
        if not matching(figure, sheet) and not is_plain_count(figure, sheet):
            yield f"{figure.text} is not one of the facts"


def check_owners(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """A figure is given to the carrier, product, year or peer set it was computed for."""
    for figure in reading.figures:
        found = matching(figure, sheet)
        for column in {c for e in found for c in e.owners}:
            if any(column not in e.owners for e in found):
                continue  # one reading of this figure is a total, so nobody is wrong
            right = {e.owners[column] for e in found}
            named = owner_of(
                figure, reading.text, reading.figures, owners_named(reading, column)
            )
            if named and not named & right:
                yield (
                    f"{figure.text} is the figure for {_list(right)}, "
                    f"not {_list(named)}"
                )


def check_direction(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """A percentage that rose in the facts is not written as a fall, or the reverse."""
    for figure in reading.figures:
        found = matching(figure, sheet)
        signs = {e.sign for e in found}
        if figure.unit not in {PERCENT, POINTS} or len(signs) != 1 or 0 in signs:
            continue
        actual = signs.pop()
        if (figure.sign or direction_said(figure, reading)) != actual:
            yield f"{figure.text} was {_movement(actual)}"


def check_movement(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """ "Premium fell" needs a fact that fell, even when no percentage is quoted."""
    signs = {e.sign for e in sheet.evidence if e.sign}
    years = {e.owners.get(YEAR_OWNER) for e in sheet.evidence}
    if not signs and len(years) > 1:
        return  # a series by year: the table itself shows the movement
    for moved, sign in ((_MOVED_UP, 1), (_MOVED_DOWN, -1)):
        match = moved.search(reading.text)
        if match and sign not in signs:
            yield f'"{match.group(0)}" is not supported by the facts'


def check_coverage(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """No carrier or market is named that the answer was not computed for."""
    for name in reading.names:
        uncovered = [
            column
            for column, value in name.meanings
            if column in sheet.covered and value not in sheet.covered[column]
        ]
        if uncovered and len(uncovered) == len(name.meanings):
            yield f"the facts do not cover {name.text}"


def check_years(reading: Reading, sheet: FactSheet) -> Iterable[str]:
    """Figures are dated by the years they cover; the year before is only compared with."""
    for match in YEAR.finditer(reading.text):
        year = match.group(0)
        if year in sheet.years:
            continue
        compared = is_compared_with(reading.text, match.start())
        if not (compared and year in sheet.prior_years):
            yield f"the facts are not for {year}"


RULES: tuple[Rule, ...] = (
    check_figures_exist,
    check_owners,
    check_direction,
    check_movement,
    check_coverage,
    check_years,
)


def matching(figure: Figure, sheet: FactSheet) -> list[Evidence]:
    return [
        e
        for e in sheet.evidence
        if e.unit == figure.unit and _same(e.number, figure.number)
    ]


def is_plain_count(figure: Figure, sheet: FactSheet) -> bool:
    if figure.unit != PLAIN:
        return False
    small = figure.number.is_integer() and 0 < figure.number <= _SMALL_COUNT
    return small or figure.number in sheet.plain_numbers


def owners_named(
    reading: Reading, column: str
) -> list[tuple[frozenset[str], int, int]]:
    if column == YEAR_OWNER:
        return [
            (frozenset({y}), start, end) for y, start, end in years_in(reading.text)
        ]
    return [
        (n.values(column), n.start, n.end) for n in reading.names if n.values(column)
    ]


def direction_said(figure: Figure, reading: Reading) -> int:
    """+1 or -1 from the words around a figure; an unsigned figure reads as a rise."""
    previous = max((f.end for f in reading.figures if f.end <= figure.start), default=0)
    following = min(
        (f.start for f in reading.figures if f.start >= figure.end),
        default=len(reading.text),
    )
    before = list(_DIRECTION.finditer(reading.text[previous : figure.start]))
    after = _DIRECTION.search(reading.text[figure.end : following])
    earlier = list(_DIRECTION.finditer(reading.text[:previous]))
    said = before[-1] if before else after or (earlier[-1] if earlier else None)
    return -1 if said is not None and said["down"] else 1


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def _list(values: Iterable[str]) -> str:
    return " and ".join(sorted(values))


def _movement(sign: int) -> str:
    return "a rise" if sign > 0 else "a fall"
