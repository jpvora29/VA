"""Studio data access — engine resolution + DB-derived filter options.

LLM-free on purpose: this never imports ``core.initialization`` (which builds the
chatbot's Azure clients). It resolves a SQLite engine from the same ``DB_PATH`` the live
app uses, falling back to a deterministic seed DB for local dev. Filter dropdown
options come from the data itself — from the cached filter cube where it spans the
column, and a DISTINCT scan where it does not — so the form always reflects the real
data, with no dependency on the legacy ``config`` package.
"""
from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import create_engine, text

from core.registry import get_flow_registry
from logger import get_logger
from studio import cube_store, local_warehouse

logger = get_logger(__name__)


def _cache_dir() -> Path:
    """Where the option-list caches persist — the cube cache's folder, out of OneDrive.

    Persisted across launches so the expensive first-launch DISTINCT scans run once
    per DB, not on every start. Auto-invalidates when the DB file changes.
    """
    return cube_store.cache_dir()


@lru_cache(maxsize=1)
def get_engine():
    """The Studio SQLite engine, indexed for the queries a build actually runs.

    Order: ``STUDIO_DB_PATH`` → ``DB_PATH`` (the live app's DB) → a local seed DB
    built on first use. The seed path keeps dev/CI runnable without the production
    data while exercising the exact same primitives.

    A configured warehouse is opened READ-ONLY. It is a shared file (a OneDrive
    folder), and one user's app writing indexes into its synced copy is what forks
    it into conflict copies. Its indexes are best built once by whoever publishes it
    (``python -m studio.index_warehouse <path>``). When any is missing they are built
    here into a local copy, which this engine reads as soon as it is ready
    (:mod:`studio.local_warehouse`).

    The seed DB is the app's own file, so its indexes are still built here.
    """
    path = os.getenv("STUDIO_DB_PATH") or os.getenv("DB_PATH")
    if path:
        logger.info("studio: using DB at %s (read-only)", path)
        engine = local_warehouse.warehouse_engine(path)
        _prepare_warehouse(engine, path)
        return engine
    from studio.seed import ensure_seed_db

    seed = ensure_seed_db()
    logger.info("studio: no DB_PATH set; using seed DB at %s", seed)
    engine = create_engine(f"sqlite:///{seed}")
    _ensure_analytics_indexes(engine)
    return engine


def _prepare_warehouse(engine, path: str) -> None:
    """Build a configured warehouse's missing indexes into a local copy, or just warn."""
    from studio.indexes import auto_index_enabled

    if not auto_index_enabled():
        _warn_on_missing_indexes(engine, path)
        return
    try:
        local_warehouse.prepare_soon(path)
    except Exception as exc:  # noqa: BLE001 - indexing must never block startup
        logger.warning("studio: warehouse indexing skipped: %s", exc)


def _warn_on_missing_indexes(engine, path: str) -> None:
    """Say, once at startup, that a read-only warehouse will build slowly."""
    from studio.indexes import missing_index_names

    try:
        missing = missing_index_names(("gpr", "survey"), engine)
    except Exception as exc:  # noqa: BLE001 - a check must never block startup
        logger.warning("studio: could not check analytics indexes: %s", exc)
        return
    if missing:
        logger.warning(
            "studio: %d analytics index(es) missing on %s — deck builds will be much "
            "slower. Build them once on the published file: "
            "python -m studio.index_warehouse \"%s\"", len(missing), path, path)


def _ensure_analytics_indexes(engine) -> None:
    """Build the analytics indexes for every flow this database holds.

    Guarded end to end: opting out, a read-only file, or a flow whose table is not
    in this database all mean a slower build, never a broken one.
    """
    from studio.indexes import auto_index_enabled, ensure_indexes_soon

    if not auto_index_enabled():
        logger.info("studio: STUDIO_AUTO_INDEX=off — skipping analytics indexes")
        return
    try:
        ensure_indexes_soon(("gpr", "survey"), engine)
    except Exception as exc:  # noqa: BLE001 - indexing must never block startup
        logger.warning("studio: analytics indexing skipped: %s", exc)


