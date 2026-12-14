"""What the computed facts support, read once, for ``verify`` to compare prose with.

Each fact becomes evidence: a number with its unit, whether it rose or fell, and who it
belongs to (a carrier, a product, a year, or the peer set). The sheet also knows every
name the answer covers, spelled the ways people write it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from core.analytics import columns
from core.chat_mode.claims import PERCENT, PLAIN, POINTS, YEAR, NameReader, figures_in
from core.chat_mode.contracts import ResolvedScope
from core.chat_mode.figures import FactLine
from core.chat_mode.vocabulary import columns_for

#: The pseudo-columns a figure can also belong to, beside the real ones.
YEAR_OWNER = "(year)"
PEER_OWNER = "(peers)"
_PEERS = "the peer average"
_PEER_WORDS = ("peer average", "peers average", "average peer", "peers", "peer")

_YEAR_KEYS = frozenset({"year", "survey_year"})
#: Dims that describe how a fact was computed, not what it is about.
_HELPER_DIMS = frozenset(
    {
        "through",
        "grain",
        "position",
        "coverage",
        "comparable",
        "presence",
        "scope",
        "window",
        "peers",
        "prior_year",
        "percent",
        "contribution_pp",
    }
)


@dataclass(frozen=True)
class Evidence:
    """One figure the facts support: its number and unit, its sign, and its owners."""

    shown: str
    number: float
    unit: str
    sign: int = 0
    owners: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class FactSheet:
    """Everything a written sentence is compared with, read once from the facts."""

    evidence: tuple[Evidence, ...]
    plain_numbers: frozenset[float]
    years: frozenset[str]
    prior_years: frozenset[str]
    names: NameReader
    covered: Mapping[str, frozenset[str]]


def build_fact_sheet(
    lines: Sequence[FactLine],
    scope: ResolvedScope,
    known_names: Mapping[str, Sequence[str]],
) -> FactSheet:
    carrier = next(iter(columns_for(scope.flow, "carrier")), "")
    has_peers = any(is_peer_line(line) for line in lines)
    subject = scope.subject() if has_peers else None
    evidence = tuple(e for line in lines for e in line_evidence(line, carrier, subject))
    named = names_by_column(lines, carrier)
    label = scope.period.label if scope.period else ""
    years = {str(y) for y in scope.period.years} if scope.period else set()
    years |= set(YEAR.findall(label))
    for line in lines:
        for value in line.dims.values():
            years |= set(YEAR.findall(str(value)))
    spellings = [(c, v, v) for c, values in named.items() for v in values]
    spellings += [
        (c, str(v), str(v)) for c, values in known_names.items() for v in values
    ]
    spellings += scope_spellings(scope)
    if subject:
        spellings += [(PEER_OWNER, _PEERS, words) for words in _PEER_WORDS]
        spellings += [
            (PEER_OWNER, value, said)
            for column, value, said in scope_spellings(scope)
            if value == subject
        ]
    compares = any(e.sign for e in evidence)
    return FactSheet(
        evidence=evidence,
        plain_numbers=frozenset(plain_numbers(lines, label)),
        years=frozenset(years),
        prior_years=frozenset(str(int(y) - 1) for y in years)
        if compares
        else frozenset(),
        names=NameReader(spellings, proper=frozenset(known_names)),
        covered=covered_names(scope, named, known_names),
    )


def line_evidence(line: FactLine, carrier: str, subject: str | None) -> list[Evidence]:
    """The figures one fact supports: its value, and a percentage held in its dims."""
    owners = fact_owners(line, carrier)
    if subject:
        owners[PEER_OWNER] = _PEERS if is_peer_line(line) else subject
    found = [
        Evidence(line.value, f.number, f.unit, line_sign(line), owners)
        for f in figures_in(line.value)[:1]
    ]
    for key, unit in (("percent", PERCENT), ("contribution_pp", POINTS)):
        value = line.dims.get(key)
        if isinstance(value, int | float):
            sign = (value > 0) - (value < 0)
            found.append(
                Evidence(f"{value}{unit}", abs(float(value)), unit, sign, owners)
            )
    return found


def line_sign(line: FactLine) -> int:
    if line.kind != columns.SIGNED_PERCENT or line.raw is None:
        return 0
    return (line.raw > 0) - (line.raw < 0)


def is_peer_line(line: FactLine) -> bool:
    return line.measure.lower().startswith("peer average")


def fact_owners(line: FactLine, carrier: str) -> dict[str, str]:
    owners: dict[str, str] = {}
    for key, value in line.dims.items():
        if key.lower() in _HELPER_DIMS or value is None:
            continue
        owners[owner_column(key, carrier)] = str(value)
    return owners


def owner_column(key: str, carrier: str) -> str:
    """One name per thing: a rank calls the carrier "entity", a breakdown Carrier_Group."""
    if key.lower() in _YEAR_KEYS:
        return YEAR_OWNER
    return carrier if key.lower() in {"entity", "carrier"} else key


def names_by_column(lines: Sequence[FactLine], carrier: str) -> dict[str, set[str]]:
    named: dict[str, set[str]] = {}
    for line in lines:
        for column, value in fact_owners(line, carrier).items():
            if column != YEAR_OWNER and re.search(r"[A-Za-z]", value):
                named.setdefault(column, set()).add(value)
    return named


def scope_spellings(scope: ResolvedScope) -> list[tuple[str, str, str]]:
    """Scope values, plus the way the user typed them ("MSIG" for MS&AD)."""
    spellings = [(f.column, v, v) for f in scope.filters for v in f.values]
    for f in scope.filters:
        typed = [t.strip() for t in f.asked_as.split(",") if t.strip()]
        if len(typed) == len(f.values):
            spellings += [
                (f.column, v, t) for v, t in zip(f.values, typed, strict=True)
            ]
    return spellings


def covered_names(
    scope: ResolvedScope,
    named: Mapping[str, set[str]],
    known_names: Mapping[str, Sequence[str]],
) -> dict[str, frozenset[str]]:
    """Per checked column, the values this answer is about."""
    filtered = scope.values_by_column()
    return {
        column: frozenset({*filtered.get(column, ()), *named.get(column, ())})
        for column in known_names
    }


def plain_numbers(lines: Sequence[FactLine], label: str) -> set[float]:
    """Bare numbers the answer may repeat: "of 12", "4 peers", a date in the timeframe."""
    texts = [label, *(line.measure for line in lines)]
    texts += [str(v) for line in lines for v in line.dims.values()]
    found = {f.number for text in texts for f in figures_in(text) if f.unit == PLAIN}
    for line in lines:
        found |= {f.number for f in figures_in(line.value) if f.unit == PLAIN}
    return found
