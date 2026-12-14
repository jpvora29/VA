"""Read-only engines over the analytics warehouse file.

The warehouse is shared (a OneDrive folder users can write to), so the app must never
modify it: one user's app adding an index to their synced copy is enough for OneDrive
to fork the file into conflict copies. ``PRAGMA query_only`` makes every write on the
connection fail instead, whatever the folder permissions say. Indexes are built once,
by whoever publishes the file — ``python -m studio.index_warehouse <path>`` — or, when
that was not done, into Studio's own local copy (``studio.local_warehouse``).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool


def readonly_sqlite_engine(
    path: Any, current_file: Callable[[], Path] | None = None
) -> Engine:
    """A SQLAlchemy engine over ``path`` on which every write raises.

    ``current_file`` names the file to open, asked afresh for each connection, when the
    data can be served from somewhere other than ``path``. Nothing is pooled then, so a
    change of file takes effect on the next query.
    """
    if current_file is None:
        engine = create_engine(f"sqlite:///{path}")
    else:
        engine = create_engine(
            f"sqlite:///{path}",
            creator=lambda: sqlite3.connect(current_file(), check_same_thread=False),
            poolclass=NullPool,
        )
    event.listen(engine, "connect", _make_query_only)
    return engine


def _make_query_only(dbapi_connection: Any, _connection_record: Any) -> None:
    dbapi_connection.execute("PRAGMA query_only = ON")
