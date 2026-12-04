#!/usr/bin/env python3
"""Manual verification harness for the monthly summary fast path.

Runs the requested scenario end-to-end against a throwaway SQLite database
using the real Flask app + service layer (no mocks except a one-shot build
failure injection and a gated consolidation window):

  1. original /api/months field contract and detail numbers
  2. explicit build from already-imported readings (no CSV re-upload)
  3. first fast query counts a supplement effective before the switch
  4. INTERLEAVED build-vs-supplement (threads + gated consolidation lock)
  5. failed build keeps detail numbers; retry succeeds
  6. ready summary refreshes in the same transaction; an injected summary
     write failure rolls readings + summary + audit back together
  7. "restart" (new app against the same DB file/volume) keeps the fast
     summary and issues no hourly-detail SELECT for the ready month
  8. scale timing on a synthetic large month (detail scan vs summary read)

Usage:
    PYTHONPATH=.pydeps python3 scripts/verify_summary.py
Exit code 0 = every check passed.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import create_app  # noqa: E402
from app.db import get_db  # noqa: E402
from app.importing import commit_batch, parse_csv  # noqa: E402
import app.summaries as summaries  # noqa: E402

SAMPLES = ROOT / "samples"
MAIN = SAMPLES / "sample_readings_2026-11.csv"
SUPP = SAMPLES / "supplement_2026-11.csv"
CORR = SAMPLES / "correction_2026-11.csv"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        raise SystemExit(f"CHECK FAILED: {name} {detail}")


def post_file(client, path: Path, url: str = "/api/import", month: str | None = None):
    data = {"month": month} if month else {}
    with path.open("rb") as fh:
        data["file"] = (fh, path.name)
        return client.post(url, data=data, content_type="multipart/form-data")


def months_json(client):
    r = client.get("/api/months")
    assert r.status_code == 200, r.data
    return r.get_json()["months"]


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="summary-verify-"))
    db_path = work / "verify-energy.db"
    print(f"workdir/db: {work}  {db_path}")
    app = create_app({"TESTING": True, "DB_PATH": str(db_path), "SECRET_KEY": "verify"})
    client = app.test_client()

    # ---- 1. import main sample; detail overview with original contract ----
    r = post_file(client, MAIN, month="2026-11")
    check("import main sample 5016 rows", r.status_code == 200, str(r.status_code))
    months = months_json(client)
    fields = set(months[0].keys())
    expected_fields = {
        "month", "meter_count", "reading_count", "expected_hours",
        "complete_meter_count", "missing_meter_count", "last_update",
    }
    check("/api/months keeps the original 7 fields", fields == expected_fields, str(sorted(fields)))
    m = months[0]
    check(
        "detail overview: 7 meters / 5016 rows / 6 complete / 1 missing",
        (m["meter_count"], m["reading_count"], m["complete_meter_count"], m["missing_meter_count"])
        == (7, 5016, 6, 1),
        str(m),
    )
    home = client.get("/").get_data(as_text=True)
    check(
        "home names the unread meter (M007 missing 24h) and offers build",
        "M007" in home and "缺 24h" in home and "⚡ 建月汇总" in home,
    )

    # ---- 2. build summary explicitly from existing readings --------------
    t0 = time.perf_counter()
    r = client.post("/api/months/2026-11/summary/build")
    build_ms = (time.perf_counter() - t0) * 1000
    check("build summary API 200", r.status_code == 200, f"{build_ms:.1f} ms")
    s = r.get_json()["summary"]
    check(
        "built stats equal detail stats",
        (s["reading_count"], s["complete_meter_count"], s["missing_meter_count"]) == (5016, 6, 1),
        f"attempts={s['build_attempts']} built_at={s['built_at']}",
    )
    months_fast = months_json(client)
    check("first /api/months after switch uses summary with same values",
          months_fast[0]["reading_count"] == 5016 and months_fast[0]["complete_meter_count"] == 6)
    home2 = client.get("/").get_data(as_text=True)
    check("home shows fast badge + rebuild", "快读已建" in home2 and "↻ 重建" in home2)

    # ---- 3. supplement already effective before a (re)build --------------
    r = post_file(client, SUPP)
    check("supplement import 200 (24 inserted)",
          r.status_code == 200 and r.get_json()["stats"]["inserted"] == 24,
          str(r.get_json().get("stats")))
    # The ready summary must have been refreshed inside the import transaction.
    months_after_supp = months_json(client)
    check(
        "ready summary refreshed atomically by supplement batch (5040/7/0)",
        (months_after_supp[0]["reading_count"], months_after_supp[0]["complete_meter_count"],
         months_after_supp[0]["missing_meter_count"]) == (5040, 7, 0),
        str(months_after_supp[0]),
    )
    # Rebuild once more; the FIRST fast query after this rebuild must count
    # everything already committed during consolidation.
    r = client.post("/api/months/2026-11/summary/build")
    check("rebuild after supplement 200", r.status_code == 200)
    first_fast = months_json(client)[0]
    check(
        "first fast query after switch counts the effective supplement",
        (first_fast["reading_count"], first_fast["complete_meter_count"]) == (5040, 7),
    )

    # ---- 4. INTERLEAVED build vs a fresh supplement/correction ----------
    # Use a NEW month pair? Reuse 2026-11 but add a brand-new meter via a
    # small generated batch while a gated rebuild is consolidating.
    gate_entered = threading.Event()
    release = threading.Event()
    real_agg = summaries.aggregate_month
    state = {"gated": False}

    def gated_agg(conn, month):
        if not state["gated"]:
            state["gated"] = True
            gate_entered.set()
            release.wait(15)
        return real_agg(conn, month)

    summaries.aggregate_month = gated_agg  # type: ignore[assignment]
    build_resp: dict = {}
    imp_resp: dict = {}

    def build_thread():
        build_resp["r"] = client.post("/api/months/2026-11/summary/build")

    def import_thread():
        # A correction batch (3 upserts) + one new meter hour? Keep to the
        # shipped correction file (3 updates) to exercise interleaving with
        # a real second writer.
        imp_resp["r"] = post_file(client, CORR)

    tb = threading.Thread(target=build_thread, name="build")
    ti = threading.Thread(target=import_thread, name="import-corr")
    tb.start()
    check("gated build entered consolidation", gate_entered.wait(10))
    ti.start()
    time.sleep(0.3)
    release.set()
    tb.join(30)
    ti.join(30)
    summaries.aggregate_month = real_agg  # restore
    check("interleaved build finished 200", build_resp.get("r") is not None
          and build_resp["r"].status_code == 200, str(build_resp.get("r")))
    check("interleaved correction import finished 200", imp_resp.get("r") is not None
          and imp_resp["r"].status_code == 200, str(imp_resp.get("r")))
    final = months_json(client)[0]
    check(
        "after interleaving overview is one consistent committed state (5040 rows)",
        final["reading_count"] == 5040 and final["complete_meter_count"] == 7,
        str(final),
    )
    with app.app_context():
        conn = get_db()
        wh = conn.execute(
            "SELECT wh FROM readings WHERE meter_id='M001' AND hour_start='2026-11-03 09:00:00'"
        ).fetchone()["wh"]
        srow = conn.execute(
            "SELECT status, reading_count, complete_meter_count FROM month_summaries WHERE month='2026-11'"
        ).fetchone()
    check("correction value effective (M001 09:00 = 1500)", wh == 1500, f"wh={wh}")
    check("summary row consistent after interleaving",
          tuple(srow) == ("ready", 5040, 7), str(tuple(srow)))

    # ---- 5. failed build -> detail still served -> retry ----------------
    # Fresh month 2026-12 with a couple of rows so the failure is a build
    # error, not an empty-month rejection.
    dec_csv = work / "dec.csv"
    dec_csv.write_text(
        "表号,时间,电量(Wh)\n"
        "MDEC,2026-12-01 00:00:00,100\n"
        "MDEC,2026-12-01 01:00:00,200\n",
        encoding="utf-8",
    )
    check("seed 2026-12", post_file(client, dec_csv, month="2026-12").status_code == 200)
    calls = {"n": 0}

    def flaky(conn, month):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected consolidation failure")
        return real_agg(conn, month)

    summaries.aggregate_month = flaky  # type: ignore[assignment]
    r = client.post("/api/months/2026-12/summary/build")
    check("failed build returns 500", r.status_code == 500)
    dec_months = [m for m in months_json(client) if m["month"] == "2026-12"]
    check("failed month still served from detail (1 meter / 2 rows)",
          dec_months and dec_months[0]["reading_count"] == 2 and dec_months[0]["meter_count"] == 1)
    home_fail = client.get("/").get_data(as_text=True)
    check("home shows failed state + retry button for 2026-12",
          "构建失败" in home_fail and "重试建汇总" in home_fail)
    summaries.aggregate_month = real_agg
    r = client.post("/api/months/2026-12/summary/build")
    check("retry build succeeds", r.status_code == 200, str(r.data[:200]))
    dec_fast = [m for m in months_json(client) if m["month"] == "2026-12"][0]
    check("retried month now fast with same numbers", dec_fast["reading_count"] == 2)

    # ---- 6. atomic rollback when summary refresh raises ------------------
    with app.app_context():
        conn = get_db()
        before_n = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
        before_sum = conn.execute(
            "SELECT reading_count, updated_at FROM month_summaries WHERE month='2026-12'"
        ).fetchone()
        batch = parse_csv(
            ("表号,时间,电量(Wh)\n"
             "MDEC,2026-12-01 02:00:00,300\n").encode(),
            "dec-next.csv", selected_month="2026-12",
        )
        import app.importing as importing

        def boom_refresh(conn_, month, now_text):
            raise RuntimeError("injected summary write failure")

        original_refresh = importing.refresh_ready_summary
        importing.refresh_ready_summary = boom_refresh  # type: ignore[assignment]
        try:
            try:
                commit_batch(conn, batch, "2026-12-04 12:00:00")
                rolled = False
            except RuntimeError as exc:
                rolled = "summary write failure" in str(exc)
            check("batch aborts when summary refresh fails", rolled)
            after_n = conn.execute("SELECT COUNT(*) c FROM readings").fetchone()["c"]
            after_sum = conn.execute(
                "SELECT reading_count, updated_at FROM month_summaries WHERE month='2026-12'"
            ).fetchone()
            check("readings rolled back together with summary",
                  after_n == before_n and tuple(after_sum) == tuple(before_sum),
                  f"readings {before_n}->{after_n}, summary {tuple(before_sum)}->{tuple(after_sum)}")
            check("no success audit row for rolled-back batch",
                  conn.execute("SELECT COUNT(*) c FROM import_batches WHERE filename='dec-next.csv' AND status='success'").fetchone()["c"] == 0)
        finally:
            importing.refresh_ready_summary = original_refresh  # type: ignore[assignment]

    # Rejected CSV path must never touch the summary either.
    r = post_file(client, SAMPLES / "invalid_example.csv", month="2026-11")
    check("invalid batch rejected 400", r.status_code == 400)
    with app.app_context():
        conn = get_db()
        nov_readings = conn.execute(
            "SELECT COUNT(*) c FROM readings WHERE month='2026-11'"
        ).fetchone()["c"]
        srow = conn.execute(
            "SELECT reading_count FROM month_summaries WHERE month='2026-11'"
        ).fetchone()
    check("rejected batch leaves 2026-11 readings (5040) and summary (5040) untouched",
          nov_readings == 5040 and srow["reading_count"] == 5040,
          f"nov_readings={nov_readings} summary={srow['reading_count']}")

    # ---- 7. restart persistence + no hourly scan -------------------------
    app2 = create_app({"TESTING": True, "DB_PATH": str(db_path), "SECRET_KEY": "verify2"})
    c2 = app2.test_client()
    r = c2.get("/api/months")
    restart_months = r.get_json()["months"]
    nov = next(m for m in restart_months if m["month"] == "2026-11")
    dec = next(m for m in restart_months if m["month"] == "2026-12")
    check("after restart /api/months still serves persisted summaries",
          nov["reading_count"] == 5040 and nov["complete_meter_count"] == 7
          and dec["reading_count"] == 2,
          f"nov={nov['reading_count']}/{nov['complete_meter_count']} dec={dec['reading_count']}")

    real_load = summaries.load_month_rows
    load_calls = {"n": 0}

    def spy_load(conn_, month):
        load_calls["n"] += 1
        return real_load(conn_, month)

    summaries.load_month_rows = spy_load  # type: ignore[assignment]
    try:
        with app2.app_context():
            conn = get_db()
            traced: list[str] = []
            conn.set_trace_callback(lambda sql: traced.append(sql))
            from app.summaries import month_overview

            month_overview(conn)
        check("restarted fast overview never loads hourly detail rows", load_calls["n"] == 0,
              f"load_month_rows calls={load_calls['n']}")
        detail_queries = [q for q in traced if "hour_start, wh" in q.lower()]
        check("no 'SELECT meter_id, hour_start, wh' detail SQL issued", not detail_queries)
    finally:
        summaries.load_month_rows = real_load  # type: ignore[assignment]

    # ---- 8. scale timing: synthetic 120 meters x 720h = 86,400 rows -----
    big = work / "big.csv"
    with big.open("w", encoding="utf-8") as fh:
        fh.write("表号,时间,电量(Wh)\n")
        # 2026-11 has 720 hours; write compactly via deterministic values.
        from datetime import datetime, timedelta

        start = datetime(2026, 11, 1)
        keys = [(start + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S") for h in range(720)]
        for mi in range(120):
            mid = f"B{mi:03d}"
            for h, key in enumerate(keys):
                fh.write(f"{mid},{key},{(mi * 7 + h * 13) % 5000 + 100}\n")
    app3 = create_app({"TESTING": True, "DB_PATH": str(work / "big.db"), "SECRET_KEY": "v"})
    c3 = app3.test_client()
    r = post_file(c3, big, url="/api/import", month="2026-11")
    check("synthetic 86,400-row month imported", r.status_code == 200,
          str(r.get_json().get("stats", {}).get("inserted")))
    # Detail path timing (drop any summary by using a fresh overview before build).
    with app3.app_context():
        conn = get_db()
        t0 = time.perf_counter()
        from app.pricing import month_overview as detail_overview

        detail_overview(conn)
        detail_ms = (time.perf_counter() - t0) * 1000
    r = c3.post("/api/months/2026-11/summary/build")
    check("big month summary built", r.status_code == 200 and r.get_json()["summary"]["reading_count"] == 86400)
    with app3.app_context():
        conn = get_db()
        t0 = time.perf_counter()
        from app.summaries import month_overview as fast_overview

        fast_overview(conn)
        fast_ms = (time.perf_counter() - t0) * 1000
    print(f"  [INFO] 86,400-row month overview: detail-scan {detail_ms:.1f} ms vs summary {fast_ms:.2f} ms "
          f"(speedup x{detail_ms / max(fast_ms, 1e-6):.0f})")
    check("fast overview is materially quicker at scale", fast_ms < detail_ms)

    shutil.rmtree(work, ignore_errors=True)
    print("\n==================================================")
    print(f"VERIFY SUMMARY: ALL {len(CHECKS)} CHECKS PASSED")
    print("==================================================")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"VERIFY SUMMARY: HARNESS ERROR {type(exc).__name__}: {exc}")
        raise
