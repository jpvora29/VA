"""Composite indexes for the analytics warehouse.

A Studio build reads the warehouse a few thousand times: every sub-deck asks for
its scope's totals, its rank, its share of wallet, its peer benchmark and its
per-dimension decomposition, and each of those is a filtered aggregate. On a
table with no usable index every one of them is a full scan, so the build's cost
is (queries x rows) rather than (queries x log rows).

Measured on the 152k-row seed book, four representative analytics queries:

    no indexes                              356 ms
    single-column, per filter column         80 ms
    + one composite (Country, Year, Carrier_Group)   39 ms

and the worst single query went from 83 ms to 0.84 ms. The gap grows with the
table, because a scan grows with the table and an index lookup does not.

**Why composite and not the single-column indexes we already had.** SQLite uses
at most one index per table per query, so a single-column index on ``Country``
still leaves it scanning every row of that country to apply the carrier and year
filters. The composite matches the whole WHERE clause, and carrying the measure
as the last column makes it *covering* — the query is answered from the index
without touching the table at all.

**Why the shapes are roles, not column names.** ``_SHAPES`` names registry roles
(carrier, country, product, year), so the same plan serves GPR and survey and
follows a schema rename instead of breaking on one.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence, Tuple

from sqlalchemy import inspect, text

from core.registry import get_flow_registry
from logger import get_logger
from studio.carrier_entities import CARRIER_NAME_COLUMN

logger = get_logger(__name__)

# Index name prefix, so ours are recognisable and `missing` can tell what exists.
_PREFIX = "ix_studio"

# The filter shapes a build actually issues, as registry ROLES, most-selective
# leading column first. Each is completed with the flow's measure column, which
# makes the index covering for a filtered aggregate.
#
#   1. one carrier, one country, one year   — every subject scope
#   2. the whole market for a country/year  — the Marsh denominator, and the
#                                             carrier ranking that groups by carrier
#   3/4. the same market slice cut by product / segment — the breakdown pages
_SHAPES: Tuple[Tuple[str, ...], ...] = (
    ("carrier", "country", "year"),
    ("country", "year", "carrier"),
    ("country", "year", "product"),
    ("country", "year", "segment"),
)


@dataclass(frozen=True)
class IndexSpec:
    """One index to create: its name, its table, and its columns in order.

    ``nocase`` names the TEXT columns, which are indexed ``COLLATE NOCASE``. The
    analytics layer compares text case-insensitively as ``"col" COLLATE NOCASE = :v``
    (``core.analytics.sql.where_clause``), and SQLite only uses an index for that when
    the index column carries the same collation. The earlier plain-collation indexes
    could never be SEARCHED by a text filter — at best scanned end to end as a covering
    index — which is why they bought so little on a large book.
    """

    name: str
    table: str
    columns: Tuple[str, ...]
    nocase: Tuple[str, ...] = ()

    def create_sql(self) -> str:
        cols = ", ".join(f'"{c}"' + (" COLLATE NOCASE" if c in self.nocase else "")
                         for c in self.columns)
        return f'CREATE INDEX IF NOT EXISTS "{self.name}" ON "{self.table}" ({cols})'


def _year_column(spec: Any) -> Optional[str]:
    """The flow's YEAR column — the temporal column a build filters on.

    Matched on the name ENDING in "year", so both GPR's ``Year`` and survey's
    ``Survey_Year`` resolve. Not every temporal column qualifies: ``Billing_Date``
    has row-level grain and would make an index as large as the table for no
    selectivity gain, and ``Month_Name`` is not a scope a build filters by.
    """
    for name, column in spec.columns.items():
        if column.role == "temporal" and name.lower().endswith("year"):
            return name
    return None


def _measure_column(spec: Any) -> Optional[str]:
    """The measure to carry as the index's last column, making it covering.

    The flow's FIRST DECLARED METRIC, not the first measure-role column: survey
    declares four measures (``ResponseCount``, ``Responses``, ``Score``,
    ``NPS Score``) and only the one its metrics are built on is worth carrying.
    Falls back to any measure column for a flow that declares no metric.
    """
    for metric in spec.metrics.values():
        if metric.columns and metric.columns[0] in spec.columns:
            return metric.columns[0]
    for name, column in spec.columns.items():
        if column.role == "measure":
            return name
    return None


def _columns_for(spec: Any, shape: Sequence[str]) -> Tuple[str, ...]:
    """Resolve a role shape to real column names, or () when the flow lacks one."""
    year = _year_column(spec)
    resolved: List[str] = []
    for role in shape:
        column = year if role == "year" else spec.entity_columns.get(role)
        if not column or column not in spec.columns:
            return ()
        resolved.append(column)
    return tuple(resolved)


def index_plan(flow: str = "gpr") -> Tuple[IndexSpec, ...]:
    """Every index this flow should have, in creation order.

    A shape the flow cannot satisfy (no such role, or no year column) is dropped
    rather than approximated — a half-matching index costs write time and buys
    nothing.
    """
    spec = get_flow_registry().get(flow)
    if spec is None:
        return ()
    measure = _measure_column(spec)
    year = _year_column(spec)
    plan: List[IndexSpec] = []
    seen: set = set()
    for shape in _SHAPES:
        columns = _columns_for(spec, shape)
        if not columns:
            continue
        text_columns = tuple(c for c in columns if c != year)
        if measure:  # covering: the aggregate never has to touch the table
            columns = (*columns, measure)
        if columns in seen:
            continue
        seen.add(columns)
        plan.append(
            IndexSpec(
                # ``_nc`` because the collation changed: an existing warehouse holds the
                # old BINARY indexes under the old names, and reusing a name would make
                # ``missing_indexes`` believe the useful one was already there.
                name=f"{_PREFIX}_{spec.primary_table}_{'_'.join(shape)}_nc".lower(),
                table=spec.primary_table,
                columns=columns,
                nocase=text_columns,
            )
        )
    return tuple(plan)


def existing_indexes(engine: Any, table: str) -> frozenset:
    """Index names already on `table` (ours and anyone else's)."""
    sql = "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=:t"
    try:
        with engine.connect() as conn:
            return frozenset(r[0] for r in conn.execute(text(sql), {"t": table}))
    except Exception as exc:  # noqa: BLE001 - a non-SQLite engine simply opts out
        logger.debug("studio: cannot list indexes on %s: %s", table, exc)
        return frozenset()


def missing_indexes(flow: str, engine: Any) -> Tuple[IndexSpec, ...]:
    """The planned indexes this database does not have yet.

    Cheap — one read of ``sqlite_master`` — so it is safe on the hot path. It is
    what makes `ensure_indexes` a no-op on every launch after the first.
    """
    plan = index_plan(flow)
    if not plan:
        return ()
    have = existing_indexes(engine, plan[0].table)
    return tuple(spec for spec in plan if spec.name not in have)


def auto_index_enabled() -> bool:
    """``STUDIO_AUTO_INDEX=off`` opts out of building indexes on first use.

    On by default. The app-built seed DB is indexed in place; a configured warehouse is
    never written, so its missing indexes go into a local copy (`studio.local_warehouse`).
    """
    return os.getenv("STUDIO_AUTO_INDEX", "on").strip().lower() != "off"


def filter_index_plan(flow: str = "gpr") -> Tuple[IndexSpec, ...]:
    """One single-column index per filter column — OPT-IN, never part of `index_plan`.

    On a huge table they take minutes and grow the file. They do NOT speed up building the
    cube: that is one ``GROUP BY`` over all ten filter columns, which no single-column index
    serves. What they speed up is the SQL FALLBACK — the per-column cascade a source too wide
    to cube still runs — so they are worth having on a warehouse the cube declines, and worth
    skipping on one it serves. Built only by ``studio.index_warehouse --filter-indexes``.
    """
    spec = get_flow_registry().get(flow)
    if spec is None:
        return ()
    return tuple(
        IndexSpec(name=f"{_PREFIX}_{spec.primary_table}_{column.name}",
                  table=spec.primary_table, columns=(column.name,))
        for column in spec.columns.values() if column.role in {"entity", "temporal"}
    )


def picker_index_plan(flow: str = "gpr") -> tuple[IndexSpec, ...]:
    """The index behind Setup's Carrier name list: one carrier's entities, in scope.

    That list is not in the filter cube, so each change of carrier or filter is a
    ``SELECT DISTINCT "Carrier_Name" … WHERE "Carrier_Group" IN (…)`` on the warehouse
    (``studio.data._distinct_where``). Two things set it apart from `index_plan`:

    * It compares text EXACTLY — the values come from the form's own lists — so the columns
      keep the default collation. The ``_nc`` indexes cannot be searched by it.
    * Only the warehouse is asked. A run's working book never is, so `ensure_indexes` leaves
      this one out rather than add an index build to every run.
    """
    spec = get_flow_registry().get(flow)
    if spec is None or CARRIER_NAME_COLUMN not in spec.columns:
        return ()
    scope = _columns_for(spec, ("carrier", "country", "year"))
    if not scope:
        return ()
    return (
        IndexSpec(
            name=f"{_PREFIX}_{spec.primary_table}_carrier_country_year_name".lower(),
            table=spec.primary_table,
            columns=(*scope, CARRIER_NAME_COLUMN),
        ),
    )


def missing_picker_indexes(flow: str, engine: Any) -> tuple[IndexSpec, ...]:
    """The picker index this database lacks — none when it has no Carrier name column."""
    plan = picker_index_plan(flow)
    if not plan or not inspect(engine).has_table(plan[0].table):
        return ()
    table = plan[0].table
    columns = {c["name"] for c in inspect(engine).get_columns(table)}
    present = existing_indexes(engine, table)
    return tuple(
        spec for spec in plan if set(spec.columns) <= columns and spec.name not in present
    )


def missing_filter_indexes(flow: str, engine: Any) -> Tuple[IndexSpec, ...]:
    """The filter-column indexes this database does not have yet.

    Only over columns the table really has: ``Quarter`` is declared for every GPR source
    but a warehouse without one gets it derived later, so it is not "missing" an index.
    """
    plan = filter_index_plan(flow)
    if not plan:
        return ()
    table = plan[0].table
    columns = {c["name"] for c in inspect(engine).get_columns(table)}
    present = existing_indexes(engine, table)
    return tuple(spec for spec in plan
                 if spec.columns[0] in columns and spec.name not in present)


def missing_index_specs(flows: Sequence[str], engine: Any) -> list[IndexSpec]:
    """The planned indexes this database lacks and could hold.

    A table or column the database does not have is skipped, not reported: a warehouse
    without the survey table is not missing survey indexes.
    """
    inspector = inspect(engine)
    columns = {
        table: {c["name"].lower() for c in inspector.get_columns(table)}
        for table in inspector.get_table_names()
    }
    return [
        spec
        for flow in flows
        for spec in (*missing_indexes(flow, engine), *missing_picker_indexes(flow, engine))
        if {c.lower() for c in spec.columns} <= columns.get(spec.table, set())
    ]


def missing_index_names(flows: Sequence[str], engine: Any) -> List[str]:
    """The names of `missing_index_specs`."""
    return [spec.name for spec in missing_index_specs(flows, engine)]


def ensure_indexes(flow: str = "gpr", engine: Any = None) -> List[str]:
    """Create any missing planned index. Returns the names actually created.

    One-time per database: the first call pays for the build, every later call
    costs one ``sqlite_master`` read. Failures are logged and swallowed — a
    warehouse we may not write to must still be queryable, just slower.
    """
    if engine is None:
        from studio.data import get_engine

        engine = get_engine()
    return create_indexes(missing_indexes(flow, engine), engine)


def ensure_picker_indexes(flow: str, engine: Any) -> List[str]:
    """Create the Carrier name picker's index if it is missing (see `picker_index_plan`)."""
    return create_indexes(missing_picker_indexes(flow, engine), engine)


def ensure_filter_indexes(flow: str, engine: Any) -> List[str]:
    """Create any missing opt-in filter-column index (see `filter_index_plan`)."""
    return create_indexes(missing_filter_indexes(flow, engine), engine)


def create_indexes(specs: Sequence[IndexSpec], engine: Any) -> List[str]:
    """Create each index in turn; returns the names created. A failure is logged, not raised."""
    made: List[str] = []
    started = time.time()
    for spec in specs:
        try:
            with engine.begin() as conn:
                conn.execute(text(spec.create_sql()))
            made.append(spec.name)
        except Exception as exc:  # noqa: BLE001 - never let indexing break a build
            logger.warning("studio: index %s failed: %s", spec.name, exc)
    if made:
        logger.info(
            "studio: built %d index(es) in %.1fs — one-time for this database",
            len(made),
            time.time() - started,
        )
    return made


# A database file larger than this builds its missing indexes on a background thread.
# Indexing an 80M-row book is minutes per index, and ``get_engine`` is first called from
# inside a request — so a synchronous build there is a page that hangs on first load with
# no explanation. A small book (the seed, a test fixture) still builds inline, where the
# seconds are invisible and a test can rely on the index being there.
_BACKGROUND_BYTES = 256 * 1024 * 1024


def builds_in_background(path: Any) -> bool:
    """True when the database file is too large to index while someone waits."""
    try:
        return bool(path) and os.path.getsize(path) >= _BACKGROUND_BYTES
    except OSError:
        return False


def _ensure_each(flows: Sequence[str], engine: Any) -> None:
    for flow in flows:
        try:
            ensure_indexes(flow, engine)
            ensure_picker_indexes(flow, engine)
        except Exception as exc:  # noqa: BLE001 - indexing must never block startup
            logger.warning("studio: analytics indexing for %s skipped: %s", flow, exc)


def ensure_indexes_soon(flows: Sequence[str], engine: Any) -> Optional[threading.Thread]:
    """``ensure_indexes`` for each flow — inline on a small database, else on ONE daemon thread.

    One thread for every flow, not one each: two ``CREATE INDEX`` on one SQLite file
    contend for its write lock, and the loser fails with "database is locked" after the
    busy timeout. Returns the thread when one was started. Nothing is started when nothing
    is missing, so every launch after the first pays a ``sqlite_master`` read and no thread.
    """
    pending = [
        flow
        for flow in flows
        if missing_indexes(flow, engine) or missing_picker_indexes(flow, engine)
    ]
    if not pending:
        return None
    if not builds_in_background(getattr(getattr(engine, "url", None), "database", None)):
        _ensure_each(pending, engine)
        return None
    logger.info("studio: building %s analytics indexes in the background (one-time for "
                "this database; decks built meanwhile are slower)", ", ".join(pending))
    thread = threading.Thread(target=_ensure_each, args=(pending, engine),
                              name="studio-index-build", daemon=True)
    thread.start()
    return thread