_OPTION_CAP = 100_000  # effectively "all" for a dropdown, but bounds a pathological column


def _distinct(engine, table: str, column: str, limit: int = _OPTION_CAP) -> List[Any]:
    # Cap the scan at the SQL layer: on a huge table we only need enough distinct
    # values to populate a dropdown, and we never want to materialise millions.
    sql = (
        f'SELECT v FROM (SELECT DISTINCT "{column}" AS v FROM "{table}" '
        f'WHERE "{column}" IS NOT NULL) ORDER BY v LIMIT {int(limit)}'
    )
    try:
        with engine.connect() as conn:
            return [r.v for r in conn.execute(text(sql)).fetchall()]
    except Exception as exc:  # noqa: BLE001 - a missing column must not break the form
        logger.debug("distinct(%s.%s) failed: %s", table, column, exc)
        return []


@lru_cache(maxsize=128)
def _distinct_cached(table: str, column: str, limit: int = _OPTION_CAP) -> tuple:
    """Process-lifetime cache of a column's distinct values (the singleton engine).

    Distinct values are stable for a session, so the expensive scan runs once per
    column — the rest of the run is instant. Returns a tuple so it stays hashable.
    """
    return tuple(_distinct(get_engine(), table, column, limit))


@lru_cache(maxsize=256)
def _distinct_where(table: str, column: str, where_key: tuple, limit: int = _OPTION_CAP) -> tuple:
    """Cached distinct `column` values constrained by `where_key` (parametrised IN).

    `where_key` is a hashable tuple of ``(col, (v1, v2, …))`` pairs — the cascade
    constraints (e.g. Country values for a chosen Region)."""
    clauses = [f'"{column}" IS NOT NULL']
    params: Dict[str, Any] = {}
    for i, (col, vals) in enumerate(where_key):
        ph = []
        for j, v in enumerate(vals):
            k = f"w{i}_{j}"
            params[k] = v
            ph.append(f":{k}")
        clauses.append(f'"{col}" IN ({", ".join(ph)})')
    sql = (
        f'SELECT v FROM (SELECT DISTINCT "{column}" AS v FROM "{table}" '
        f'WHERE {" AND ".join(clauses)}) ORDER BY v LIMIT {int(limit)}'
    )
    try:
        with get_engine().connect() as conn:
            return tuple(r.v for r in conn.execute(text(sql), params).fetchall())
    except Exception as exc:  # noqa: BLE001
        logger.debug("distinct_where(%s.%s) failed: %s", table, column, exc)
        return ()


def _options(values: Iterable[Any]) -> List[Dict[str, Any]]:
    return [{"label": str(v), "value": v} for v in values]


def cube_columns(flow: str) -> Tuple[str, ...]:
    """The columns the filter cube spans — exactly the ones the form filters on.

    NOT every entity/temporal column: ``CLIENT_NAME`` and ``Billing_Date`` are entity and
    temporal too, and either would make the cube as big as the fact table. The cube exists to
    serve the filter cascade, so the filter vocabulary is its definition.
    """
    from studio.compute import FILTER_COLUMN          # lazy: keeps this module's imports thin

    spec = get_flow_registry().get(flow)
    if spec is None:
        return ()
    return tuple(c for c in FILTER_COLUMN.values() if c in spec.columns)


def cube_measure(flow: str) -> str | None:
    """The measure the flow's cubes carry, or None when it has none.

    The filter cascade never needs a measure, but the Setup preview's rollup does — and the
    two are the same distinct combinations at the same grain. Passing it here means BOTH are
    served by one artifact (:func:`studio.cube_store.load_or_build_sql`), so a cold start
    scans the fact table once instead of twice. On an 80M-row book that is the difference
    between one long first launch and two.
    """
    from core.analytics.sql import flow_spec, resolve_measure

    try:
        measure, _agg = resolve_measure(flow_spec(flow), "premium")
        return measure
    except Exception as exc:  # noqa: BLE001 - a flow with no premium measure still cascades
        logger.debug("cube_measure(%s) unavailable: %s", flow, exc)
        return None


