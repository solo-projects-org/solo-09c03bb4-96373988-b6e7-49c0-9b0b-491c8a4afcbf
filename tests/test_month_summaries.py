"""Tests for the materialised monthly summary (fast home / /api/months).

Covers the task contract:
* building a summary from already-imported readings without re-upload;
* identical statistics/fields on the fast path and the detail path;
* the first fast query after switching counts supplements effective during
  consolidation (including a build-vs-import interleaving);
* failed builds keep detail numbers and can be retried;
* ready summaries refresh in the same transaction as reading batches and
  roll back together with a failed write;
* the fast path survives an app/process restart and no longer scans hourly
  detail rows for a ready month.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import pytest

from app import create_app
from app.db import get_db
from app.importing import commit_batch, parse_csv
from app.summaries import month_overview

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
MAIN_SAMPLE = SAMPLES / "sample_readings_2026-11.csv"
SUPPLEMENT = SAMPLES / "supplement_2026-11.csv"
CORRECTION = SAMPLES / "correction_2026-11.csv"

ORIGINAL_MONTH_FIELDS = {
    "month",
    "meter_count",
    "reading_count",
    "expected_hours",
    "complete_meter_count",
    "missing_meter_count",
    "last_update",
}


@pytest.fixture()
def app(tmp_path):
    application = create_app(
        {"TESTING": True, "DB_PATH": str(tmp_path / "summary-test.db"), "SECRET_KEY": "t"}
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def upload(client, path: Path, month: str | None = None):
    data = {"month": month} if month else {}
    with path.open("rb") as fh:
        data["file"] = (fh, path.name)
        return client.post("/api/import", data=data, content_type="multipart/form-data")


def api_months(client):
    resp = client.get("/api/months")
    assert resp.status_code == 200
    return resp.get_json()["months"]


def summary_row(app, month="2026-11"):
    with app.app_context():
        conn = get_db()
        return conn.execute(
            "SELECT * FROM month_summaries WHERE month=?", (month,)
        ).fetchone()


# ---------------------------------------------------------------------------
# Contract / field compatibility
# ---------------------------------------------------------------------------

def test_api_months_uses_original_fields_and_detail_before_build(client, app):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200

    months = api_months(client)
    assert len(months) == 1
    assert set(months[0].keys()) == ORIGINAL_MONTH_FIELDS
    m = months[0]
    assert m == {
        "month": "2026-11",
        "meter_count": 7,
        "reading_count": 5016,
        "expected_hours": 720,
        "complete_meter_count": 6,
        "missing_meter_count": 1,
        "last_update": m["last_update"],  # import timestamp, format checked below
    }
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", m["last_update"])

    # Home page answers "which month still has unread meters" with names.
    home = client.get("/").get_data(as_text=True)
    assert "还有月份没抄齐" in home
    assert "M007" in home and "缺 24h" in home
    assert "建月汇总" in home and "按明细实时统计" in home


def test_build_summary_via_api_and_html_then_fast_path_matches_detail(client, app):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200

    resp = client.post("/api/months/2026-11/summary/build")
    assert resp.status_code == 200, resp.data
    body = resp.get_json()
    assert body["ok"] is True
    s = body["summary"]
    assert s["reading_count"] == 5016
    assert s["meter_count"] == 7
    assert s["complete_meter_count"] == 6
    assert s["missing_meter_count"] == 1
    assert s["missing_meters"] == [
        {"meter_id": "M007", "reported_hours": 696, "missing_hours": 24}
    ]

    row = summary_row(app)
    assert row["status"] == "ready"
    assert row["build_attempts"] == 1
    assert json.loads(row["missing_meters_json"])[0]["meter_id"] == "M007"

    # /api/months now serves exactly the same original fields/values.
    months = api_months(client)
    assert set(months[0].keys()) == ORIGINAL_MONTH_FIELDS
    assert months[0]["reading_count"] == 5016
    assert months[0]["complete_meter_count"] == 6
    assert months[0]["missing_meter_count"] == 1

    # Home renders the fast badge and rebuild action (the build button itself
    # is replaced by the rebuild button; the explanatory hint still names it).
    home = client.get("/").get_data(as_text=True)
    assert "快读已建" in home and "重建" in home
    assert 'type="submit">⚡ 建月汇总</button>' not in home

    # HTML build route (rebuild) redirects back to the home anchor.
    html_resp = client.post("/months/2026-11/summary/build")
    assert html_resp.status_code == 302
    assert html_resp.headers["Location"].endswith("/#months")
    assert summary_row(app)["build_attempts"] == 2


def test_build_rejects_month_without_readings(client):
    resp = client.post("/api/months/2026-09/summary/build")
    assert resp.status_code == 400
    assert "还没有任何读数" in resp.get_json()["error"]

    bad = client.post("/api/months/2026-13/summary/build")
    assert bad.status_code == 400


def test_ready_overview_does_not_scan_hourly_detail(app, client, monkeypatch):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert client.post("/api/months/2026-11/summary/build").status_code == 200

    import app.summaries as summaries

    real_load = summaries.load_month_rows
    calls = {"n": 0}

    def spy_load(conn, month):
        calls["n"] += 1
        return real_load(conn, month)

    monkeypatch.setattr(summaries, "load_month_rows", spy_load)

    with app.app_context():
        conn = get_db()
        traced: list[str] = []
        conn.set_trace_callback(lambda sql: traced.append(sql))
        months = month_overview(conn)

    assert months[0]["reading_count"] == 5016
    assert calls["n"] == 0  # no hourly grouping scan for the ready month
    detail_scans = [
        sql for sql in traced
        if "FROM readings" in sql.upper() and "HOUR_START, WH" in sql.upper()
    ]
    assert detail_scans == []  # the 'SELECT meter_id, hour_start, wh ...' query never ran


# ---------------------------------------------------------------------------
# Supplement / correction interleaving with build
# ---------------------------------------------------------------------------

def test_first_fast_query_counts_supplement_already_effective_before_build(client):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert upload(client, SUPPLEMENT).status_code == 200  # M007's missing day

    build = client.post("/api/months/2026-11/summary/build")
    assert build.status_code == 200, build.data
    s = build.get_json()["summary"]
    assert s["reading_count"] == 5040
    assert s["complete_meter_count"] == 7
    assert s["missing_meter_count"] == 0
    assert s["missing_meters"] == []

    months = api_months(client)
    assert months[0]["reading_count"] == 5040
    assert months[0]["complete_meter_count"] == 7
    assert months[0]["missing_meter_count"] == 0


def test_build_and_supplement_interleaving_is_always_consistent(app, client, monkeypatch):
    """A build holding IMMEDIATE overlaps a supplement import.

    The gated aggregation keeps the build inside its consolidation
    transaction while the import thread attempts to commit.  Whichever lock
    ordering occurs, the final ready summary must contain all 5040 rows and
    all 7 complete meters -- and the import's own summary refresh is atomic
    with its readings.
    """
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200

    import app.summaries as summaries

    real_aggregate = summaries.aggregate_month
    gate_entered = threading.Event()
    release_gate = threading.Event()
    gated = {"used": False}

    def gated_aggregate(conn, month):
        # Gate only the first aggregation (the build's); later calls (the
        # import's in-transaction refresh) run normally.
        if not gated["used"]:
            gated["used"] = True
            gate_entered.set()
            assert release_gate.wait(timeout=15)
        return real_aggregate(conn, month)

    monkeypatch.setattr(summaries, "aggregate_month", gated_aggregate)

    build_result: dict = {}
    import_result: dict = {}

    def do_build():
        build_result["resp"] = client.post("/api/months/2026-11/summary/build")

    def do_import():
        import_result["resp"] = upload(client, SUPPLEMENT)

    t_build = threading.Thread(target=do_build, name="build")
    t_import = threading.Thread(target=do_import, name="import-supplement")
    t_build.start()
    assert gate_entered.wait(timeout=10), "build never entered aggregation"

    t_import.start()
    time.sleep(0.3)  # let the import reach the writer-lock wait
    release_gate.set()

    t_build.join(timeout=30)
    t_import.join(timeout=30)
    assert not t_build.is_alive() and not t_import.is_alive()

    assert build_result["resp"].status_code == 200, build_result["resp"].data
    assert import_result["resp"].status_code == 200, import_result["resp"].data
    stats = import_result["resp"].get_json()["stats"]
    assert stats["inserted"] == 24 and stats["updated"] == 0

    # The first overview query after the switch sees the fully supplemented
    # month from the persisted fast summary.
    months = api_months(client)
    assert months[0]["reading_count"] == 5040
    assert months[0]["meter_count"] == 7
    assert months[0]["complete_meter_count"] == 7
    assert months[0]["missing_meter_count"] == 0

    row = summary_row(app)
    assert row["status"] == "ready"
    assert row["reading_count"] == 5040
    assert row["complete_meter_count"] == 7
    assert row["missing_meter_count"] == 0
    assert json.loads(row["missing_meters_json"]) == []

    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == 5040


def test_correction_and_supplement_after_build_refresh_summary_in_batch(client, app):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert client.post("/api/months/2026-11/summary/build").status_code == 200

    assert upload(client, CORRECTION).status_code == 200
    row = summary_row(app)
    assert row["reading_count"] == 5016  # corrections are upserts, counts stable

    assert upload(client, SUPPLEMENT).status_code == 200
    row = summary_row(app)
    assert row["reading_count"] == 5040
    assert row["complete_meter_count"] == 7
    assert row["missing_meter_count"] == 0

    months = api_months(client)
    assert months[0]["reading_count"] == 5040
    assert months[0]["complete_meter_count"] == 7


# ---------------------------------------------------------------------------
# Failure / retry / atomicity
# ---------------------------------------------------------------------------

def test_failed_build_falls_back_to_detail_and_retry_succeeds(client, app, monkeypatch):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200

    import app.summaries as summaries

    # Fail only the FIRST aggregation (the build itself); the detail fallback
    # and the retry must still be able to aggregate from the readings.
    real_aggregate = summaries.aggregate_month
    calls = {"n": 0}

    def flaky_aggregate(conn, month):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated consolidation disk failure")
        return real_aggregate(conn, month)

    monkeypatch.setattr(summaries, "aggregate_month", flaky_aggregate)
    resp = client.post("/api/months/2026-11/summary/build")
    assert resp.status_code == 500
    assert "simulated consolidation disk failure" in resp.get_json()["error"]

    row = summary_row(app)
    assert row["status"] == "failed"
    assert row["build_attempts"] == 1
    assert "simulated consolidation" in row["error"]

    # Detail numbers still served with the original contract.
    months = api_months(client)
    assert months[0]["reading_count"] == 5016
    assert months[0]["complete_meter_count"] == 6
    assert months[0]["missing_meter_count"] == 1

    # HTML path reports failure and the home page offers retry.
    home_fail = client.get("/").get_data(as_text=True)
    assert "构建失败" in home_fail and "重试建汇总" in home_fail

    retry = client.post("/api/months/2026-11/summary/build")
    assert retry.status_code == 200, retry.data
    row = summary_row(app)
    assert row["status"] == "ready"
    assert row["build_attempts"] == 2
    assert row["error"] is None
    assert api_months(client)[0]["complete_meter_count"] == 6

    home_ok = client.get("/").get_data(as_text=True)
    assert "快读已建" in home_ok


def test_rejected_batch_does_not_change_ready_summary(client, app):
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert client.post("/api/months/2026-11/summary/build").status_code == 200
    before = dict(summary_row(app))

    invalid = SAMPLES / "invalid_example.csv"
    assert upload(client, invalid, month="2026-11").status_code == 400

    after = summary_row(app)
    assert after["reading_count"] == before["reading_count"] == 5016
    assert after["complete_meter_count"] == before["complete_meter_count"]
    assert after["updated_at"] == before["updated_at"]
    with app.app_context():
        conn = get_db()
        assert conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"] == 5016


def test_summary_write_failure_rolls_back_readings_too(app, tmp_path, monkeypatch):
    """If refreshing the summary inside commit_batch raises, the whole batch
    (readings upserts + audit row + summary) rolls back."""
    db_path = tmp_path / "rollback.db"
    application = create_app(
        {"TESTING": True, "DB_PATH": str(db_path), "SECRET_KEY": "t"}
    )
    client = application.test_client()
    assert upload(client, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert client.post("/api/months/2026-11/summary/build").status_code == 200

    with application.app_context():
        conn = get_db()
        before_readings = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        before_summary = conn.execute(
            "SELECT reading_count, updated_at FROM month_summaries WHERE month='2026-11'"
        ).fetchone()
        assert before_readings == 5016

        batch = parse_csv(
            (
                "表号,时间,电量(Wh)\n"
                "MNEW,2026-11-01 00:00:00,111\n"
                "MNEW,2026-11-01 01:00:00,222\n"
            ).encode("utf-8"),
            "new.csv",
            selected_month="2026-11",
        )
        assert batch.ok

        import app.importing as importing

        def boom_refresh(conn_, month, now_text):
            raise RuntimeError("summary write failed mid-batch")

        monkeypatch.setattr(importing, "refresh_ready_summary", boom_refresh)
        with pytest.raises(RuntimeError, match="summary write failed"):
            commit_batch(conn, batch, "2026-12-04 12:00:00")

        after_readings = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        after_summary = conn.execute(
            "SELECT reading_count, updated_at FROM month_summaries WHERE month='2026-11'"
        ).fetchone()
        assert after_readings == before_readings == 5016
        assert after_summary["reading_count"] == before_summary["reading_count"]
        assert after_summary["updated_at"] == before_summary["updated_at"]
        # The failed success batch must not have left an audit row either.
        assert conn.execute(
            "SELECT COUNT(*) c FROM import_batches WHERE filename='new.csv' AND status='success'"
        ).fetchone()["c"] == 0


# ---------------------------------------------------------------------------
# Restart persistence
# ---------------------------------------------------------------------------

def test_summary_survives_restart_and_stays_fast(tmp_path, monkeypatch):
    db_path = tmp_path / "restart.db"
    app1 = create_app({"TESTING": True, "DB_PATH": str(db_path), "SECRET_KEY": "t"})
    c1 = app1.test_client()
    assert upload(c1, MAIN_SAMPLE, month="2026-11").status_code == 200
    assert upload(c1, SUPPLEMENT).status_code == 200
    assert c1.post("/api/months/2026-11/summary/build").status_code == 200

    # Simulate process restart: brand-new app / connections against the same
    # SQLite file and the same Compose volume path.
    app2 = create_app({"TESTING": True, "DB_PATH": str(db_path), "SECRET_KEY": "t"})
    c2 = app2.test_client()
    resp = c2.get("/api/months")
    assert resp.status_code == 200
    m = resp.get_json()["months"][0]
    assert set(m.keys()) == ORIGINAL_MONTH_FIELDS
    assert m["reading_count"] == 5040
    assert m["complete_meter_count"] == 7
    assert m["missing_meter_count"] == 0

    import app.summaries as summaries

    real_load = summaries.load_month_rows
    calls = {"n": 0}

    def spy_load(conn, month):
        calls["n"] += 1
        return real_load(conn, month)

    monkeypatch.setattr(summaries, "load_month_rows", spy_load)
    with app2.app_context():
        conn = get_db()
        months = month_overview(conn)
    assert months[0]["reading_count"] == 5040
    assert calls["n"] == 0  # restarted process still reads only the summary
