"""Regression tests for queries that execute without error but produce no
result set (e.g. a comment-only statement). DuckDB's con.execute() returns
None for these, and the old code accessed rel.description on that None before
the query_error/blocked ternary ever ran — crashing with AttributeError instead
of classifying it as a query_error. See run_query.NoResultProduced.

Run:  ./.venv/bin/python test_no_result_produced.py
"""
import os
import sys

import duckdb

import run_query as engine

results = []


def check(name, cond):
    results.append(bool(cond))
    print(f"  [{'ok ' if cond else 'BAD'}] {name}")


COMMENT_ONLY_SQL = "-- just a comment"

CORRECT_BASIC = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id"
)


# =========================================================================
# run_candidate_query: comment-only SQL raises NoResultProduced, not
# AttributeError (the crash the None-guard fixes).
# =========================================================================
print("run_candidate_query — no-result-producing SQL:")

con = engine.load_dataset()
raised_correctly = False
try:
    engine.run_candidate_query(con, COMMENT_ONLY_SQL)
except engine.NoResultProduced:
    raised_correctly = True
except AttributeError:
    raised_correctly = False
check("comment-only SQL raises NoResultProduced (not AttributeError)", raised_correctly)


# =========================================================================
# app.py / API: comment-only SQL is classified as query_error, not a 500.
# =========================================================================
print("\nAPI classification (via TestClient):")

import app  # noqa: E402  (import after env setup would be pointless here)
from fastapi.testclient import TestClient  # noqa: E402

os.environ["PULSEPOINT_API_KEY"] = "test-secret-123"
client = TestClient(app.app)
HEADERS = {"X-API-Key": "test-secret-123"}

# --- intermediate_sql set to comment-only SQL ---
r = client.post(
    "/grade",
    json={"milestone": "basic", "sql": CORRECT_BASIC, "intermediate_sql": COMMENT_ONLY_SQL},
    headers=HEADERS,
)
check("intermediate comment-only SQL -> HTTP 200 (no 500)", r.status_code == 200)
body = r.json()
inter = body.get("intermediate_diagnostic") or {}
check("intermediate comment-only SQL -> status query_error", inter.get("status") == "query_error")
check("intermediate comment-only SQL -> real message present", bool(inter.get("error")))

# --- main sql field is comment-only SQL, via /grade ---
r = client.post(
    "/grade",
    json={"milestone": "basic", "sql": COMMENT_ONLY_SQL},
    headers=HEADERS,
)
check("main sql comment-only -> HTTP 200 (no 500)", r.status_code == 200)
body = r.json()
check("main sql comment-only -> overall query_error", body.get("overall") == "query_error")
check("main sql comment-only -> real message present", bool(body.get("error")))

# --- main sql field is comment-only SQL, via /run ---
r = client.post("/run", json={"sql": COMMENT_ONLY_SQL}, headers=HEADERS)
check("/run comment-only -> HTTP 200 (no 500)", r.status_code == 200)
body = r.json()
check("/run comment-only -> status query_error", body.get("status") == "query_error")
check("/run comment-only -> real message present", bool(body.get("error")))


# =========================================================================
# Regression: a normal valid SELECT is unaffected by the None-guard.
# =========================================================================
print("\nRegression — normal SELECT unaffected:")

con2 = engine.load_dataset()
ok = False
try:
    cols, rows = engine.run_candidate_query(con2, CORRECT_BASIC)
    ok = len(rows) > 0 and "user_id" in cols
except Exception:
    ok = False
check("valid SELECT still returns real rows via run_candidate_query", ok)

r = client.post("/grade", json={"milestone": "basic", "sql": CORRECT_BASIC}, headers=HEADERS)
check("valid SELECT via /grade -> overall pass", r.json().get("overall") == "pass")

r = client.post("/run", json={"sql": CORRECT_BASIC}, headers=HEADERS)
run_body = r.json()
check("valid SELECT via /run -> status ok with rows",
      run_body.get("status") == "ok" and len(run_body.get("rows") or []) > 0)

del os.environ["PULSEPOINT_API_KEY"]


print("\n" + ("ALL PASSED" if all(results) else "FAILURES PRESENT"))
sys.exit(0 if all(results) else 1)
