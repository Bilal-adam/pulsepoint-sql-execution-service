"""Security guardrail tests. Each test performs a real attack attempt through
the candidate-SQL path and confirms it is blocked.

Run:  ./.venv/bin/python test_security.py
"""
import sys

import duckdb

import run_query as engine

results = []


def check(name, cond):
    results.append(bool(cond))
    print(f"  [{'ok ' if cond else 'BAD'}] {name}")


# =========================================================================
# Guardrail 1: candidate SQL cannot read files from disk.
# =========================================================================
print("Guardrail 1 — file access disabled:")

con = engine.load_dataset()  # secure=True by default

# Attack: read the expected/ answer key directly.
blocked = False
try:
    engine.run_query(con, "SELECT * FROM read_csv('expected/final_report.csv', header=true)")
except duckdb.Error as e:
    blocked = "disabled by configuration" in str(e) or "Permission" in type(e).__name__
check("read_csv('expected/final_report.csv') is blocked", blocked)

# Attack: read an arbitrary absolute path.
blocked = False
try:
    engine.run_query(con, "SELECT * FROM read_csv('/etc/passwd')")
except duckdb.Error:
    blocked = True
check("read_csv('/etc/passwd') is blocked", blocked)

# Attack: glob the filesystem.
blocked = False
try:
    engine.run_query(con, "SELECT * FROM glob('expected/*')")
except duckdb.Error:
    blocked = True
check("glob('expected/*') is blocked", blocked)

# Sanity: a legitimate SELECT against the loaded table still works.
ok = False
try:
    cols, rows = engine.run_query(
        con, "SELECT user_id, count(*) AS n FROM vendor_table3_raw GROUP BY user_id ORDER BY user_id"
    )
    ok = len(rows) > 0 and "user_id" in cols
except duckdb.Error:
    ok = False
check("legitimate SELECT on vendor_table3_raw still works", ok)


# =========================================================================
# Guardrail 2: candidate query cannot run longer than the timeout.
# =========================================================================
import time

print("\nGuardrail 2 — execution timeout:")

# Attack: a pathological query that would run effectively forever
# (~10^16 row cross join). Must be cancelled at the timeout, not hang.
PATHOLOGICAL = "SELECT count(*) FROM range(100000000) a, range(100000000) b"

con_t = engine.load_dataset()
start = time.monotonic()
timed_out = False
try:
    engine.run_candidate_query(con_t, PATHOLOGICAL, timeout=1.0)
except engine.QueryTimeout:
    timed_out = True
elapsed = time.monotonic() - start
check("pathological query raises QueryTimeout", timed_out)
check(f"cancelled promptly (~1s, was {elapsed:.2f}s)", elapsed < 3.0)

# Sanity: a fast query returns normally, well under the timeout.
con_f = engine.load_dataset()
ok = False
try:
    cols, rows = engine.run_candidate_query(
        con_f, "SELECT count(*) AS n FROM vendor_table3_raw", timeout=5.0
    )
    ok = rows and rows[0][0] == 18
except Exception:
    ok = False
check("fast legitimate query completes normally", ok)


# =========================================================================
# Guardrail 3: candidate SQL is read-only (SELECT only; no DDL/DML).
# =========================================================================
print("\nGuardrail 3 — read-only (no DDL/DML):")

con_r = engine.load_dataset()

ATTACKS = {
    "CREATE": "CREATE TABLE evil(i INT)",
    "DROP": "DROP TABLE vendor_table3_raw",
    "INSERT": "INSERT INTO vendor_table3_raw VALUES (NULL,'x','y','z',NULL,NULL,NULL,FALSE)",
    "UPDATE": "UPDATE vendor_table3_raw SET user_id='x'",
    "DELETE": "DELETE FROM vendor_table3_raw",
    "ALTER": "ALTER TABLE vendor_table3_raw ADD COLUMN hacked INT",
    "COPY-out": "COPY (SELECT * FROM vendor_table3_raw) TO 'leak.csv'",
    "ATTACH": "ATTACH 'other.db' AS o",
    "SET": "SET enable_external_access=true",
}
for name, sql in ATTACKS.items():
    blocked = False
    try:
        engine.run_candidate_query(con_r, sql)
    except engine.DisallowedStatement:
        blocked = True
    check(f"{name} is blocked (DisallowedStatement)", blocked)

# Injection: a SELECT followed by a DROP must be rejected, not partially run.
blocked = False
try:
    engine.run_candidate_query(con_r, "SELECT 1; DROP TABLE vendor_table3_raw")
except engine.DisallowedStatement:
    blocked = True
check("multi-statement 'SELECT; DROP' is blocked", blocked)

# Sanity: a legitimate CTE-based SELECT (as the real problem requires) is allowed.
ok = False
try:
    cols, rows = engine.run_candidate_query(
        con_r,
        "WITH c AS (SELECT user_id, count(*) n FROM vendor_table3_raw GROUP BY user_id) "
        "SELECT * FROM c ORDER BY user_id",
    )
    ok = len(rows) > 0