def cascade_options(
    flow: str, columns: Sequence[str], selected: Dict[str, Any] | None = None
) -> Dict[str, List[Dict[str, Any]]]:
    """``{column: [{label, value}]}`` for a cascade — every requested column at once.

    Served from the cached filter cube (:mod:`studio.filter_cube`), so the ten Setup
    dropdowns cost one in-memory pass instead of ten ``SELECT DISTINCT … WHERE`` scans.

    The cube always spans the FULL filter vocabulary (:func:`cube_columns`), never just the
    requested columns — one cube is shared by every caller, and asking for one column must
    still honour constraints on the others. A column the cube cannot answer falls back to
    :func:`dependent_options`, so a source too wide to cube still works, just at the old speed.
    """
    from studio import cube_core, filter_cube

    spec = get_flow_registry().get(flow)
    if spec is None:
        return {}
    wanted = [c for c in columns if c in spec.columns]
    selected = {c: v for c, v in (selected or {}).items() if c in spec.columns}
    cube = filter_cube.sql_cube(get_engine(), spec.primary_table, cube_columns(flow),
                                cube_measure(flow))
    if cube is not None and not cube.can_answer(selected):
        # A constraint on a column outside the filter grain would be dropped, and the answer
        # would then offer values this selection excludes. Slow and right beats fast and wide.
        logger.warning("cascade_options: selection touches %s, outside the cube — using SQL",
                       ", ".join(cube_core.unknown_columns(cube.columns, selected)))
        cube = None
    cascaded = filter_cube.cascade(cube, selected) if cube is not None else {}

    out: Dict[str, List[Dict[str, Any]]] = {}
    for column in wanted:
        values = cascaded.get(column)
        if values is None:
            where = {c: v for c, v in selected.items() if c != column}
            out[column] = dependent_options(flow, column, where)
        else:
            out[column] = _options(values)
    return out


def dependent_options(
    flow: str, column: str, where: Dict[str, Any] | None = None
) -> List[Dict[str, Any]]:
    """`[{label, value}]` for `column`, optionally constrained by upstream selections.

    Columns are validated against the flow registry (injection guard). With no
    constraint this is the full (cached) distinct list — so it also serves the
    "give me the entire carrier list" case.

    One column at a time. For a whole form use :func:`cascade_options`, which answers
    every column from one cached pass instead of a query each.
    """
    spec = get_flow_registry().get(flow)
    if spec is None or column not in spec.columns:
        return []
    pairs = []
    for col, val in (where or {}).items():
        if col not in spec.columns:
            continue
        vals = val if isinstance(val, (list, tuple, set)) else [val]
        vals = tuple(v for v in vals if v not in (None, "", "all", "All"))
        if vals:
            pairs.append((col, vals))
    key = tuple(sorted(pairs))
    values = (
        _distinct_where(spec.primary_table, column, key)
        if key
        else _distinct_cached(spec.primary_table, column)
    )
    return _options(values)


def peer_members(flow: str, carrier: str, *, country=None, engine=None) -> List[str]:
    """The carrier's peers — see :func:`_peer_members`, cached (it is on the Setup hot path).

    The cache key carries the DATABASE signature, not just the arguments: the engine is
    resolved at call time, so a different (or refreshed) database must not be answered from
    another one's cache.

    ``engine`` asks a SPECIFIC database. The deck pipeline carries its own engine on the
    result (an injected test DB, a custom uploaded dataset), and answering it from the
    app-wide one returns a peer group whose carriers are not in the book being reported —
    which reads on the page as "this carrier has no peers".
    """
    key = tuple(country) if isinstance(country, (list, tuple, set)) else country
    if engine is not None:
        return list(_peer_members(flow, carrier, country=key, engine=engine))
    return list(_peer_members_cached(_db_signature(), flow, carrier, key))


@lru_cache(maxsize=512)
def _peer_members_cached(db_signature: str, flow: str, carrier: str, country) -> tuple:
    return tuple(_peer_members(flow, carrier, country=country))


