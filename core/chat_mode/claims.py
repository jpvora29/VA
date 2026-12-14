"""Read the claims out of a written sentence: its figures, and the name each belongs to.

Plain text work, no facts involved: ``verify`` compares what is read here with the
computed facts. A figure carries its unit, so "$8.2M", "$8.2B" and "8.2%" are three
different claims. A name is read the way people write it ("Swiss Re" for
"SWISS RE GROUP"), and a figure belongs to the name that introduces it, unless it is
followed by one ("$264.1M for Chubb").
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from core.chat_mode.mapping import normalise

MONEY, PERCENT, POINTS, RANK, PLAIN = "money", "%", "pp", "#", ""

_SCALES = {"k": 1e3, "m": 1e6, "mn": 1e6, "b": 1e9, "bn": 1e9}
_SCALE_WORDS = {"thousand": 1e3, "million": 1e6, "billion": 1e9}
_ORDINALS = "first second third fourth fifth sixth seventh eighth ninth tenth".split()

_FIGURE = re.compile(
    r"""
    (?P<sign>(?<![\w.])[-+−])?
    (?P<currency>(?:USD|US\$|[$€£¥])\s?)?
    (?P<hash>\#\s?)?
    (?P<number>\d[\d,]*(?:\.\d+)?)
    (?:
        (?P<scale>\s?(?:thousand|million|billion|mn|bn|[KMB])\b)
      | (?P<points>\s?(?:pp\b|percentage\s+points?\b))
      | (?P<percent>\s?(?:%|percent\b|per\s+cent\b))
      | (?P<ordinal>(?:st|nd|rd|th)\b)
    )?
    """,
    re.VERBOSE | re.IGNORECASE,
)
_RANK_BEFORE = re.compile(
    r"\b(?:rank(?:s|ed|ing)?|position|placed?|number|no\.)\s+(?:is\s+|at\s+|as\s+)?$",
    re.IGNORECASE,
)
_RANK_WORD = re.compile(
    rf"\brank(?:s|ed)?\s+(?:in\s+)?(?P<word>{'|'.join(_ORDINALS)})\b", re.IGNORECASE
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z$#\d])|\n+")

#: Where the words after a figure stop describing it.
_CLAUSE_END = re.compile(
    r"[,;:()—]|\.(?:\s|$)|\b(?:and|but|while|whereas|versus|vs)\b", re.IGNORECASE
)
_OWNER_BEFORE = re.compile(
    r"\b(?:for|from|by|in|at|during|under)\s+(?:the\s+)?$", re.IGNORECASE
)
#: "from 2024" compares with a year; it does not date the figure before it.
_COMPARED_WITH = re.compile(
    r"\b(?:on|from|vs\.?|versus|over|against|than|with|to|since|between|and)"
    r"(?:\s+(?:in|the|year))*\s+$",
    re.IGNORECASE,
)
YEAR = re.compile(r"(?<![\d$#.,])(?:19|20)\d{2}(?![\d%]|,\d|\.\d)")


@dataclass(frozen=True)
class Figure:
    """One number in the text, with the unit that gives it its meaning."""

    text: str
    number: float
    unit: str
    sign: int
    start: int
    end: int


@dataclass(frozen=True)
class Name:
    """A known value mentioned in the text, per column it could belong to."""

    text: str
    meanings: frozenset[tuple[str, str]]
    start: int
    end: int

    def values(self, column: str) -> frozenset[str]:
        return frozenset(value for col, value in self.meanings if col == column)


class NameReader:
    """Finds known names in prose, longest first, however they are cased or suffixed."""

    def __init__(
        self,
        spellings: Iterable[tuple[str, str, str]],
        proper: frozenset[str] = frozenset(),
    ) -> None:
        """``spellings`` is (column, stored value, a way it may be written).

        Values of the ``proper`` columns count only when capitalised: "Arch" is a
        carrier and "arch" is not, while "property" is still the Property line.
        """
        self._proper = proper
        self._meanings: dict[str, set[tuple[str, str]]] = {}
        for column, value, spelling in spellings:
            for form in {_words(spelling), normalise(spelling)}:
                if len(form) >= 2:
                    self._meanings.setdefault(form, set()).add((column, value))
        forms = sorted(self._meanings, key=len, reverse=True)
        pattern = "|".join(r"\W+".join(map(re.escape, f.split())) for f in forms)
        self._pattern = (
            re.compile(rf"(?<!\w)(?:{pattern})(?!\w)", re.I) if forms else None
        )

    def read(self, text: str) -> list[Name]:
        if self._pattern is None:
            return []
        found = []
        for match in self._pattern.finditer(text):
            written = match.group(0)
            meanings = frozenset(
                (column, value)
                for column, value in self._meanings.get(_words(written), set())
                if column not in self._proper or _is_capitalised(written)
            )
            if meanings:
                found.append(Name(written, meanings, match.start(), match.end()))
        return found


def sentences(text: str) -> list[str]:
    return [part for part in _SENTENCE.split(text or "") if part.strip()]


def figures_in(sentence: str) -> list[Figure]:
    """Every figure in the sentence except its years, which are read separately."""
    years = {match.start() for match in YEAR.finditer(sentence)}
    found = [
        _figure(match, sentence)
        for match in _FIGURE.finditer(sentence)
        if match.start("number") not in years
    ]
    for match in _RANK_WORD.finditer(sentence):
        place = _ORDINALS.index(match["word"].lower()) + 1
        start, end = match.span("word")
        found.append(Figure(match["word"], float(place), RANK, 0, start, end))
    return sorted(found, key=lambda f: f.start)


def years_in(sentence: str) -> list[tuple[str, int, int]]:
    """The years that date something, leaving out the ones only compared with."""
    return [
        (m.group(0), m.start(), m.end())
        for m in YEAR.finditer(sentence)
        if not is_compared_with(sentence, m.start())
    ]


def is_compared_with(sentence: str, start: int) -> bool:
    return bool(_COMPARED_WITH.search(sentence[:start]))


def owner_of(
    figure: Figure,
    sentence: str,
    figures: Sequence[Figure],
    names: Sequence[tuple[frozenset[str], int, int]],
) -> frozenset[str]:
    """The values that may own ``figure``: named after it, or introducing it.

    Empty when the sentence names nobody for it. Several values come back when the
    sentence is loose ("Chubb leads Zurich with $264.1M"): any of them is a fair reading.
    """
    after = _named_after(figure, sentence, figures, names)
    if after:
        return after
    run = _names_introducing(figure, figures, names)
    if not run:
        return frozenset()
    siblings = _figures_sharing_names(figure, figures, names)
    if len(run) == len(siblings) > 1:  # "Chubb and Zurich wrote $264.1M and $207.9M"
        return run[siblings.index(figure)][0]
    return frozenset().union(*(values for values, _s, _e in run))


def _named_after(
    figure: Figure,
    sentence: str,
    figures: Sequence[Figure],
    names: Sequence[tuple[frozenset[str], int, int]],
) -> frozenset[str]:
    """ "$264.1M for Chubb", "$264.1M (Chubb)", "the $249.8M peer average"."""
    next_figure = min(
        (f.start for f in figures if f.start > figure.start), default=None
    )
    tail = sentence[figure.end : next_figure]
    bracketed = re.match(r"\s*\(\s*", tail)
    adjacent = figure.end + (
        bracketed.end() if bracketed else len(tail) - len(tail.lstrip())
    )
    stop = _CLAUSE_END.search(tail)
    clause_end = figure.end + (stop.start() if stop else len(tail))
    for values, start, _end in names:
        if start == adjacent:
            return values
        if figure.end <= start < clause_end and _OWNER_BEFORE.search(sentence[:start]):
            return values
    return frozenset()


def _names_introducing(
    figure: Figure,
    figures: Sequence[Figure],
    names: Sequence[tuple[frozenset[str], int, int]],
) -> list[tuple[frozenset[str], int, int]]:
    """The last unbroken run of names before the figure (no other figure inside it)."""
    before = [name for name in names if name[2] <= figure.start]
    if not before:
        return []
    last = before[-1]
    run_start = max((f.end for f in figures if f.end <= last[1]), default=0)
    return [name for name in before if name[1] >= run_start]


def _figures_sharing_names(
    figure: Figure,
    figures: Sequence[Figure],
    names: Sequence[tuple[frozenset[str], int, int]],
) -> list[Figure]:
    """The same-unit figures that follow the same run of names as this one."""
    last_name = max(name[2] for name in names if name[2] <= figure.start)
    next_name = min((n[1] for n in names if n[1] >= figure.end), default=float("inf"))
    return [
        f
        for f in figures
        if f.unit == figure.unit and f.start >= last_name and f.end <= next_name
    ]


def _figure(match: re.Match[str], sentence: str) -> Figure:
    scale = (match["scale"] or "").strip().lower()
    number = float(match["number"].replace(",", ""))
    number *= _SCALES.get(scale) or _SCALE_WORDS.get(scale) or 1.0
    sign = {"+": 1, "-": -1, "−": -1}.get(match["sign"] or "", 0)
    text = match.group(0).strip()
    return Figure(
        text, number, _unit(match, sentence), sign, match.start(), match.end()
    )


def _unit(match: re.Match[str], sentence: str) -> str:
    if match["currency"] or match["scale"]:
        return MONEY
    if match["percent"]:
        return PERCENT
    if match["points"]:
        return POINTS
    if match["hash"] or match["ordinal"]:
        return RANK
    if _RANK_BEFORE.search(sentence[: match.start()]):
        return RANK
    return PLAIN


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", str(text).lower()))


def _is_capitalised(written: str) -> bool:
    """A name starts with a capital or digit; two letters must both be capitals ("UK")."""
    if len(written) <= 2:
        return written.isupper()
    return not written[0].islower()
