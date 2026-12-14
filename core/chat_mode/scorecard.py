"""Premium and survey score side by side, one line per product, with a verdict.

Pure functions: numbers in, a sorted table and its sentences out. The verdict is a rule,
not an opinion, and the rule is printed under the answer. Three checks count: premium is
not shrinking, the score is not falling, and the score is at or above the peer average.
Passing all is Strong, missing one is Mixed, missing two or more Needs improvement.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from core.answers.facts import format_value
from core.chat_mode.contracts import AnswerBody

STRONG, MIXED, WEAK = "Strong", "Mixed", "Needs improvement"
NO_SCORE, NO_PREMIUM, TOO_LITTLE = "No survey score", "No premium", "Not enough data"
_ORDER = (STRONG, MIXED, WEAK, TOO_LITTLE, NO_SCORE, NO_PREMIUM)
ASSESSED = frozenset({STRONG, MIXED, WEAK})

RULE_NOTE = (
    "Strong: premium is not shrinking, the score is not falling, and it is at or "
    "above the peer average. Missing one of these is Mixed; missing two or more is "
    "Needs improvement. A check with no data is left out."
)
#: Figures are shown to one decimal, so a smaller move is no move.
_FLAT = 0.05


@dataclass(frozen=True)
class ScoreLine:
    """Everything known about one product (or market, or carrier, or survey area)."""

    name: str
    premium: float | None = None
    growth: float | None = None
    #: survey year -> average score, for the subject and for its peers.
    scores: Mapping[int, float] = field(default_factory=dict)
    peers: Mapping[int, float] = field(default_factory=dict)
    year: int = 0

    @property
    def score(self) -> float | None:
        return self.scores.get(self.year)

    @property
    def change(self) -> float | None:
        return _difference(self.score, self.scores.get(self.year - 1))

    @property
    def versus_peers(self) -> float | None:
        return _difference(self.score, self.peers.get(self.year))

    @property
    def years_compared(self) -> tuple[int, ...]:
        return tuple(sorted(set(self.scores) & set(self.peers)))

    @property
    def years_ahead(self) -> tuple[int, ...]:
        return tuple(
            y for y in self.years_compared if self.scores[y] - self.peers[y] > -_FLAT
        )

    @property
    def always_ahead(self) -> bool:
        return len(self.years_compared) > 1 and self.years_ahead == self.years_compared

    @property
    def always_behind(self) -> bool:
        return len(self.years_compared) > 1 and not self.years_ahead


def shortfalls(line: ScoreLine) -> list[str]:
    """The checks this line misses, in words."""
    missed = []
    if line.growth is not None and line.growth <= -_FLAT:
        missed.append(f"premium down {abs(line.growth):.1f}%")
    if line.change is not None and line.change <= -_FLAT:
        missed.append(f"score down {abs(line.change):.1f} on {line.year - 1}")
    if line.versus_peers is not None and line.versus_peers <= -_FLAT:
        missed.append(f"{abs(line.versus_peers):.1f} below the peer average")
    return missed


def assess(line: ScoreLine) -> str:
    if line.score is None:
        return NO_SCORE
    if line.premium is None:
        return NO_PREMIUM
    checks = [line.growth, line.change, line.versus_peers]
    if sum(check is not None for check in checks) < 2:
        return TOO_LITTLE
    return {0: STRONG, 1: MIXED}.get(len(shortfalls(line)), WEAK)


def best_first(lines: Sequence[ScoreLine]) -> list[ScoreLine]:
    return sorted(
        lines,
        key=lambda x: (_ORDER.index(assess(x)), -(x.score or 0), -(x.premium or 0)),
    )


# ── The table ───────────────────────────────────────────────────────────────


def scorecard_body(
    lines: Sequence[ScoreLine], heading: str, score_label: str
) -> AnswerBody:
    rows = [_row(line, heading, score_label) for line in best_first(lines)]
    columns = [c for c in rows[0] if any(row[c] != "—" for row in rows)] if rows else []
    return AnswerBody(
        shape="table",
        columns=tuple(columns),
        rows=tuple({c: row[c] for c in columns} for row in rows),
    )


def _row(line: ScoreLine, heading: str, score_label: str) -> dict[str, str]:
    compared = len(line.years_compared)
    return {
        heading: line.name,
        "Premium": money(line.premium),
        "Premium growth": signed(line.growth, "%"),
        score_label: "—" if line.score is None else f"{line.score:.1f}",
        "Score change": signed(line.change),
        "Vs peers": signed(line.versus_peers),
        "Years ahead": f"{len(line.years_ahead)} of {compared}" if compared else "—",
        "Assessment": assess(line),
    }


def money(value: float | None) -> str:
    return "—" if value is None else format_value(value, "currency")


def signed(value: float | None, unit: str = "") -> str:
    if value is None:
        return "—"
    text = f"{value:+.1f}"
    return f"{text.lstrip('+-') if float(text) == 0 else text}{unit}"


# ── The sentences ───────────────────────────────────────────────────────────


def scorecard_text(
    lines: Sequence[ScoreLine], areas: Sequence[ScoreLine], score_label: str
) -> str:
    """Best, weakest, what has held up over the years, and what to improve."""
    measure = score_label.replace("Survey", "survey")
    ranked = [line for line in best_first(lines) if assess(line) in ASSESSED]
    said = [
        *_best_and_weakest(ranked, measure),
        _consistent(ranked),
        _to_improve(best_first(lines)),
        _survey_areas(areas),
    ]
    return "\n\n".join(part for part in said if part)


def _best_and_weakest(ranked: Sequence[ScoreLine], measure: str) -> list[str]:
    if not ranked:
        return [
            "Nothing here has both premium and a survey score, so it can't be assessed."
        ]
    if len(ranked) == 1:
        return [
            f"**{ranked[0].name}** ({assess(ranked[0])}): {_figures(ranked[0], measure)}."
        ]
    best, weakest = ranked[0], ranked[-1]
    last = "Lowest of these" if assess(weakest) == STRONG else "Weakest"
    return [
        f"**Best: {best.name}** ({assess(best)}). {_figures(best, measure)}.",
        f"**{last}: {weakest.name}** ({assess(weakest)}). "
        f"{_figures(weakest, measure)}.",
    ]


def _figures(line: ScoreLine, measure: str) -> str:
    said = [f"Premium {money(line.premium)}"]
    if line.growth is not None:
        said.append(f"{signed(line.growth, '%')} on the year before")
    said.append(f"{measure} {line.score:.1f}")
    if line.versus_peers is not None:
        said.append(_against_peers(line.versus_peers))
    return ", ".join(said)


def _against_peers(gap: float) -> str:
    if abs(gap) < _FLAT:
        return "level with the peer average"
    return f"{abs(gap):.1f} {'above' if gap > 0 else 'below'} the peer average"


def _consistent(ranked: Sequence[ScoreLine]) -> str:
    """ "Constantly" means every survey year on record, not just the latest."""
    said = []
    for wanted, words in (("always_ahead", "at or above"), ("always_behind", "below")):
        found = [line for line in ranked if getattr(line, wanted)]
        if found:
            years = found[0].years_compared
            said.append(
                f"{words.capitalize()} the peer average in every survey from "
                f"{years[0]} to {years[-1]}: {_listed([x.name for x in found])}."
            )
    return f"**Consistency:** {' '.join(said)}" if said else ""


def _to_improve(lines: Sequence[ScoreLine]) -> str:
    """Most checks missed first. A line with no survey score can still be shrinking."""
    weak = sorted(
        (line for line in lines if shortfalls(line)), key=lambda x: -len(shortfalls(x))
    )
    if not lines:
        return ""
    if not weak:
        return "**To improve:** nothing stands out; every check with data was met."
    reasons = "; ".join(f"{x.name} ({', '.join(shortfalls(x))})" for x in weak)
    return f"**To improve:** {reasons}."


def _survey_areas(areas: Sequence[ScoreLine]) -> str:
    """Survey sections (underwriting, claims ...): how the carrier is rated, not a book."""
    scored = sorted((a for a in areas if a.score is not None), key=lambda a: -a.score)
    if len(scored) < 2:
        return ""
    top, low = scored[0], scored[-1]
    if f"{top.score:.1f}" == f"{low.score:.1f}":
        text = f"**By survey area:** every area scores about {top.score:.1f}."
    else:
        text = (
            f"**By survey area:** highest is {top.name} ({top.score:.1f}), "
            f"lowest is {low.name} ({low.score:.1f})."
        )
    missed = [a for a in reversed(scored) if shortfalls(a)]
    if missed:
        reasons = "; ".join(f"{a.name} ({', '.join(shortfalls(a))})" for a in missed)
        text = f"{text} Needs work: {reasons}."
    return text


def _listed(names: Sequence[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _difference(one: float | None, other: float | None) -> float | None:
    return None if one is None or other is None else one - other