def _peer_members(flow: str, carrier: str, *, country=None, engine=None) -> List[str]:
    """The carrier's existing peers from the flow's Peers table (empty if none).

    Scoped to ``country`` when the Peers table carries a country column, so Setup
    lists the peer group for the selected market — the same membership the deck's
    benchmark resolves (``core.analytics.library._peer_clauses``).

    Powers the peers panel: an empty list means "no peers exist for this carrier
    — pick custom peers instead"."""
    from core.analytics.sql import peer_country_column, resolve_engine

    spec = get_flow_registry().get(flow)
    peer = getattr(spec, "peer_columns", None) if spec else None
    if not spec or not peer or not carrier:
        return []
    eng = resolve_engine(engine) if engine is not None else get_engine()
    params: Dict[str, Any] = {"subject": carrier}
    where = [f'LOWER("{peer["key"]}") = LOWER(:subject)']
    ccol = peer_country_column(spec, eng)
    if ccol and country:
        cvals = list(country) if isinstance(country, (list, tuple, set)) else [country]
        cvals = [v for v in cvals if v not in (None, "", "all", "All")]
        if cvals:
            ph = []
            for j, v in enumerate(cvals):
                k = f"c{j}"
                params[k] = v
                ph.append(f"LOWER(:{k})")
            where.append(f'LOWER("{ccol}") IN ({", ".join(ph)})')
    sql = (
        f'SELECT DISTINCT "{peer["members"]}" AS m FROM "{peer["table"]}" '
        f'WHERE {" AND ".join(where)} ORDER BY m'
    )
    try:
        with eng.connect() as conn:
            return [r.m for r in conn.execute(text(sql), params).fetchall() if r.m]
    except Exception as exc:  # noqa: BLE001 — a Peers table shaped differently is not fatal
        logger.warning("peer_members(%s, %s) failed against %s: %s",
                       flow, carrier, peer.get("table"), exc)
        return []


def filter_options(flow: str, *, engine=None) -> Dict[str, List[Dict[str, Any]]]:
    """`{column: [{label, value}]}` for the columns the form filters on — the page's first render.

    Two things make this cheap on a large warehouse.

    It asks for the FILTER VOCABULARY (:func:`cube_columns`), not every entity/temporal column
    the schema has. ``CLIENT_NAME`` and ``Billing_Date`` are entity and temporal too, and both
    have row-level grain — scanning them cost more than every dropdown put together, and no
    control on the form offers either.

    And it answers from the filter cube (an unfiltered cascade IS each column's full value
    list), so it shares the one scan the cascade pays for rather than adding a DISTINCT per
    column. A flow the cube does not span falls back to exactly that, per column, as before.
    """
    spec = get_flow_registry().get(flow)
    if spec is None:
        return {}
    columns = cube_columns(flow)
    if not columns:
        columns = tuple(c.name for c in spec.columns.values()
                        if c.role in {"entity", "temporal"})
    return {col: opts for col, opts in cascade_options(flow, columns, {}).items() if opts}


# ── persisted filter-option cache (fast app launch) ──────────────────────────


def _db_signature() -> str:
    """Fingerprint the active DB (path + size + mtime) so the on-disk cache is
    reused across launches but invalidated automatically when the data changes."""
    db = get_engine().url.database or "memory"
    try:
        st = os.stat(db)
        return f"{db}|{st.st_size}|{int(st.st_mtime)}"
    except OSError:
        return str(db)


def _cache_file(flow: str) -> Path:
    sig = hashlib.blake2s(f"{flow}|{_db_signature()}".encode("utf-8"), digest_size=8).hexdigest()
    return _cache_dir() / f"filters_{flow}_{sig}.json"


def _read_disk_cache(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _write_disk_cache(path: Path, data: Dict[str, Any]) -> None:
    try:
        _cache_dir().mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        tmp.replace(path)  # atomic swap
    except OSError as exc:  # noqa: BLE001 - cache is best-effort
        logger.debug("filter cache write failed: %s", exc)


_MEM_CACHE: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}


