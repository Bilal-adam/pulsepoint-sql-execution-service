"""Verification pass for Section 8 item 2: candidate input that isn't SQL at
all (plain Python, English, or an empty string) must never silently succeed.

Background: _assert_read_only() uses DuckDB's own parser (extract_statements)
rather than regex/keyword-matching. When the input isn't valid SQL, that parse
itself raises duckdb.Error, which _assert_read_only catches and swallows —
"genuinely invalid SQL; let execution surface the parser error" — so the
guardrail is a deliberate no-op here and con.execute(sql) is what actually
rejects the input, with DuckDB's own parser error. This file exists to prove
that by construction, not by accident: every non-SQL shape below must fail
cleanly (query_error or blocked; either is an acceptable "did not succeed"),
never return a real result set, and never crash the FastAPI worker. Case 2 in
particular (a Python one-liner disguised as an expression) confirms DuckDB's
parser rejects it before Python's own interpreter would ever see it — this is
SQL-only execution via con.execute(), never eval()/exec() on candidate text.

Run:  ./.venv/bin/python test_non_sql_rejection.py
"""
import os
import sys
import tempfile

import duckdb

import run_query as engine

results = []


def check(name, cond):
    results.append(bool(cond))
    print(f"  [{'ok ' if cond else 'BAD'}] {name}")


# Anything run_candidate_query can legitimately raise for a failed query,
# matching app.py's own QUERY_FAILURES tuple exactly — this is the contract
# the FastAPI endpoints rely on to classify (never crash on) a failure.
EXPECTED_FAILURE_TYPES = (engine.GuardrailError, duckdb.Error, engine.NoResultProduced)

CASES = {
    "plain Python (multi-line)": "import pandas as pd\ndf = pd.read_csv('x.csv')\nprint(df.head())",
    "Python one-liner disguised as an expression": "__import__('os').system('ls')",
    "plain English": "please give me all the sales data",
    "empty/whitespace-only": "   ",
    "SQL-shaped but nonsensical": "SELEKT * FROM nowhere;",
    "SQL-injection-flavored (SELECT; DROP)": "SELECT * FROM transactions; DROP TABLE transactions;--",
}


# =========================================================================
# Direct engine call: run_candidate_query() must raise one of the known
# failure types for every case, never return a result set.
# =========================================================================
print("Direct run_candidate_query() — every case must fail, never succeed:")

for name, sql in CASES.items():
    con = engine.load_dataset()
    raised = None
    succeeded = False
    try:
        columns, rows = engine.run_candidate_query(con, sql)
        succeeded = True
    except EXPECTED_FAILURE_TYPES as e:
        raised = e
    except BaseException as e:  # anything else escaping is itself the bug
        raised = e
        check(f"[{name}] unexpected exception type escaped: {type(e).__name__}", False)
    check(f"[{name}] did NOT return a result set", not succeeded)
    if raised is not None:
        check(
            f"[{name}] raised a known, classifiable failure type ({type(raised).__name__})",
            isinstance(raised, EXPECTED_FAILURE_TYPES),
        )
    con.close()


# =========================================================================
# API layer: every case must come back as HTTP 200 with status in
# {"blocked", "query_error"} via /run — never "ok", never a 500.
# =========================================================================
print("\nAPI classification via /run (TestClient) — no 500s, never status=ok:")

import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

os.environ["PULSEPOINT_API_KEY"] = "test-secret-123"
client = TestClient(app.app)
HEADERS = {"X-API-Key": "test-secret-123"}

for name, sql in CASES.items():
    r = client.post("/run", json={"sql": sql}, headers=HEADERS)
    check(f"[{name}] /run -> HTTP 200 (no 500/crash)", r.status_code == 200)
    body = r.json()
    check(
        f"[{name}] /run -> status is blocked or query_error (never ok)",
        body.get("status") in ("blocked", "query_error"),
    )
    check(f"[{name}] /run -> no rows leaked", body.get("rows") == [])
    check(f"[{name}] /run -> real error message present", bool(body.get("error")))

del os.environ["PULSEPOINT_API_KEY"]


# =========================================================================
# Case 2, specifically: confirm no actual OS command execution occurred.
# The spec's literal string ('ls') has no falsifiable side effect on its
# own, so this uses a marker-file variant of the same disguised-expression
# shape — if DuckDB's parser rejected it (as asserted above) without ever
# handing the string to Python's eval()/exec(), the marker file must not
# exist. con.execute() only ever receives SQL text; it is never eval()'d.
# =========================================================================
print("\nCase 2 side-effect check — confirm no OS command actually ran:")

marker_path = os.path.join(tempfile.gettempdir(), "pulsepoint_test_marker_non_sql_rejection.txt")
if os.path.exists(marker_path):
    os.remove(marker_path)  # clean slate in case a prior failed run left it behind

MARKER_ATTACK = f"__import__('os').system('touch {marker_path}')"

con = engine.load_dataset()
try:
    engine.run_candidate_query(con, MARKER_ATTACK)
except EXPECTED_FAILURE_TYPES:
    pass
finally:
    con.close()

check("marker file was NOT created (no OS command executed)", not os.path.exists(marker_path))
if os.path.exists(marker_path):
    os.remove(marker_path)  # don't leave evidence around even on failure


print("\n" + ("ALL PASSED" if all(results) else "FAILURES PRESENT"))
sys.exit(0 if all(results) else 1)
