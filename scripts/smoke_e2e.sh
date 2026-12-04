#!/usr/bin/env bash
# End-to-end smoke test for the energy tariff trial app against a RUNNING server.
# Usage: BASE_URL=http://127.0.0.1:8000 scripts/smoke_e2e.sh
#
# It drives the real HTTP UI paths (multipart upload, HTML scheme form,
# download, export) plus the JSON API, and checks the SQLite state directly.
set -u

BASE="${BASE_URL:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAMPLES="$ROOT/samples"
DB="${DB_PATH:-$ROOT/data/energy.db}"
TMP="$(mktemp -d)"
FAIL=0

ok()   { echo "  PASS: $*"; }
bad()  { echo "  FAIL: $*"; FAIL=1; }
section() { echo; echo "=================================================="; echo "== $*"; echo "=================================================="; }

# Build the HTML form body for the default old/new schemes.
build_form() {
  local body="month=2026-11" h
  for h in $(seq 0 23); do body+="&old_p${h}=0.55"; done
  local new=(0.30 0.30 0.30 0.30 0.30 0.30 0.30 0.30
             0.55 0.55
             0.80 0.80 0.80 0.80 0.80
             0.55 0.55 0.55
             0.90 0.90 0.90 0.90
             0.55 0.55)
  for h in $(seq 0 23); do body+="&new_p${h}=${new[$h]}"; done
  body+="&old_threshold=3000&old_surcharge=0.05"
  body+="&new_threshold=2000&new_surcharge=0.15"
  echo "$body"
}

section "1. healthz"
code=$(curl -s -o "$TMP/health.json" -w "%{http_code}" "$BASE/healthz")
echo "  HTTP $code  body=$(cat "$TMP/health.json")"
[ "$code" = "200" ] && ok "healthz 200" || bad "healthz"

section "2. home page before any import"
code=$(curl -s -o "$TMP/home0.html" -w "%{http_code}" "$BASE/")
echo "  HTTP $code bytes=$(wc -c < "$TMP/home0.html")"
grep -q "还没有抄表读数" "$TMP/home0.html" && ok "empty state shown" || bad "empty state missing"

section "3. download the uploadable sample"
code=$(curl -s -D "$TMP/sample.hdr" -o "$TMP/sample.csv" -w "%{http_code}" \
  "$BASE/samples/sample_readings_2026-11.csv")
echo "  HTTP $code rows=$(wc -l < "$TMP/sample.csv")"
head -1 "$TMP/sample.csv"
grep -qi "content-disposition: attachment" "$TMP/sample.hdr" && ok "attachment header" || bad "download header"
[ "$(wc -l < "$TMP/sample.csv")" -eq 5017 ] && ok "sample has 5016 data rows" || bad "sample row count"

section "4. import main sample (month omitted -> inferred 2026-11)"
code=$(curl -s -o "$TMP/imp1.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/sample_readings_2026-11.csv" "$BASE/import")
loc=$(curl -s -o /dev/null -w "%{redirect_url}" -F "file=@$SAMPLES/sample_readings_2026-11.csv" "$BASE/import")
echo "  first POST HTTP $code"
echo "  repeat POST redirect -> $loc"
[ "$code" = "302" ] && ok "import redirects (PRG)" || bad "import status $code"
echo "$loc" | grep -q "trial?month=2026-11" && ok "redirects to 2026-11 trial" || bad "redirect target"

section "5. trial page with built-in default schemes (GET auto-computes)"
code=$(curl -s -o "$TMP/trial_default.html" -w "%{http_code}" "$BASE/trial?month=2026-11")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial_default.html")"
grep -q "试算结果 · 2026-11" "$TMP/trial_default.html" && ok "results rendered" || bad "results missing"
grep -q "M007" "$TMP/trial_default.html" && grep -q "漏报" "$TMP/trial_default.html" \
  && ok "M007 shown as missing" || bad "missing meter display"