def cached_filter_options(flow: str) -> Dict[str, List[Dict[str, Any]]]:
    """Filter options with a three-tier cache: in-memory → on-disk → DB scan.

    The disk tier is the launch-speed win — after the first build for a given DB,
    every app start reads a tiny JSON instead of re-scanning a huge table."""
    path = _cache_file(flow)
    key = str(path)
    if key in _MEM_CACHE:
        return _MEM_CACHE[key]
    disk = _read_disk_cache(path)
    if disk is not None:
        logger.info("studio: filter options from disk cache (%s)", path.name)
        _MEM_CACHE[key] = disk
        return disk
    logger.info("studio: building filter options (first launch for this DB)…")
    opts = filter_options(flow)
    _MEM_CACHE[key] = opts
    _write_disk_cache(path, opts)
    return opts


# ── the period profile: the latest billing month and the book's own quarter labels ──


_PERIOD_MEM: Dict[str, Dict[str, Any]] = {}


def _period_file(flow: str) -> Path:
    # "v2": the profile carries the quarter scopes; an older cache file lacks them.
    sig = hashlib.blake2s(f"period-v2|{flow}|{_db_signature()}".encode("utf-8"),
                          digest_size=8).hexdigest()
    return _cache_dir() / f"period_{flow}_{sig}.json"


