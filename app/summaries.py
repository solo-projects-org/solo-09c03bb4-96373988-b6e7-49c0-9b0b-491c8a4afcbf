"""Materialised monthly overview ("fast read" path).

Why this module exists
----------------------
The home page and ``GET /api/months`` used to recompute every month's
completeness by loading *all* hourly rows of every month into Python on each
request (``pricing.month_overview``).  Once a month has accumulated thousands
of hourly readings that becomes the dominant cost of the landing page.

The operator can now explicitly build a summary for any month that already
has readings (no re-upload of old CSVs).  The resulting ``month_summaries``
row is the fast-read source:

* Build / activate is one ``BEGIN IMMEDIATE`` transaction that aggregates the
  readings and upserts the ready row together.  The reserved write lock means
  no supplement/correction can commit between the aggregation snapshot and
  activation -- a supplement already effective during consolidation is
  counted by the build itself.
* Every successful CSV batch that touches a month with a *ready* summary
  refreshes that row inside the batch's own transaction
  (``refresh_ready_summary`` in ``app.importing.commit_batch``).  Readings
  and summary therefore commit or roll back as one unit; a rejected batch or
  a write failure leaves the summary untouched.
* Months without a row, with a ``failed`` row, or whose summary no longer
  matches the readings aggregates are served from the hourly details exactly
  as before and the build can be retried.
* The summary lives in SQLite (the same data volume as the readings), so the
  fast path survives process / container restarts.

The public overview dictionaries keep the exact original field set of
``pricing.month_overview`` (``month, meter_count, reading_count,
expected_hours, complete_meter_count, missing_meter_count, last_update``);
the richer ``build_overview`` items additionally carry UI metadata prefixed
with ``_``.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from typing import Any

from .config import MONTH_RE
from .pricing import expected_hours_for_month, load_month_rows

logger = logging.getLogger(__name__)

OVERVIEW_FIELDS: tuple[str, ...] = (
    "month",
    "meter_count",
    "reading_count",
    "expected_hours",
    "complete_meter_count",
    "missing_meter_count",
    "last_update",
)

_MONTH_RE = re.compile(MONTH_RE)
_MISSING_JSON_MAX = 20000


class SummaryBuildError(ValueError):
    """The summary cannot be built for a client-fixable reason."""


def valid_summary_month(month: str | None) -> bool:
    return bool(month and _MONTH_RE.match(month))


# ---------------------------------------------------------------------------
# Aggregation from the effective readings (detail path / build source)
# ---------------------------------------------------------------------------

def aggregate_month(conn: sqlite3.Connection, month: str) -> dict[str, Any]:
    """Compute the canonical overview stats for one month from its rows.

    Uses ``load_month_rows`` -- one SELECT of the month's hourly snapshot --
    so callers inside a transaction see a single consistent committed state
    (including the caller's own uncommitted upserts when invoked from
    ``commit_batch``).
    """
    expected = expected_hours_for_month(month)
    grouped = load_month_rows(conn, month)
    last_update = conn.execute(
        "SELECT MAX(updated_at) AS last_update FROM readings WHERE month = ?",
        (month,),
    ).fetchone()["last_update"]

    missing_meters: list[dict[str, Any]] = []
    complete_count = 0
    reading_count = 0
    for meter_id in sorted(grouped):
        rows = grouped[meter_id]
        reported = len(rows)  # PK (meter_id, hour_start) -> one row per hour
        reading_count += reported
        if reported >= expected:
            complete_count += 1
        else:
            missing_meters.append(
                {
                    "meter_id": meter_id,
                    "reported_hours": reported,
                    "missing_hours": expected - reported,
                }
            )

    return {
        "month": month,
        "meter_count": len(grouped),
        "reading_count": reading_count,
        "expected_hours": expected,
        "complete_meter_count": complete_count,
        "missing_meter_count": len(missing_meters),
        "last_update": last_update,
        "missing_meters": missing_meters,
    }


def _missing_json(missing_meters: list[dict[str, Any]]) -> str:
    text = json.dumps(missing_meters, ensure_ascii=False, separators=(",", ":"))
    if len(text) > _MISSING_JSON_MAX:  # defensive: keeps the column bounded
        text = json.dumps(
            missing_meters[: max(1, _MISSING_JSON_MAX // 40)],
            ensure_ascii=False,
            separators=(",", ":"),
        )
    return text


def _summary_to_stats(row: sqlite3.Row) -> dict[str, Any]:
    try:
        missing = json.loads(row["missing_meters_json"] or "[]")
        if not isinstance(missing, list):
            missing = []
    except (ValueError, TypeError):
        missing = []
    return {
        "month": row["month"],
        "meter_count": row["meter_count"],
        "reading_count": row["reading_count"],
        "expected_hours": row["expected_hours"],
        "complete_meter_count": row["complete_meter_count"],
        "missing_meter_count": row["missing_meter_count"],
        "last_update": row["last_update"],
        "missing_meters": missing,
        "status": row["status"],
        "build_attempts": row["build_attempts"],
        "error": row["error"],
        "built_at": row["built_at"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# Build / retry
# ---------------------------------------------------------------------------

def _upsert_ready(
    conn: sqlite3.Connection, month: str, stats: dict[str, Any], now_text: str
) -> tuple[int, str]:
    prev = conn.execute(
        "SELECT build_attempts, built_at FROM month_summaries WHERE month = ?",
        (month,),
    ).fetchone()
    attempts = (prev["build_attempts"] if prev else 0) + 1
    built_at = prev["built_at"] if prev is not None and prev["built_at"] else now_text
    conn.execute(
        """
        INSERT INTO month_summaries (
            month, status, meter_count, reading_count, expected_hours,
            complete_meter_count, missing_meter_count, missing_meters_json,
            last_update, build_attempts, error, built_at, updated_at
        ) VALUES (
            ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?
        )
        ON CONFLICT(month) DO UPDATE SET
            status                 = 'ready',
            meter_count            = excluded.meter_count,
            reading_count          = excluded.reading_count,
            expected_hours         = excluded.expected_hours,
            complete_meter_count   = excluded.complete_meter_count,
            missing_meter_count    = excluded.missing_meter_count,
            missing_meters_json    = excluded.missing_meters_json,
            last_update            = excluded.last_update,
            build_attempts         = ?,
            error                  = NULL,
            updated_at             = excluded.updated_at
        """,
        (
            month,
            stats["meter_count"],
            stats["reading_count"],
            stats["expected_hours"],
            stats["complete_meter_count"],
            stats["missing_meter_count"],
            _missing_json(stats["missing_meters"]),
            stats["last_update"],
            attempts,
            built_at,
            now_text,
            attempts,
        ),
    )
    return attempts, built_at


def _record_failed_attempt(
    conn: sqlite3.Connection, month: str, error_text: str, now_text: str
) -> None:
    """Persist a failed build so the UI can show it and offer a retry.

    A previously *ready* summary is never downgraded by a failed rebuild:
    the last good fast-read row keeps serving until a rebuild succeeds.
    """
    try:
        prev = conn.execute(
            "SELECT status, build_attempts FROM month_summaries WHERE month = ?",
            (month,),
        ).fetchone()
        if prev is not None and prev["status"] == "ready":
            with conn:
                conn.execute(
                    """
                    UPDATE month_summaries
                       SET build_attempts = build_attempts + 1,
                           error = ?,
                           updated_at = ?
                     WHERE month = ? AND status = 'ready'
                    """,
                    (error_text[:500], now_text, month),
                )
            return
        attempts = (prev["build_attempts"] if prev else 0) + 1
        with conn:
            conn.execute(
                """
                INSERT INTO month_summaries (
                    month, status, meter_count, reading_count, expected_hours,
                    complete_meter_count, missing_meter_count, missing_meters_json,
                    last_update, build_attempts, error, built_at, updated_at
                ) VALUES (?, 'failed', 0, 0, 0, 0, 0, '[]', NULL, ?, ?, ?, ?)
                ON CONFLICT(month) DO UPDATE SET
                    status                = 'failed',
                    meter_count           = 0,
                    reading_count         = 0,
                    expected_hours        = 0,
                    complete_meter_count  = 0,
                    missing_meter_count   = 0,
                    missing_meters_json   = '[]',
                    last_update           = NULL,
                    build_attempts        = excluded.build_attempts,
                    error                 = excluded.error,
                    updated_at            = excluded.updated_at
                """,
                (month, attempts, error_text[:500], now_text, now_text),
            )
    except Exception:  # noqa: BLE001 - failure recording must not mask the cause
        logger.exception("could not record failed summary build for %s", month)


def build_month_summary(
    conn: sqlite3.Connection, month: str, now_text: str
) -> dict[str, Any]:
    """Build (or rebuild) and activate the fast summary for ``month``.

    The aggregation and the summary write happen in one ``BEGIN IMMEDIATE``
    transaction.  On any error the build transaction is rolled back (the
    readings and any previous good summary are untouched) and a failed
    attempt is recorded best-effort.
    """
    if not valid_summary_month(month):
        raise SummaryBuildError(f"月份参数格式应为 YYYY-MM，收到：{month!r}")

    # A fresh request-scoped connection is normally autocommit-ish; an
    # explicit IMMEDIATE lock is what closes the consolidate-vs-import gap.
    conn.execute("BEGIN IMMEDIATE")
    try:
        stats = aggregate_month(conn, month)
        if stats["reading_count"] == 0:
            raise SummaryBuildError(
                f"月份 {month} 还没有任何读数，无法建立汇总；请先导入该月 CSV。"
            )
        attempts, built_at = _upsert_ready(conn, month, stats, now_text)
        conn.execute("COMMIT")
    except Exception as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        _record_failed_attempt(conn, month, f"{type(exc).__name__}: {exc}", now_text)
        raise

    stats["status"] = "ready"
    stats["build_attempts"] = attempts
    stats["built_at"] = built_at
    stats["updated_at"] = now_text
    logger.info(
        "month summary built for %s: meters=%d rows=%d complete=%d missing=%d",
        month,
        stats["meter_count"],
        stats["reading_count"],
        stats["complete_meter_count"],
        stats["missing_meter_count"],
    )
    return stats


def refresh_ready_summary(
    conn: sqlite3.Connection, month: str, now_text: str
) -> dict[str, Any] | None:
    """Refresh a ready summary from the connection's current snapshot.

    Called inside ``commit_batch``'s transaction *after* the readings upserts,
    so the recomputed aggregate already includes the batch's own writes and
    the summary update commits atomically with them.  Returns ``None`` when
    the month has no ready summary (explicit build is still required).
    """
    row = conn.execute(
        "SELECT status FROM month_summaries WHERE month = ?", (month,)
    ).fetchone()
    if row is None or row["status"] != "ready":
        return None

    stats = aggregate_month(conn, month)
    prev = conn.execute(
        "SELECT build_attempts, built_at FROM month_summaries WHERE month = ?",
        (month,),
    ).fetchone()
    conn.execute(
        """
        UPDATE month_summaries
           SET meter_count          = ?,
               reading_count        = ?,
               expected_hours       = ?,
               complete_meter_count = ?,
               missing_meter_count  = ?,
               missing_meters_json  = ?,
               last_update          = ?,
               updated_at           = ?
         WHERE month = ? AND status = 'ready'
        """,
        (
            stats["meter_count"],
            stats["reading_count"],
            stats["expected_hours"],
            stats["complete_meter_count"],
            stats["missing_meter_count"],
            _missing_json(stats["missing_meters"]),
            stats["last_update"],
            now_text,
            month,
        ),
    )
    stats["build_attempts"] = prev["build_attempts"] if prev else 0
    stats["built_at"] = prev["built_at"] if prev else now_text
    return stats


# ---------------------------------------------------------------------------
# Overview read (hybrid fast/detail)
# ---------------------------------------------------------------------------

def _raw_month_aggregates(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = conn.execute(
        """
        SELECT month,
               COUNT(*)                 AS reading_count,
               COUNT(DISTINCT meter_id) AS meter_count,
               MAX(updated_at)          AS last_update
          FROM readings
         GROUP BY month
        """
    ).fetchall()
    return {row["month"]: row for row in rows}


def _summary_rows(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM month_summaries").fetchall()
    return {row["month"]: row for row in rows}


def build_overview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return the home-page / API overview items, newest month first.

    Each item contains the original seven overview fields plus ``_``-prefixed
    UI metadata (fast-read state, build timing/error, missing meter list).

    All statements run inside one read transaction so a single overview is
    computed from one committed snapshot.  Ready summaries whose aggregate
    columns still match the readings GROUP BY are used directly -- the hourly
    detail rows of those months are never loaded.  Everything else falls back
    to the historical detail scan.
    """
    began_tx = not conn.in_transaction
    if began_tx:
        conn.execute("BEGIN")
    try:
        raw_by_month = _raw_month_aggregates(conn)
        summary_by_month = _summary_rows(conn)

        items: list[dict[str, Any]] = []
        for month in sorted(raw_by_month, reverse=True):
            raw = raw_by_month[month]
            expected = expected_hours_for_month(month)
            srow = summary_by_month.get(month)

            use_fast = False
            state = "none"
            item: dict[str, Any] = {
                "month": month,
                "meter_count": raw["meter_count"],
                "reading_count": raw["reading_count"],
                "expected_hours": expected,
                "complete_meter_count": 0,
                "missing_meter_count": 0,
                "last_update": raw["last_update"],
                # UI metadata
                "_fast": False,
                "_state": "none",          # ready | failed | stale | none
                "_built_at": None,
                "_updated_at": None,
                "_error": None,
                "_build_attempts": 0,
                "missing_meters": [],
            }

            if srow is not None and srow["status"] == "ready":
                matches = (
                    srow["reading_count"] == raw["reading_count"]
                    and srow["meter_count"] == raw["meter_count"]
                    and srow["expected_hours"] == expected
                    and (srow["last_update"] or None) == (raw["last_update"] or None)
                )
                if matches:
                    use_fast = True
                    state = "ready"
                    stats = _summary_to_stats(srow)
                    item.update(
                        {
                            "complete_meter_count": srow["complete_meter_count"],
                            "missing_meter_count": srow["missing_meter_count"],
                            "missing_meters": stats["missing_meters"],
                            "_fast": True,
                            "_state": "ready",
                            "_built_at": srow["built_at"],
                            "_updated_at": srow["updated_at"],
                            "_error": srow["error"],
                            "_build_attempts": srow["build_attempts"],
                        }
                    )
                else:
                    state = "stale"
                    item["_state"] = "stale"
                    item["_built_at"] = srow["built_at"]
                    item["_updated_at"] = srow["updated_at"]
                    item["_build_attempts"] = srow["build_attempts"]
            elif srow is not None and srow["status"] == "failed":
                state = "failed"
                item["_state"] = "failed"
                item["_error"] = srow["error"]
                item["_build_attempts"] = srow["build_attempts"]
                item["_updated_at"] = srow["updated_at"]

            if not use_fast:
                # Historical detail path: load this month's hourly snapshot and
                # derive completeness with the exact original semantics.
                stats = aggregate_month(conn, month)
                item["complete_meter_count"] = stats["complete_meter_count"]
                item["missing_meter_count"] = stats["missing_meter_count"]
                item["missing_meters"] = stats["missing_meters"]
                if state == "none":
                    item["_state"] = "detail"

            items.append(item)
        return items
    finally:
        if began_tx:
            conn.commit()


def month_overview(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Backward-compatible overview with exactly the original seven fields."""
    return [{field: item[field] for field in OVERVIEW_FIELDS}
            for item in build_overview(conn)]


def summary_status_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Lightweight status map for callers that only need build-state UI."""
    rows = conn.execute("SELECT * FROM month_summaries").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        out[row["month"]] = _summary_to_stats(row)
    return out
