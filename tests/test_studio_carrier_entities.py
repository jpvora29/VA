"""Setup's Carrier Name picker: entities narrow the subject's premium, nothing else.

The carrier GROUP stays the deck's subject (its name) and its peer key; the unticked
entities' rows leave the run's working book, so premium, share and rank count only the
entities kept. The seed writes each group's lines through three entities
(``studio.seed.ENTITY_SUFFIX``), so "Zurich Specialty" is Zurich's Financial Lines + Cyber.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from studio import carrier_entities as E
from studio.book import BookSpec, book_spec, open_book
from studio.compute import period_totals

SUBJECT = "Zurich"
SPECIALTY = "Zurich Specialty"
ENTITIES = ["Zurich General Insurance", "Zurich Insurance Ltd", SPECIALTY]


@pytest.fixture(autouse=True)
def _books_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_BOOK_DIR", str(tmp_path / "books"))


@pytest.fixture
def engine():
    from studio.data import get_engine

    return get_engine()


def _options(names):
    return [{"label": n, "value": n} for n in names]


def _sum(
    engine, carrier: str, *, country: str = "Singapore", year: int = 2025
) -> float:
    filters = {"Carrier_Group": carrier, "Country": country, "Year": year}
    return period_totals("gpr", filters, engine)["current"]


def _seed_sum(engine, where: str, *params) -> float:
    with sqlite3.connect(engine.url.database) as conn:
        sql = f"SELECT SUM(Premium) FROM GPR WHERE {where}"
        return conn.execute(sql, params).fetchone()[0]


# ── the contract (pure) ──────────────────────────────────────────────────────


def test_every_entity_starts_ticked_for_a_newly_picked_carrier():
    state = E.picker_state(
        SUBJECT, _options(ENTITIES), {"carrier": "AIG", "excluded": ["x"]}
    )
    assert state.value == ENTITIES
    assert state.memory == {"carrier": SUBJECT, "excluded": []}
    assert not state.disabled


def test_unticked_entities_stay_unticked_across_a_filter_change():
    memory = E.edited_memory(SUBJECT, ENTITIES, ENTITIES[:2], None)
    assert memory == {"carrier": SUBJECT, "excluded": [SPECIALTY]}
    assert E.picker_state(SUBJECT, _options(ENTITIES), memory).value == ENTITIES[:2]


def test_an_exclusion_the_filters_hide_is_remembered_not_forgotten():
    memory = {"carrier": SUBJECT, "excluded": [SPECIALTY]}
    narrowed = E.edited_memory(SUBJECT, ENTITIES[:2], ENTITIES[:1], memory)
    assert narrowed["excluded"] == sorted([SPECIALTY, ENTITIES[1]])
    assert E.picker_state(SUBJECT, _options(ENTITIES), narrowed).value == ENTITIES[:1]


def test_the_picker_waits_for_a_carrier_and_says_when_the_book_has_no_names():
    assert E.picker_state(None, [], None).disabled
    empty = E.picker_state(SUBJECT, [], None)
    assert empty.disabled and empty.placeholder == "No carrier names in this book"


def test_a_selection_carries_exclusions_only_for_its_own_carrier():
    memory = {"carrier": SUBJECT, "excluded": [SPECIALTY]}
    assert E.selection_exclusions(SUBJECT, memory) == [SPECIALTY]
    assert E.selection_exclusions("AIG", memory) is None
    assert E.selection_exclusions(SUBJECT, {"carrier": SUBJECT, "excluded": []}) is None


def test_unticking_every_entity_is_refused_but_a_book_without_names_is_not():
    assert E.nothing_chosen(_options(ENTITIES), [])
    assert not E.nothing_chosen([], [])
    assert not E.nothing_chosen(_options(ENTITIES), [SPECIALTY])


def test_the_book_spec_reads_the_exclusions_and_keeps_the_group_as_carrier():
    selection = {"filters": {"carrier": SUBJECT}, E.SELECTION_KEY: [SPECIALTY]}
    assert book_spec(selection).entities == E.EntityScope(SUBJECT, (SPECIALTY,))
    assert book_spec({"filters": {"carrier": SUBJECT}}).entities is None


# ── Setup offers the group's entities ────────────────────────────────────────


def test_setup_offers_every_entity_of_the_chosen_group_in_scope():
    from studio.authoring.setup import carrier_name_options

    offered = carrier_name_options({"carrier": SUBJECT, "country": ["Singapore"]}, None)
    assert [o["value"] for o in offered] == ENTITIES
    assert carrier_name_options({"country": ["Singapore"]}, None) == []


def test_the_carrier_name_picker_sits_beside_carrier_and_is_not_a_row_filter():
    from studio.page.authoring import setup_layout as L

    ids = [_field_id(f) for f in L._filter_fields({}, {})]
    at = ids.index({"type": "studio-filter", "col": "carrier"})
    assert ids[at + 1] == "studio-carrier-names"


def _field_id(field):
    return field.children[1].id


# ── the working book drops only the unticked entities ────────────────────────


def test_unticked_entities_leave_the_subjects_premium_and_nothing_else(engine):
    whole = open_book(engine, BookSpec(countries=("Singapore",)))
    narrowed = open_book(
        engine,
        BookSpec(
            countries=("Singapore",), entities=E.EntityScope(SUBJECT, (SPECIALTY,))
        ),
    )
    specialty = _seed_sum(
        engine,
        "Carrier_Name = ? AND Country = 'Singapore' AND Year = 2025",
        SPECIALTY,
    )
    assert specialty > 0
    assert _sum(narrowed.engine, SUBJECT) == pytest.approx(
        _sum(whole.engine, SUBJECT) - specialty
    )
    assert _sum(narrowed.engine, "AIG") == pytest.approx(_sum(whole.engine, "AIG"))


def test_a_carrier_only_run_still_gets_a_book_when_entities_are_unticked(engine):
    plain = open_book(engine, BookSpec())
    assert plain.engine is engine  # no market, no exclusions: the warehouse as it is
    narrowed = open_book(
        engine, BookSpec(entities=E.EntityScope(SUBJECT, (SPECIALTY,)))
    )
    assert narrowed.engine is not engine
    assert _sum(narrowed.engine, SUBJECT, country="Japan") == pytest.approx(
        _seed_sum(
            engine,
            "Carrier_Group = ? AND Carrier_Name != ? AND Country = 'Japan' AND Year = 2025",
            SUBJECT,
            SPECIALTY,
        )
    )


def test_an_uploaded_dataset_drops_the_same_rows_in_pandas(engine):
    import pandas as pd

    from core.analytics.frames import frame_source

    with sqlite3.connect(engine.url.database) as conn:
        frame = pd.read_sql("SELECT * FROM GPR WHERE Country = 'Singapore'", conn)
    scope = E.EntityScope(SUBJECT, (SPECIALTY,))
    frames_book = open_book(
        frame_source({"GPR": frame}, label="seed"), BookSpec(entities=scope)
    )
    sql_book = open_book(engine, BookSpec(countries=("Singapore",), entities=scope))
    assert _sum(frames_book.engine, SUBJECT) == pytest.approx(
        _sum(sql_book.engine, SUBJECT)
    )


# ── end to end: Setup selection -> computed deck result ──────────────────────


def _result(selection):
    from studio.authoring.generate import _result_for

    return _result_for(json.dumps(selection, sort_keys=True))


def test_a_deck_with_an_unticked_entity_keeps_its_name_and_peers_but_not_its_premium():
    base = {
        "filters": {"carrier": SUBJECT, "country": ["Singapore"], "year": 2025},
        "peers": ["AIG", "Chubb", "Allianz", "QBE", "Sompo"],
        "data_basis": "premium",
    }
    whole = _result(base)
    narrowed = _result({**base, E.SELECTION_KEY: [SPECIALTY]})

    assert narrowed.subject == whole.subject == SUBJECT
    assert narrowed.peers == whole.peers
    assert _sum(narrowed.engine, SUBJECT) < _sum(whole.engine, SUBJECT)
    for peer in base["peers"]:
        assert _sum(narrowed.engine, peer) == pytest.approx(_sum(whole.engine, peer))
    kpi = {k["label"]: k["value"] for k in narrowed.kpis}
    assert kpi["Total GWP"] != {k["label"]: k["value"] for k in whole.kpis}["Total GWP"]


def test_the_setup_preview_reports_the_premium_the_deck_will_count():
    from studio.authoring.setup import _period_scope_figures

    key = (("carrier", SUBJECT), ("country", ("Singapore",)), ("year", 2025))
    period = (("period_basis", "r12m"),)
    whole = {t["label"]: t for t in _period_scope_figures(key, None, period)}
    narrowed = {
        t["label"]: t for t in _period_scope_figures(key, None, period, (SPECIALTY,))
    }
    assert narrowed["Total GWP"]["value"] != whole["Total GWP"]["value"]
    assert narrowed["Total GWP"]["sub"] == f"{SUBJECT} · 1 entity left out"
    assert whole["Total GWP"]["sub"] == SUBJECT