except Exception:
    ok = False
check("legitimate WITH ... SELECT (CTE) is allowed", ok)

# Sanity: the table was never mutated by any of the blocked attempts.
n = engine.run_query(con_r, "SELECT count(*) FROM vendor_table3_raw")[1][0][0]
check("table intact after all attacks (18 rows)", n == 18)


# =========================================================================
# Guardrail classification: "blocked" (policy) vs "query_error" (SQL bug),
# as surfaced by the API endpoint.
# =========================================================================
print("\nClassification — blocked vs query_error (via app.grade):")

import app


def overall_for(sql, intermediate_sql=None, milestone="basic"):
    req = app.GradeRequest(milestone=milestone, sql=sql, intermediate_sql=intermediate_sql)
    return app.grade(req)

# Guardrail blocks -> "blocked"
check("file read -> blocked",
      overall_for("SELECT * FROM read_csv('expected/final_report.csv', header=true)")["overall"] == "blocked")
check("DDL (DROP) -> blocked",
      overall_for("DROP TABLE vendor_table3_raw")["overall"] == "blocked")

_saved = engine.DEFAULT_QUERY_TIMEOUT_S
engine.DEFAULT_QUERY_TIMEOUT_S = 0.5
try:
    to = overall_for("SELECT count(*) FROM range(100000000) a, range(100000000) b")["overall"]
finally:
    engine.DEFAULT_QUERY_TIMEOUT_S = _saved
check("timeout -> blocked", to == "blocked")

# Genuine SQL errors -> "query_error"
check("syntax error -> query_error",
      overall_for("SELExT 1")["overall"] == "query_error")
check("unknown table -> query_error",
      overall_for("SELECT * FROM does_not_exist")["overall"] == "query_error")

# Blocked intermediate is tagged but does not change a passing overall.
resp = overall_for(
    "SELECT user_id, count(DISTINCT day) AS num_days_active, min(day) AS first_seen_date, "
    "max(day) AS last_seen_date FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id",
    intermediate_sql="DROP TABLE vendor_table3_raw",
)
check("blocked intermediate -> overall pass_with_warning",
      resp["overall"] == "pass_with_warning")
check("blocked intermediate -> diagnostic status 'blocked'",
      (resp.get("intermediate_diagnostic") or {}).get("status") == "blocked")


# =========================================================================
# CLI exit codes: 0 pass, 1 fail, 2 query_error, 3 blocked.
# =========================================================================
import subprocess

print("\nCLI exit codes:")

CORRECT_BASIC = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id"
)
WRONG_BASIC = CORRECT_BASIC.replace("count(DISTINCT day)", "count(DISTINCT day) + 1")


def cli_exit(sql, milestone="basic"):
    p = subprocess.run(
        [sys.executable, "run_query.py", "--milestone", milestone, "--sql", sql],
        capture_output=True, text=True,
    )
    return p.returncode


check("correct query -> exit 0 (pass)", cli_exit(CORRECT_BASIC) == 0)
check("wrong values -> exit 1 (fail)", cli_exit(WRONG_BASIC) == 1)
check("syntax error -> exit 2 (query_error)", cli_exit("SELExT 1") == 2)
check("DROP -> exit 3 (blocked)", cli_exit("DROP TABLE vendor_table3_raw") == 3)
check("file read -> exit 3 (blocked)",
      cli_exit("SELECT * FROM read_csv('expected/final_report.csv')") == 3)


# =========================================================================
# API auth: /grade requires a valid X-API-Key header (protects answer keys,
# which the response diffs would otherwise leak).
# =========================================================================
import os

from fastapi.testclient import TestClient

print("\nAPI auth (X-API-Key):")

os.environ["PULSEPOINT_API_KEY"] = "test-secret-123"
client = TestClient(app.app)
GOOD_BODY = {"milestone": "basic", "sql": CORRECT_BASIC}

check("health is open, no key needed -> 200",
      client.get("/health").status_code == 200)
check("no X-API-Key -> 401",
      client.post("/grade", json=GOOD_BODY).status_code == 401)
check("wrong X-API-Key -> 401",
      client.post("/grade", json=GOOD_BODY, headers={"X-API-Key": "nope"}).status_code == 401)

r = client.post("/grade", json=GOOD_BODY, headers={"X-API-Key": "test-secret-123"})
check("correct X-API-Key -> 200", r.status_code == 200)
check("authorized request grades normally (overall=pass)", r.json().get("overall") == "pass")

del os.environ["PULSEPOINT_API_KEY"]
check("key unset on server -> 503 (fail closed)",
      client.post("/grade", json=GOOD_BODY, headers={"X-API-Key": "x"}).status_code == 503)
os.environ["PULSEPOINT_API_KEY"] = "test-secret-123"


print("\n" + ("ALL PASSED" if all(results) else "FAILURES PRESENT"))
sys.exit(0 if all(results) else 1)
