"""Studio's own indexed copy of a warehouse that was published without its indexes.

The configured warehouse is shared through OneDrive and is never written by the app: one
user's index build is enough to fork the file into conflict copies. Reading it unindexed
is the other bad choice, because every query is then a full scan. So when an index is
missing — a file published without them, or an app update that plans a new one — Studio
builds the indexes into a private copy on this machine and reads that instead:

    shared warehouse  --(copy, once per data release)-->  %LOCALAPPDATA%\\VA\\cache\\warehouse

A small file is prepared before the first query. A large one takes minutes, so it is
prepared in the background: Studio reads the shared file until the copy is ready, then
moves to it without a restart. A copy is named after the source's path, size and modified
time, so a new data release is never answered from an old copy.

Publishing with ``python -m studio.index_warehouse`` still beats this: then nothing is
missing, no copy is made, and no user waits. ``STUDIO_AUTO_INDEX=off`` turns copying off.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

from core.readonly_sqlite import readonly_sqlite_engine
from logger import get_logger
from studio import cube_store
from studio.indexes import (
    auto_index_enabled,
    builds_in_background,
    create_indexes,
    missing_index_specs,
)

logger = get_logger(__name__)

FLOWS = ("gpr", "survey")

# The copy plus its indexes plus the sort space each index build needs, as a multiple of
# the source file. Short of that the copy is not attempted.
_SPACE_FACTOR = 3.0

# How long an index build on a copy already in use waits for a reader to finish.
_BUSY_SECONDS = 60

# One preparation at a time in this process: two would fight over one file.
_preparing = threading.Lock()


# ── which file to read ───────────────────────────────────────────────────────


def warehouse_engine(source: str | Path) -> Engine:
    """A read-only engine on ``source`` that reads its indexed copy whenever one is ready.

    The engine keeps the source's own URL, so every cache keyed on the source's path, size
    and modified time stays valid when reading moves to the copy.
    """
    return readonly_sqlite_engine(source, current_file=lambda: readable_path(source))


def readable_path(source: str | Path) -> Path:
    """The file to read for ``source`` right now: its indexed copy, else itself."""
    if not auto_index_enabled():
        return Path(source)
    try:
        copy = copy_path(source)
    except OSError:
        return Path(source)
    return copy if copy.exists() else Path(source)


def copy_path(source: str | Path) -> Path:
    """Where the copy of this exact version of ``source`` lives."""
    stat = os.stat(source)
    version = _digest(stat.st_size, stat.st_mtime_ns)
    return copies_dir() / f"{_source_key(source)}_{version}.db"


def copies_dir() -> Path:
    return cube_store.cache_dir() / "warehouse"


def _source_key(source: str | Path) -> str:
    return _digest(str(Path(source).resolve()))


def _digest(*parts: object) -> str:
    return hashlib.blake2s(repr(parts).encode("utf-8"), digest_size=8).hexdigest()


# ── building it ──────────────────────────────────────────────────────────────


def prepare_soon(source: str | Path) -> threading.Thread | None:
    """Build whatever is missing: at once for a small file, else on a daemon thread.

    Returns the thread when one was started. Costs a read of ``sqlite_master`` when
    nothing is missing.
    """
    drop_old_copies(source)
    if not missing_names(readable_path(source)):
        return None
    if not builds_in_background(source):
        prepare(source)
        return None
    logger.info(
        "studio: %s has no Studio indexes. Building them into a local copy in the "
        "background; Studio is slower until that finishes",
        source,
    )
    thread = threading.Thread(
        target=prepare, args=(source,), name="studio-warehouse-copy", daemon=True
    )
    thread.start()
    return thread


def prepare(source: str | Path) -> bool:
    """Make sure the file Studio reads for ``source`` has every index. True when it does.

    Never raises: without a copy Studio still works on the shared file, only slower.
    """
    with _preparing:
        try:
            _build_what_is_missing(Path(source))
            missing = missing_names(readable_path(source))
        except Exception as exc:  # noqa: BLE001 - indexing must never stop Studio
            logger.warning("studio: local indexed copy not built (%s)", exc)
            return False
    if missing:
        logger.warning(
            "studio: reading %s with %d index(es) missing", source, len(missing)
        )
    return not missing


def missing_names(path: str | Path) -> list[str]:
    """The index names the database file at ``path`` still needs."""
    engine = readonly_sqlite_engine(path)
    try:
        return [spec.name for spec in missing_index_specs(FLOWS, engine)]
    finally:
        engine.dispose()


def drop_old_copies(source: str | Path) -> None:
    """Delete copies of earlier versions of ``source``, and half-built ones."""
    current = copy_path(source).name
    for path in copies_dir().glob(f"{_source_key(source)}_*"):
        if path.name.startswith(current):  # the copy, or its live journal
            continue
        try:
            path.unlink()
        except OSError:  # open in another running app; the next launch gets it
            logger.debug("studio: old warehouse copy still in use: %s", path)


def _build_what_is_missing(source: Path) -> None:
    current = readable_path(source)
    if not missing_names(current):
        return
    if current == source:
        _build_copy(source, copy_path(source))
    else:  # an app update planned a new index; the copy is ours, so add it in place
        _add_indexes(current)


def _build_copy(source: Path, copy: Path) -> None:
    """Copy and index under a temporary name, so a half-built file is never read."""
    copy.parent.mkdir(parents=True, exist_ok=True)
    _require_space(source, copy.parent)
    started = time.time()
    partial = copy.with_name(f"{copy.stem}.{os.getpid()}.building")
    partial.unlink(missing_ok=True)
    try:
        _copy_database(source, partial)
        _add_indexes(partial, fast=True)
        if copy_path(source) != copy:
            raise RuntimeError("the warehouse changed while it was being copied")
        if not copy.exists():  # a second running app may have finished first
            partial.replace(copy)
    finally:
        partial.unlink(missing_ok=True)
    logger.info(
        "studio: local indexed copy ready in %.1fs: %s", time.time() - started, copy
    )


def _require_space(source: Path, directory: Path) -> None:
    needed = source.stat().st_size * _SPACE_FACTOR
    free = shutil.disk_usage(directory).free
    if free < needed:
        raise RuntimeError(
            f"it needs about {needed / 1e9:.1f} GB free, and {directory} has {free / 1e9:.1f} GB"
        )


def _copy_database(source: Path, target: Path) -> None:
    """SQLite's own backup, so a file that is being read or has a WAL copies whole."""
    reader = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    writer = sqlite3.connect(target)
    try:
        reader.backup(writer)
    finally:
        writer.close()
        reader.close()


def _add_indexes(path: Path, *, fast: bool = False) -> None:
    """Build every missing index on our own file; raise if one is still missing after."""
    engine = create_engine(
        f"sqlite:///{path}", poolclass=NullPool, connect_args={"timeout": _BUSY_SECONDS}
    )
    if fast:
        event.listen(engine, "connect", _skip_journal)
    create_indexes(missing_index_specs(FLOWS, engine), engine)
    missing = missing_index_specs(FLOWS, engine)
    if missing:
        raise RuntimeError(f"{len(missing)} index(es) could not be built")


def _skip_journal(connection: sqlite3.Connection, _record: object) -> None:
    """No journal and no fsync: an interrupted build is thrown away, not recovered."""
    connection.execute("PRAGMA journal_mode=OFF")
    connection.execute("PRAGMA synchronous=OFF")
