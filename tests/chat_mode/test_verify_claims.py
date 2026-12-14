"""The answer checker: a figure must be right about its unit, owner, year and direction.

Every REJECTED sentence below uses only digits that exist in the facts, so a
digits-only check shows them all. Every ACCEPTED one is a natural way to say
something true, so the checker must not push good prose back to the template.
"""

from __future__ import annotations

import pytest

from core.agents.common.peer_privacy import redactor_for
from core.analytics import columns
from core.chat_mode.contracts import ResolvedPeriod, ResolvedScope, ScopeFilter
from core.chat_mode.figures import FactLine
from core.chat_mode.verify import verify_answer

KNOWN = {
    "Carrier_Group": ["Zurich", "Chubb", "AIG", "SWISS RE GROUP"],
    "Country": ["Singapore", "Japan", "Hong Kong"],
}


def scope(*carriers: str, years: tuple[int, ...] = (2025,)) -> ResolvedScope:
    filters = [ScopeFilter("country", "Country", ("Singapore",))]
    if carriers:
        filters.insert(0, ScopeFilter("carrier", "Carrier_Group", carriers))
    label = str(years[0]) if len(years) == 1 else f"{years[0]}–{years[-1]}"
    return ResolvedScope("gpr", tuple(filters), ResolvedPeriod(years, label=label))


def money(value: str, measure: str = "Premium", **dims) -> FactLine:
    return FactLine(measure, value, dims, columns.MONEY_MILLIONS)


def growth(value: str, raw: float, **dims) -> FactLine:
    return FactLine("YoY growth %", value, dims, columns.SIGNED_PERCENT, raw)


ONE = (money("$207.9M"), growth("+28.6%", 28.6, year=2025))
FALL = (money("$207.9M"), growth("-28.6%", -28.6, year=2025))
RANK = (
    money("$207.9M"),
    FactLine("Rank", "#5 of 12", {"entity": "Zurich"}, columns.RANK, 5),
)
TWO = (
    money("$264.1M", Carrier_Group="Chubb"),
    money("$207.9M", Carrier_Group="Zurich"),
)
PEERS = (money("$207.9M"), money("$249.8M", "Peer average Premium", peers=4))
YEARS = (money("$161.7M", Year=2024), money("$207.9M", Year=2025))
PRODUCTS = (
    money("$44.3M", Product_Line="Cyber"),
    money("$39.9M", Product_Line="Property"),
)

ZURICH = scope("Zurich")
BOTH = scope("Zurich", "Chubb")
SPAN = scope("Zurich", years=(2024, 2025))


def check(text, lines, within):
    redactor = redactor_for("gpr", within.values_by_column())
    return verify_answer(text, lines, within, redactor, known_names=KNOWN)


REJECTED = {
    "direction flipped": (
        "Zurich's premium in Singapore fell 28.6% to $207.9M in 2025.",
        ONE,
        ZURICH,
    ),
    "direction flipped, no percentage": (
        "Zurich's premium fell to $207.9M in 2025.",
        ONE,
        ZURICH,
    ),
    "a fall told as a plain figure": (
        "Zurich's growth in 2025 was 28.6%.",
        FALL,
        ZURICH,
    ),
    "a direction nothing supports": (
        "Zurich's premium rose to $207.9M in 2025.",
        ONE[:1],
        ZURICH,
    ),
    "billions for millions": (
        "Zurich wrote $207.9B in Singapore in 2025, up 28.6%.",
        ONE,
        ZURICH,
    ),
    "a percentage for money": ("Zurich's premium was 207.9% in 2025.", ONE, ZURICH),
    "a small invented percentage": (
        "Zurich wrote $207.9M in Singapore in 2025, up 5%.",
        ONE,
        ZURICH,
    ),
    "an invented figure": ("Zurich wrote $311.4M in 2025.", ONE, ZURICH),
    "the wrong country": ("Zurich wrote $207.9M in Japan in 2025.", ONE, ZURICH),
    "the wrong carrier": ("Chubb wrote $207.9M in Singapore in 2025.", ONE, ZURICH),
    "the wrong year": ("Zurich wrote $207.9M in Singapore in 2024.", ONE, ZURICH),
    "the wrong year, no growth": ("Zurich wrote $207.9M in 2024.", ONE[:1], ZURICH),
    "the wrong rank": ("Zurich ranks #2 in Singapore in 2025.", RANK, ZURICH),
    "the wrong rank in words": ("Zurich ranks second in Singapore.", RANK, ZURICH),
    "two carriers swapped": (
        "In 2025 Zurich wrote $264.1M and Chubb $207.9M in Singapore.",
        TWO,
        BOTH,
    ),
    "swapped, named after": (
        "In 2025, $264.1M came from Zurich and $207.9M from Chubb.",
        TWO,
        BOTH,
    ),
    "peer average as the carrier's own": (
        "Zurich wrote $249.8M against a peer average of $207.9M.",
        PEERS,
        ZURICH,
    ),
    "years swapped": (
        "Premium was $207.9M in 2024 and $161.7M in 2025.",
        YEARS,
        SPAN,
    ),
    "products swapped": (
        "The largest product was Property at $44.3M, then Cyber at $39.9M.",
        PRODUCTS,
        ZURICH,
    ),
}