def _scan_period_profile(flow: str) -> Dict[str, Any]:
    """One grouped read of the period columns: which quarters exist, and the latest month."""
    from studio import period as P

    spec = get_flow_registry().get(flow)
    if spec is None:
        return {}
    table = spec.primary_table
    from core.analytics.sql import table_columns

    columns = table_columns(get_engine(), table)
    parts = P.date_parts_sql(
        date_column="Billing_Date" if "Billing_Date" in columns else None,
        iso=P.is_iso_date(_distinct(get_engine(), table, "Billing_Date", 50))
        if "Billing_Date" in columns else False,
        month_name_column="Month_Name" if "Month_Name" in columns else None)
    latest = (f'MAX(CAST("Year" AS INTEGER) * 100 + {parts.month})'
              if parts is not None and "Year" in columns else "NULL")
    has_quarter = "Quarter" in columns
    # ONE pass: grouped by quarter when there is a quarter column, so the labels and the
    # latest month come back together rather than costing a scan each.
    sql = (f'SELECT "Quarter", {latest} FROM "{table}" GROUP BY "Quarter"' if has_quarter
           else f'SELECT NULL, {latest} FROM "{table}"')
    out: Dict[str, Any] = {"quarters": [], "latest": None}
    try:
        with get_engine().connect() as conn:
            rows = conn.execute(text(sql)).fetchall()
    except Exception as exc:  # noqa: BLE001 - the form still works without it
        logger.warning("studio: period profile for %s unavailable: %s", flow, exc)
        return out
    out["quarters"] = [r[0] for r in rows if r[0] not in (None, "")]
    best = max((int(r[1]) for r in rows if r[1]), default=None)
    if best:
        out["latest"] = [best // 100, best % 100]
    out.update(_scan_quarter_scopes(table, columns, parts, has_quarter))
    return out


def _scan_quarter_scopes(table: str, columns, parts, has_quarter: bool) -> Dict[str, Any]:
    """``{"scope_columns": [...], "scopes": [[region, country, carrier, year, quarter]…]}``.

    One DISTINCT pass, so Setup can offer only the quarters that hold data for the market
    and year picked (:mod:`studio.quarter_scope`) without a query per filter change.
    """
    from studio.quarter_scope import SCOPE_COLUMNS, quarter_label

    scope = [c for c in SCOPE_COLUMNS if c in columns]
    if has_quarter:
        quarter = '"Quarter"'
    elif parts is not None:
        quarter = f"(({parts.month}) + 2) / 3"
    else:
        return {}
    picked = ", ".join([f'"{c}"' for c in scope] + [quarter])
    try:
        with get_engine().connect() as conn:
            rows = conn.execute(text(f'SELECT DISTINCT {picked} FROM "{table}"')).fetchall()
    except Exception as exc:  # noqa: BLE001 - the form still offers every quarter without it
        logger.warning("studio: quarter scopes for %s unavailable: %s", table, exc)
        return {}
    scopes = [[*row[:-1], label] for row in rows
              if (label := quarter_label(row[-1], native=has_quarter))]
    return {"scope_columns": scope, "scopes": scopes}


def quarters_in_scope(where: Mapping[str, Any], flow: str = "gpr") -> Optional[List[str]]:
    """The quarter labels the warehouse holds under ``where`` (``{column: value(s)}``).

    ``None`` until the period profile has been read (the form then offers every quarter).
    """
    from studio.quarter_scope import quarters_in

    profile = period_profile(flow, wait=False) or {}
    if "scopes" not in profile:
        return None
    return quarters_in(profile["scopes"], profile.get("scope_columns") or [], where)


_PROFILE_THREADS: Dict[str, Any] = {}


def _profile_soon(flow: str) -> None:
    """Read the period profile on a daemon thread, once — so a form that asked without
    waiting finds it on its next look instead of never."""
    import threading

    running = _PROFILE_THREADS.get(flow)
    if running is not None and running.is_alive():
        return
    thread = threading.Thread(target=period_profile, args=(flow,), name="studio-period-profile",
                              daemon=True)
    _PROFILE_THREADS[flow] = thread
    thread.start()


def period_profile(flow: str = "gpr", *, wait: bool = True) -> Optional[Dict[str, Any]]:
    """``{"quarters": [the book's Quarter labels], "latest": [year, month]}`` — cached.

    Memory, then disk (keyed on the database's signature, like the filter options), then
    one scan. ``wait=False`` never scans: the Setup form asks that way and falls back to
    Q1–Q4 and "the latest month" until the startup warm-up has filled it in, because on an
    80M-row book that scan is minutes and the form must not wait for it.
    """
    path = _period_file(flow)
    key = str(path)
    if key in _PERIOD_MEM:
        return _PERIOD_MEM[key]
    disk = _read_disk_cache(path)
    if disk is not None:
        _PERIOD_MEM[key] = disk
        return disk
    if not wait:
        _profile_soon(flow)
        return None
    profile = _scan_period_profile(flow)
    _PERIOD_MEM[key] = profile
    _write_disk_cache(path, profile)
    return profile


def quarter_labels(flow: str = "gpr") -> List[str]:
    """The warehouse's own ``Quarter`` labels, once the warm-up has read them (else ``[]``)."""
    return list((period_profile(flow, wait=False) or {}).get("quarters") or [])


def warm_filter_cache(flow: str = "gpr") -> List[str]:
    """Build the on-disk cube now so the next app launch is instant. Returns a report.

    ONE artifact covers everything the Setup page asks of the data: the cascade's distinct
    combinations, the preview's premium rollup, and the initial dropdown lists. Run offline
    once per database — see ``python -m studio.warm_cache``.

    The report says how many combinations the book actually has, which is the number that
    decides whether the cube serves this warehouse at all: past ``STUDIO_CUBE_MAX_ROWS`` it
    declines and every filter change falls back to SQL."""
    from studio import cube_store, filter_cube

    spec = get_flow_registry().get(flow)
    if spec is None:
        return [f"no flow registered as {flow!r}"]

    columns = cube_columns(flow)
    measure = cube_measure(flow)
    cube = filter_cube.sql_cube(get_engine(), spec.primary_table, columns, measure)
    if cube is None:
        cap = cube_store.max_rows()
        return [f"{spec.primary_table}: too wide to cube — the Setup page will use SQL "
                f"(raise STUDIO_CUBE_MAX_ROWS above {cap:,} to cube it anyway)"]

    cached_filter_options(flow)                    # the initial lists, off the cube
    profile = period_profile(flow) or {}           # quarters + latest month, for Setup
    return [f"{spec.primary_table}: {cube.n_rows:,} combination(s) over "
            f"{len(columns)} column(s), measure={measure}",
            f"cached in {filter_cube.disk_dir()}",
            f"option lists cached in {_cache_file(flow).name}",
            f"latest billing month {profile.get('latest')}, "
            f"{len(profile.get('quarters') or [])} quarter label(s)"]