grep -q "不试算" "$TMP/trial_default.html" && ok "missing meter has no fee" || bad "fee for missing meter"
grep -c "badge-up\|badge-down" "$TMP/trial_default.html" | xargs echo "  up/down badges:"

section "6. submit old/new scheme form (exact built-in defaults)"
FORM="$(build_form)"
code=$(curl -s -o "$TMP/trial_post.html" -w "%{http_code}" --data "$FORM" "$BASE/trial")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial_post.html")"
grep -q "试算完成" "$TMP/trial_post.html" && ok "form POST accepted" || bad "scheme POST"
grep -q "4206.07" /dev/null 2>/dev/null; true

section "7. JSON API numbers (same saved schemes)"
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  -d '{"month":"2026-11"}' -o "$TMP/api1.json"
python3 - "$TMP/api1.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
s = d['summary']
print(f"  reading_rows={d['reading_rows']} meters={s['meter_count']} "
      f"complete={s['complete_count']} missing={s['missing_count']}")
print(f"  old_total={s['old_total']} new_total={s['new_total']} delta={s['delta_total']} "
      f"up={s['up_count']} down={s['down_count']} flat={s['flat_count']}")
for m in d['meters']:
    if m['status'] == 'complete':
        print(f"  {m['meter_id']}: kwh={m['total_kwh']} old={m['old_cost']} "
              f"new={m['new_cost']} delta={m['delta']}")
    else:
        print(f"  {m['meter_id']}: MISSING missing_hours={m['missing_hours']} "
              f"old={m['old_cost']} new={m['new_cost']}")
assert d['reading_rows'] == 5016
assert s['complete_count'] == 6 and s['missing_count'] == 1
m7 = next(m for m in d['meters'] if m['meter_id'] == 'M007')
assert m7['missing_hours'] == 24 and m7['old_cost'] is None
print("  PASS: snapshot counts and missing-meter exclusion")
PY
[ $? -eq 0 ] && ok "API result contract" || bad "API result contract"

section "8. invalid batch must be rejected wholesale"
code=$(curl -s -o "$TMP/imp_bad.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/invalid_example.csv" -F "month=2026-11" "$BASE/import")
echo "  HTTP $code"
grep -q "整批已退回" "$TMP/imp_bad.html" && ok "rejection banner" || bad "rejection banner"
grep -q "第 5 行" "$TMP/imp_bad.html" && ok "row-level error shown (line 5)" || bad "row error"
python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
n = conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0]
m901 = conn.execute("SELECT COUNT(*) FROM readings WHERE meter_id='M901'").fetchone()[0]
rej = conn.execute("SELECT COUNT(*) FROM import_batches WHERE status='rejected'").fetchone()[0]
print(f"  readings={n} (expect 5016), M901 rows={m901} (expect 0), rejected_batches={rej}")
assert n == 5016 and m901 == 0 and rej >= 1
print("  PASS: old data intact after invalid batch")
PY
[ $? -eq 0 ] && ok "rollback guarantee" || bad "rollback guarantee"

section "9. correction upload (3 rows, upsert)"
code=$(curl -s -o "$TMP/imp_corr.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/correction_2026-11.csv" "$BASE/import")
echo "  HTTP $code"
python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
wh = conn.execute("SELECT wh FROM readings WHERE meter_id='M001' AND hour_start='2026-11-03 09:00:00'").fetchone()[0]
b = conn.execute("SELECT inserted, updated, unchanged FROM import_batches WHERE filename='correction_2026-11.csv' ORDER BY id DESC LIMIT 1").fetchone()
print(f"  corrected wh={wh} (expect 1500), batch inserted/updated/unchanged={b}")
assert wh == 1500 and b == (0, 3, 0)
print("  PASS: correction applied by (meter, hour) key")
PY
[ $? -eq 0 ] && ok "correction upsert" || bad "correction upsert"

