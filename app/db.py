"""SQLite access layer.

The database is the single source of truth for "the effective readings":
CSV imports are validated fully in Python and then applied in one transaction
as upserts keyed by (meter_id, hour_start).  A rejected batch never touches
the readings table.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from flask import current_app, g

from .config import default_db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    meter_id    TEXT    NOT NULL,
    hour_start  TEXT    NOT NULL,          -- Beijing wall time 'YYYY-MM-DD HH:MM:SS'
    month       TEXT    NOT NULL,          -- 'YYYY-MM' (Beijing month)
    wh          INTEGER NOT NULL CHECK (wh >= 0),
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (meter_id, hour_start)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_readings_month ON readings (month, meter_id);

CREATE TABLE IF NOT EXISTS import_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    filename      TEXT    NOT NULL,
    month         TEXT,                     -- inferred / selected month (may be null on format failure)
    status        TEXT    NOT NULL,         -- 'success' | 'rejected'
    row_count     INTEGER NOT NULL DEFAULT 0,
    inserted      INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    unchanged     INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS schemes (
    role          TEXT PRIMARY KEY CHECK (role IN ('old', 'new')),
    prices_json   TEXT NOT NULL,            -- 24 decimal strings, index = hour of day
    threshold_kwh TEXT NOT NULL,
    surcharge     TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- Materialised monthly overview (the "fast read" path for the home page and
-- /api/months).  A row is created only when the operator explicitly builds a
-- month summary.  'ready' rows are refreshed inside the SAME transaction as
-- every successful readings batch (see app.summaries.refresh_ready_summary),
-- so supplements/corrections and the summary always commit together.
-- A 'failed' row only records the last build error; the overview then falls
-- back to scanning hourly details and the build can be retried.
CREATE TABLE IF NOT EXISTS month_summaries (
    month                 TEXT PRIMARY KEY,   -- 'YYYY-MM' (Beijing month)
    status                TEXT NOT NULL CHECK (status IN ('ready', 'failed')),
    meter_count           INTEGER NOT NULL DEFAULT 0,
    reading_count         INTEGER NOT NULL DEFAULT 0,
    expected_hours        INTEGER NOT NULL DEFAULT 0,
    complete_meter_count  INTEGER NOT NULL DEFAULT 0,
    missing_meter_count   INTEGER NOT NULL DEFAULT 0,
    missing_meters_json   TEXT NOT NULL DEFAULT '[]',
        -- [{"meter_id": str, "reported_hours": int, "missing_hours": int}]
    last_update           TEXT,               -- MAX(readings.updated_at) at refresh
    build_attempts        INTEGER NOT NULL DEFAULT 0,
    error                 TEXT,
    built_at              TEXT NOT NULL,
    updated_at            TEXT NOT NULL
);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    # Switching a fresh database into WAL can race when several processes or
    # Gunicorn workers boot at the same instant against an empty volume (the
    # losing PRAGMA can surface SQLITE_BUSY immediately).  Retry briefly so
    # worker boot / the first request never fails for that startup race.
    for attempt in range(100):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == 99:
                raise
            time.sleep(0.1)
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_db() -> sqlite3.Connection:
    """Connection scoped to the current Flask request/app context."""
    if "db" not in g:
        db_path = current_app.config.get("DB_PATH")
        conn = connect(db_path)
        init_db(conn)
        g.db = conn
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Any) -> None:
    app.teardown_appcontext(close_db)
    # Ensure the schema exists even for short-lived scripts / test clients.
    db_path = app.config.get("DB_PATH")
    conn = connect(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()