ACCEPTED = {
    "plain": ("Zurich wrote $207.9M in Singapore in 2025.", ONE, ZURICH),
    "rise with both years": (
        "Zurich's premium rose 28.6% to $207.9M in 2025, compared with 2024.",
        ONE,
        ZURICH,
    ),
    "growth over a year": ("That is growth of 28.6% over 2024.", ONE, ZURICH),
    "percentage first": (
        "Zurich saw a 28.6% increase on 2024, reaching $207.9M.",
        ONE,
        ZURICH,
    ),
    "a fall": (
        "Zurich's premium fell 28.6% to $207.9M in 2025, down from 2024.",
        FALL,
        ZURICH,
    ),
    "a signed fall": ("Growth was -28.6% in 2025.", FALL, ZURICH),
    "millions in words": ("Zurich wrote $207.9 million in 2025.", ONE, ZURICH),
    "the rank": ("Zurich ranks #5 of 12 in 2025 with $207.9M.", RANK, ZURICH),
    "the rank in words": ("Zurich ranks fifth of 12 carriers.", RANK, ZURICH),
    "two carriers": (
        "In 2025 Chubb wrote $264.1M, ahead of $207.9M for Zurich.",
        TWO,
        BOTH,
    ),
    "two carriers, one verb": (
        "Chubb and Zurich wrote $264.1M and $207.9M respectively.",
        TWO,
        BOTH,
    ),
    "names in brackets": (
        "The larger is $264.1M (Chubb), then $207.9M (Zurich).",
        TWO,
        BOTH,
    ),
    "peer average": (
        "Zurich wrote $207.9M against a peer average of $249.8M.",
        PEERS,
        ZURICH,
    ),
    "peer average after": (
        "Zurich's $207.9M is below the $249.8M peer average.",
        PEERS,
        ZURICH,
    ),
    "two years": (
        "Premium went from $161.7M in 2024 to $207.9M in 2025.",
        YEARS,
        SPAN,
    ),
    "a small count": ("The top 2 products are Cyber and Property.", PRODUCTS, ZURICH),
    "products": (
        "Cyber leads with $44.3M, followed by Property at $39.9M.",
        PRODUCTS,
        ZURICH,
    ),
}


@pytest.mark.parametrize("case", REJECTED)
def test_a_wrong_claim_is_rejected_even_when_its_digits_are_real(case):
    text, lines, within = REJECTED[case]
    outcome = check(text, lines, within)
    assert not outcome.ok
    assert outcome.problems, "the rewrite needs to be told what was wrong"


@pytest.mark.parametrize("case", ACCEPTED)
def test_a_true_sentence_is_accepted(case):
    text, lines, within = ACCEPTED[case]
    assert check(text, lines, within).problems == ()


def test_a_stored_name_is_recognised_as_people_write_it():
    within = scope("SWISS RE GROUP")
    assert check("Swiss Re wrote $207.9M in 2025.", ONE, within).ok


def test_a_name_the_user_typed_is_recognised():
    within = ResolvedScope(
        "gpr",
        (
            ScopeFilter(
                "carrier", "Carrier_Group", ("Chubb", "Zurich"), asked_as="CB, ZNA"
            ),
        ),
        ZURICH.period,
    )
    assert check("CB wrote $264.1M and ZNA $207.9M.", TWO, within).ok
    assert not check("ZNA wrote $264.1M and CB $207.9M.", TWO, within).ok


def test_the_correction_says_whose_figure_it_is():
    text, lines, within = REJECTED["two carriers swapped"]
    said = " ".join(check(text, lines, within).problems)
    assert "$264.1M" in said and "Chubb" in said