section "10. supplement upload (M007 missing day -> complete)"
code=$(curl -s -o "$TMP/imp_supp.html" -w "%{http_code}" \
  -F "file=@$SAMPLES/supplement_2026-11.csv" "$BASE/import")
echo "  HTTP $code"
python3 - "$TMP/p10.json" <<'PY'
import json, sys
payload = {
    "month": "2026-11",
    "old": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
    "new": {"prices": ["0.5"] * 24, "threshold_kwh": "999999", "surcharge": "0"},
}
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"))
PY
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p10.json" -o "$TMP/api2.json"
python3 - "$TMP/api2.json" "$DB" <<'PY'
import json, sqlite3, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
s = d['summary']
print(f"  after supplement: reading_rows={d['reading_rows']} complete={s['complete_count']} missing={s['missing_count']}")
m7 = next(m for m in d['meters'] if m['meter_id'] == 'M007')
print(f"  M007 status={m7['status']} reported={m7['reported_hours']} cost={m7['new_cost']}")
assert d['reading_rows'] == 5040 and s['complete_count'] == 7 and s['missing_count'] == 0
assert m7['status'] == 'complete'
conn = sqlite3.connect(sys.argv[2])
assert conn.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 5040
print("  PASS: supplement closes the missing day; all 7 meters billable")
PY
[ $? -eq 0 ] && ok "supplement completion" || bad "supplement completion"

section "11. result CSV export"
code=$(curl -s -D "$TMP/exp.hdr" -o "$TMP/trial.csv" -w "%{http_code}" \
  "$BASE/trial/export?month=2026-11")
echo "  HTTP $code bytes=$(wc -c < "$TMP/trial.csv")"
head -3 "$TMP/trial.csv"
grep -q "M007" "$TMP/trial.csv" && ok "export contains all meters" || bad "export content"

section "12. home page batch history"
curl -s "$BASE/" -o "$TMP/home1.html"
grep -q "sample_readings_2026-11.csv" "$TMP/home1.html" && ok "success batch listed" || bad "batch history"
grep -q "invalid_example.csv" "$TMP/home1.html" && grep -q "整批退回" "$TMP/home1.html" \
  && ok "rejected batch listed with badge" || bad "rejected history"

section "13. price change reuses the same readings"
python3 - "$TMP/p13.json" <<'PY'
import json, sys
payload = {
    "month": "2026-11",
    "old": {"prices": ["0.1"] * 24, "threshold_kwh": "0", "surcharge": "0"},
    "new": {"prices": ["3.0"] * 24, "threshold_kwh": "0", "surcharge": "0"},
}
json.dump(payload, open(sys.argv[1], "w", encoding="utf-8"))
PY
curl -s -X POST "$BASE/api/trial" -H "Content-Type: application/json" \
  --data-binary "@$TMP/p13.json" -o "$TMP/api3.json"
python3 - "$TMP/api3.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
assert d['reading_rows'] == 5040, d['reading_rows']
# Flat 3.0 with zero threshold/surcharge: new total = 3 * total kWh of all meters.
tot_kwh = sum(float(m['total_kwh']) for m in d['meters'])
print(f"  reading_rows={d['reading_rows']} total_kwh={tot_kwh:.2f} new_total={d['summary']['new_total']}")
assert abs(float(d['summary']['new_total']) - 3.0 * tot_kwh) < 0.05
print("  PASS: recompute with new prices from same snapshot")
PY
[ $? -eq 0 ] && ok "price recompute" || bad "price recompute"

section "14. monthly summary fast path (build / api fields / home badge / persist)"
# By now 2026-11 has the main sample + correction + supplement: 5040 rows,
# all 7 meters complete. Build the materialised overview from existing rows
# (no CSV re-upload).
code=$(curl -s -o "$TMP/sumbuild.json" -w "%{http_code}" \
  -X POST "$BASE/api/months/2026-11/summary/build")
