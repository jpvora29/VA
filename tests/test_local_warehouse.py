"""A warehouse published without its indexes: Studio builds them into its own local copy.

The shared file must never change, the copy must never outlive the data it was made from,
and Studio must keep answering while (or if never) the copy gets built.
"""

from __future__ import annotations

import os
import sqlite3
import threading

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from studio import data, index_warehouse, indexes, warm_cache
from studio import local_warehouse as L

SQL = (
    "CREATE TABLE GPR (Country TEXT, Carrier_Group TEXT, Carrier_Name TEXT, "
    "Product_Line TEXT, Client_Segment TEXT, Year INTEGER, Premium REAL)"
)


def add_row(path, premium):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO GPR VALUES ('Singapore', 'Zurich', 'Zurich SG', 'Property', "
            "'Corporate', 2024, ?)",
            (premium,),
        )
    conn.close()


@pytest.fixture
def warehouse(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("STUDIO_AUTO_INDEX", raising=False)
    path = tmp_path / "shared" / "warehouse.db"
    path.parent.mkdir()
    with sqlite3.connect(path) as conn:
        conn.execute(SQL)
    conn.close()
    add_row(path, 1.0)
    return path


@pytest.fixture
def studio_engine(warehouse, monkeypatch):
    """Studio's real engine factory, pointed at the unindexed warehouse."""
    monkeypatch.setenv("STUDIO_DB_PATH", str(warehouse))
    data.get_engine.cache_clear()
    yield data.get_engine
    data.get_engine.cache_clear()


def total(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT SUM(Premium) FROM GPR")).scalar()


def file_read(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql("PRAGMA database_list").fetchone()[2]


def test_studio_builds_missing_indexes_before_its_first_query(warehouse, studio_engine):
    before = warehouse.read_bytes()
    engine = studio_engine()
    assert indexes.missing_index_names(("gpr", "survey"), engine) == []
    assert total(engine) == 1.0
    assert file_read(engine) == str(L.copy_path(warehouse))
    # The shared file is untouched, and nothing was left beside it to sync.
    assert warehouse.read_bytes() == before
    assert [p.name for p in warehouse.parent.iterdir()] == ["warehouse.db"]


def test_the_local_copy_is_read_only_to_studio_too(studio_engine):
    with pytest.raises(OperationalError, match="readonly"):
        with studio_engine().begin() as conn:
            conn.execute(text("DELETE FROM GPR"))


def test_an_indexed_warehouse_is_read_directly(warehouse, studio_engine):
    assert index_warehouse.main([str(warehouse)]) == 0
    assert file_read(studio_engine()) == str(warehouse)
    assert not L.copies_dir().exists()


def test_a_new_data_release_replaces_the_copy(warehouse):
    assert L.prepare(warehouse)
    engine = L.warehouse_engine(warehouse)
    old = L.copy_path(warehouse)
    add_row(warehouse, 2.0)
    os.utime(warehouse, ns=(1, 1))  # a new modified time even on a coarse clock
    # At once, before anything is rebuilt: the new data, not the old copy.
    assert total(engine) == 3.0
    L.prepare_soon(warehouse)
    assert total(engine) == 3.0
    assert not old.exists()
    assert [p.name for p in L.copies_dir().iterdir()] == [L.copy_path(warehouse).name]


def test_an_index_added_by_an_app_update_goes_into_the_existing_copy(warehouse):
    assert L.prepare(warehouse)
    copy = L.copy_path(warehouse)
    created = copy.stat().st_ctime_ns
    with sqlite3.connect(copy) as conn:
        conn.execute("DROP INDEX ix_studio_gpr_carrier_country_year_name")
    conn.close()
    assert L.missing_names(copy) == ["ix_studio_gpr_carrier_country_year_name"]
    L.prepare_soon(warehouse)
    assert L.missing_names(copy) == []
    assert copy.stat().st_ctime_ns == created


def test_a_large_warehouse_is_usable_while_its_copy_is_built(
    warehouse, studio_engine, monkeypatch
):
    monkeypatch.setattr(indexes, "_BACKGROUND_BYTES", 1)
    release = threading.Event()
    real_copy = L._copy_database

    def held_copy(source, target):
        release.wait(10)
        real_copy(source, target)

    monkeypatch.setattr(L, "_copy_database", held_copy)
    engine = studio_engine()
    assert file_read(engine) == str(warehouse)
    assert total(engine) == 1.0
    release.set()
    worker = next(t for t in threading.enumerate() if t.name == "studio-warehouse-copy")
    worker.join(10)
    # The same engine moves over: no restart, and no new engine to hand round.
    assert file_read(engine) == str(L.copy_path(warehouse))
    assert total(engine) == 1.0


def test_a_warehouse_that_changes_mid_copy_is_not_kept(warehouse, monkeypatch):
    real_copy = L._copy_database

    def copy_then_change(source, target):
        real_copy(source, target)
        add_row(source, 5.0)
        os.utime(source, ns=(1, 1))

    monkeypatch.setattr(L, "_copy_database", copy_then_change)
    assert L.prepare(warehouse) is False
    assert list(L.copies_dir().iterdir()) == []
    assert total(L.warehouse_engine(warehouse)) == 6.0


def test_too_little_disk_space_leaves_studio_on_the_shared_file(
    warehouse, studio_engine, monkeypatch
):
    monkeypatch.setattr(L, "_SPACE_FACTOR", 1e15)
    engine = studio_engine()
    assert file_read(engine) == str(warehouse)
    assert total(engine) == 1.0


def test_the_off_switch_makes_no_copy(warehouse, studio_engine, monkeypatch):
    monkeypatch.setenv("STUDIO_AUTO_INDEX", "off")
    assert file_read(studio_engine()) == str(warehouse)
    assert not L.copies_dir().exists()


def test_a_column_the_warehouse_lacks_does_not_ask_for_an_index(tmp_path, monkeypatch):
    """Else that index would be 'missing' for ever, and every launch would copy again."""
    monkeypatch.setenv("STUDIO_CACHE_DIR", str(tmp_path / "cache"))
    path = tmp_path / "narrow.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE GPR (Country TEXT, Carrier_Group TEXT, Year INTEGER, Premium REAL)"
        )
    conn.close()
    assert L.prepare(path)
    assert L.missing_names(L.copy_path(path)) == []


def test_caches_built_on_the_shared_file_stay_valid_on_the_copy(warehouse):
    from studio.cube_core import source_fingerprint

    engine = L.warehouse_engine(warehouse)
    before = source_fingerprint(engine, "GPR")
    assert L.prepare(warehouse)
    assert source_fingerprint(engine, "GPR") == before


def test_a_working_book_is_sliced_from_the_copy(warehouse):
    from studio import book

    engine = L.warehouse_engine(warehouse)
    assert book._source_path(engine) == str(warehouse.resolve())
    assert L.prepare(warehouse)
    assert book._source_path(engine) == str(L.copy_path(warehouse).resolve())


def test_the_warm_up_command_waits_for_the_copy(warehouse, monkeypatch, capsys):
    monkeypatch.setenv("STUDIO_DB_PATH", str(warehouse))
    monkeypatch.setattr(indexes, "_BACKGROUND_BYTES", 1)
    warm_cache.prepare_warehouse()
    assert L.copy_path(warehouse).exists()
    assert "indexes ready" in capsys.readouterr().out