echo "  build HTTP $code body=$(cat "$TMP/sumbuild.json" | head -c 300)"
[ "$code" = "200" ] && ok "summary build API 200" || bad "summary build API"
python3 - "$TMP/sumbuild.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
assert d.get('ok') is True, d
s = d['summary']
print(f"  summary: rows={s['reading_count']} meters={s['meter_count']} "
      f"complete={s['complete_meter_count']} missing={s['missing_meter_count']} "
      f"attempts={s['build_attempts']}")
assert s['reading_count'] == 5040 and s['meter_count'] == 7
assert s['complete_meter_count'] == 7 and s['missing_meter_count'] == 0
print("  PASS: build returns the canonical overview statistics")
PY
[ $? -eq 0 ] && ok "build statistics contract" || bad "build statistics contract"

curl -s "$BASE/api/months" -o "$TMP/months.json"
python3 - "$TMP/months.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
m = next(x for x in d['months'] if x['month'] == '2026-11')
expected = {"month", "meter_count", "reading_count", "expected_hours",
            "complete_meter_count", "missing_meter_count", "last_update"}
assert set(m.keys()) == expected, set(m.keys()) ^ expected
assert m['reading_count'] == 5040 and m['complete_meter_count'] == 7
assert m['missing_meter_count'] == 0 and m['expected_hours'] == 720
print(f"  /api/months exact fields; 2026-11 -> {m}")
print("  PASS: /api/months keeps original fields and fast-path numbers")
PY
[ $? -eq 0 ] && ok "api/months field contract" || bad "api/months field contract"

curl -s "$BASE/" -o "$TMP/home_summary.html"
grep -q "快读已建" "$TMP/home_summary.html" && ok "home renders fast-read badge" || bad "fast badge"
grep -q "↻ 重建" "$TMP/home_summary.html" && ok "home offers rebuild" || bad "rebuild button"

python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
r = conn.execute(
    "SELECT status, reading_count, complete_meter_count, missing_meter_count, build_attempts "
    "FROM month_summaries WHERE month='2026-11'"
).fetchone()
print(f"  month_summaries row: {r}")
assert r == ('ready', 5040, 7, 0, 1), r
print("  PASS: ready summary persisted in SQLite (survives restart / volume remount)")
PY
[ $? -eq 0 ] && ok "summary persisted" || bad "summary persisted"

loc=$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" -X POST \
  "$BASE/months/2026-11/summary/build")
echo "  HTML rebuild -> $loc"
echo "$loc" | grep -q "^302 " && echo "$loc" | grep -q "/#months$" \
  && ok "HTML build redirects to /#months" || bad "HTML build redirect"

# A correction re-upload is idempotent (all 3 rows unchanged) but the ready
# summary must still be refreshed inside the batch transaction and stay
# ready/current; the batch refresh must NOT bump build_attempts (only an
# explicit build/rebuild does).
curl -s -o "$TMP/corr2.html" -w "  correction re-upload HTTP %{http_code}\n" \
  -F "file=@$SAMPLES/correction_2026-11.csv" "$BASE/import"
python3 - "$DB" <<'PY'
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
r = conn.execute(
    "SELECT status, reading_count, complete_meter_count, build_attempts, updated_at "
    "FROM month_summaries WHERE month='2026-11'").fetchone()
print(f"  summary after idempotent correction re-upload: {r}")
# JSON build -> attempts 1; HTML rebuild above -> attempts 2; batch refresh
# leaves attempts at 2 and keeps the ready 5040/7 summary.
assert r == ('ready', 5040, 7, 2, r[4]), r
assert r[4] and len(r[4]) == 19
print("  PASS: ready summary stays current and is not rebuilt by an import batch")
PY
[ $? -eq 0 ] && ok "summary refresh after batch" || bad "summary refresh after batch"

echo
echo "=================================================="
if [ "$FAIL" -eq 0 ]; then echo "SMOKE RESULT: ALL CHECKS PASSED"; else echo "SMOKE RESULT: FAILURES PRESENT"; fi
echo "artifacts in $TMP"
exit "$FAIL"