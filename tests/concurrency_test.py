#!/usr/bin/env python3
"""Concurrency / session-isolation verification for the PulsePoint SQL
execution service.

Standalone, NOT wired into any existing test suite. Hits the live local
service at http://127.0.0.1:8000 with concurrent requests and asserts that
requests do not interfere with one another:

  * distinct concurrent queries each get their OWN result back (no cross-talk),
  * malformed vs. blocked statuses are matched to the query that was sent
    (not swapped between threads),
  * one slow query that hits the 5s timeout does NOT delay or corrupt the
    fast queries running alongside it.

The same three checks are repeated against /run and /grade.

Run (from the execution-service dir, with the service already up):
    PULSEPOINT_API_KEY=<key> ./.venv/bin/python tests/concurrency_test.py

Auth: uses the PULSEPOINT_API_KEY env var as the X-API-Key header (the same
key the running service is configured with).

Exit code is non-zero if any test fails. Timings are reported but wall-clock
is NOT a pass/fail criterion — it is only a throughput signal.
"""
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE_URL = os.environ.get("PULSEPOINT_BASE_URL", "http://127.0.0.1:8000")
API_KEY = os.environ.get("PULSEPOINT_API_KEY")

# The correct "basic"-milestone answer (derived + verified against the live
# expected/final_report.csv): the three non-internal users with their active
# days and first/last seen dates.
CORRECT_BASIC = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE is_internal = false GROUP BY user_id"
)
# Wrong answer: drops the is_internal filter, so the bot user (BOT01) leaks in
# as an extra row -> grades "fail".
WRONG_BASIC = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw GROUP BY user_id"
)
# A query heavy enough to blow past the 5s guardrail timeout -> "blocked".
SLOW_SQL = (
    "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t) "
    "SELECT count(*) FROM t"
)
MALFORMED_SQL = "SELCT 1"                       # -> query_error
BLOCKED_DDL_SQL = "DROP TABLE vendor_table3_raw"  # -> blocked (read-only guardrail)
BLOCKED_DML_SQL = "DELETE FROM vendor_table3_raw"  # -> blocked (read-only guardrail)

# httpx client shared across threads (httpx.Client is thread-safe). The pool is
# sized above our max concurrency so the CLIENT never serializes requests — any
# serialization we observe would be the SERVER's, which is what we're testing.
client = httpx.Client(
    base_url=BASE_URL,
    headers={"X-API-Key": API_KEY or "", "Content-Type": "application/json"},
    timeout=30.0,  # well above the server's 5s query timeout
    limits=httpx.Limits(max_connections=40, max_keepalive_connections=40),
)

results_summary = []  # (name, passed, detail)


def post(path, payload):
    """POST and return (json_body, elapsed_seconds)."""
    t0 = time.perf_counter()
    r = client.post(path, json=payload)
    dt = time.perf_counter() - t0
    try:
        body = r.json()
    except Exception:
        body = {"_http_status": r.status_code, "_text": r.text[:200]}
    return body, dt


def run_concurrent(items, fn, max_workers=20):
    """Map fn over items concurrently, preserving input order in the output.
    Returns (ordered_results, batch_wall_clock_seconds)."""
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        out = list(ex.map(fn, items))
    return out, time.perf_counter() - t0


def record(name, failures, detail=""):
    passed = not failures
    results_summary.append((name, passed, detail))
    status = "PASS" if passed else "FAIL"
    print(f"\n[{status}] {name}  {detail}")
    if failures:
        for f in failures[:20]:
            print(f"    - {f}")
    return passed


# ---------------------------------------------------------------------------
# /run tests
# ---------------------------------------------------------------------------
def run_query_sql(uid, echo):
    return (
        f"SELECT '{uid}' AS tag, {echo} AS echo, count(*) AS n "
        f"FROM vendor_table3_raw WHERE user_id = '{uid}'"
    )


def test_run_crosstalk():
    """15 concurrent /run queries, each with a distinct tag + echo. Every
    response must carry back its OWN tag/echo — proof of no cross-talk."""
    n = 15
    items = [(f"runtag_{i:02d}", 1000 + i * 37) for i in range(n)]

    def work(item):
        uid, echo = item
        body, dt = post("/run", {"sql": run_query_sql(uid, echo)})
        return uid, echo, body, dt

    out, wall = run_concurrent(items, work)
    failures = []
    for uid, echo, body, _dt in out:
        if body.get("status") != "ok":
            failures.append(f"{uid}: status={body.get('status')} error={body.get('error')}")
            continue
        rows = body.get("rows") or []
        if not rows:
            failures.append(f"{uid}: no rows returned")
            continue
        got_tag, got_echo = rows[0][0], rows[0][1]
        if got_tag != uid or got_echo != echo:
            failures.append(f"{uid}/echo={echo}: CROSS-TALK -> got tag={got_tag!r} echo={got_echo!r}")
    return record("Test 1  /run cross-talk (15 concurrent distinct queries)",
                  failures, f"[{n} queries, batch wall-clock {wall:.2f}s]")


def test_run_mixed_status():
    """One concurrent batch mixing valid + malformed + blocked queries. Each
    response's status must match the query THAT thread sent (no swap)."""
    labeled = []
    for i in range(9):
        uid = f"mixtag_{i:02d}"
        labeled.append(("ok", uid, run_query_sql(uid, 500 + i)))
    labeled += [
        ("query_error", "bad_selct", "SELCT 1"),
        ("query_error", "bad_frm", "SELECT * FRM vendor_table3_raw"),
        ("query_error", "bad_where", "SELECT user_id FROM vendor_table3_raw WHERE"),
        ("blocked", "ddl_drop", BLOCKED_DDL_SQL),
        ("blocked", "dml_delete", BLOCKED_DML_SQL),
        ("blocked", "file_read", "SELECT * FROM read_csv('expected/final_report.csv')"),
    ]
    # Interleave so blocked/error/valid are genuinely concurrent, not grouped.
    labeled.sort(key=lambda x: hash(x[1]))

    def work(item):
        expected, uid, sql = item
        body, dt = post("/run", {"sql": sql})
        return expected, uid, body, dt

    out, wall = run_concurrent(labeled, work)
    failures = []
    for expected, uid, body, _dt in out:
        got = body.get("status")
        if got != expected:
            failures.append(f"{uid}: expected status={expected}, got={got} (error={body.get('error')})")
        elif expected == "ok":
            rows = body.get("rows") or [[None]]
            if rows[0][0] != uid:
                failures.append(f"{uid}: CROSS-TALK -> ok result carried tag={rows[0][0]!r}")
    return record("Test 2  /run mixed valid+malformed+blocked (concurrent, status matched)",
                  failures, f"[{len(labeled)} queries, batch wall-clock {wall:.2f}s]")


def test_run_slow_isolation():
    """1 slow query (hits the 5s timeout -> blocked) concurrent with 10 fast
    correct queries. The fast queries must return correct results and must NOT
    be delayed by the slow one timing out."""
    FAST = 10
    items = [("SLOW", None)] + [("FAST", f"fasttag_{i:02d}") for i in range(FAST)]

    def work(item):
        kind, uid = item
        if kind == "SLOW":
            body, dt = post("/run", {"sql": SLOW_SQL})
            return kind, uid, body, dt
        body, dt = post("/run", {"sql": run_query_sql(uid, 7000 + hash(uid) % 1000)})
        return kind, uid, body, dt

    out, wall = run_concurrent(items, work, max_workers=FAST + 1)
    failures = []
    slow_dt = None
    fast_dts = []
    for kind, uid, body, dt in out:
        if kind == "SLOW":
            slow_dt = dt
            if body.get("status") != "blocked":
                failures.append(f"SLOW: expected status=blocked (timeout), got={body.get('status')}")
            elif "timeout" not in (body.get("error") or "").lower():
                failures.append(f"SLOW: blocked but error not a timeout: {body.get('error')}")
        else:
            fast_dts.append(dt)
            if body.get("status") != "ok":
                failures.append(f"{uid}: fast query not ok -> status={body.get('status')}")
                continue
            rows = body.get("rows") or [[None]]
            if rows[0][0] != uid:
                failures.append(f"{uid}: CROSS-TALK/corruption -> tag={rows[0][0]!r}")
    # Isolation assertion: the slowest fast query must finish well under the
    # slow query's ~5s wall time. If the fast ones were serialized behind the
    # slow one, they'd each take ~5s+.
    slow_max_fast = max(fast_dts) if fast_dts else 0.0
    if slow_max_fast >= 4.0:
        failures.append(
            f"ISOLATION: a fast query took {slow_max_fast:.2f}s (>=4.0s) — "
            f"appears serialized behind the slow query")
    detail = (f"[slow={slow_dt:.2f}s (blocked), fast n={len(fast_dts)} "
              f"min={min(fast_dts):.2f}s max={max(fast_dts):.2f}s "
              f"mean={sum(fast_dts)/len(fast_dts):.2f}s, batch wall-clock {wall:.2f}s]")
    return record("Test 3  /run slow-query isolation (1 slow + 10 fast concurrent)",
                  failures, detail)


# ---------------------------------------------------------------------------
# /grade tests (repeat of 1-3)
# ---------------------------------------------------------------------------
def grade_payload(sql, uid):
    # Unique trailing comment makes each request distinguishable server-side
    # without changing the result (so correct stays pass, wrong stays fail).
    return {"milestone": "basic", "sql": f"{sql} /* {uid} */"}


def test_grade_crosstalk():
    """15 concurrent /grade requests alternating correct (pass) and wrong
    (fail) SQL. Each response's `overall` must match the SQL that thread sent."""
    n = 15
    items = []
    for i in range(n):
        if i % 2 == 0:
            items.append(("pass", f"gpass_{i:02d}", CORRECT_BASIC))
        else:
            items.append(("fail", f"gfail_{i:02d}", WRONG_BASIC))

    def work(item):
        expected, uid, sql = item
        body, dt = post("/grade", grade_payload(sql, uid))
        return expected, uid, body, dt

    out, wall = run_concurrent(items, work)
    failures = []
    n_pass = n_fail = 0
    for expected, uid, body, _dt in out:
        got = body.get("overall")
        if expected == "pass":
            n_pass += 1
        else:
            n_fail += 1
        if got != expected:
            failures.append(f"{uid}: expected overall={expected}, got={got} (error={body.get('error')})")
    return record("Test 4a /grade cross-talk (15 concurrent, pass/fail matched to own SQL)",
                  failures, f"[{n_pass} pass + {n_fail} fail queries, batch wall-clock {wall:.2f}s]")


def test_grade_mixed_status():
    """Concurrent /grade batch mixing pass / fail / query_error / blocked.
    Each `overall` must match the category that thread sent."""
    labeled = []
    for i in range(4):
        labeled.append(("pass", f"gm_pass_{i}", CORRECT_BASIC))
        labeled.append(("fail", f"gm_fail_{i}", WRONG_BASIC))
    labeled += [
        ("query_error", "gm_err_1", MALFORMED_SQL),
        ("query_error", "gm_err_2", "SELECT * FRM vendor_table3_raw"),
        ("blocked", "gm_blk_1", BLOCKED_DDL_SQL),
        ("blocked", "gm_blk_2", BLOCKED_DML_SQL),
    ]
    labeled.sort(key=lambda x: hash(x[1]))

    def work(item):
        expected, uid, sql = item
        body, dt = post("/grade", grade_payload(sql, uid))
        return expected, uid, body, dt

    out, wall = run_concurrent(labeled, work)
    failures = []
    for expected, uid, body, _dt in out:
        got = body.get("overall")
        if got != expected:
            failures.append(f"{uid}: expected overall={expected}, got={got} (error={body.get('error')})")
    return record("Test 4b /grade mixed pass/fail/query_error/blocked (concurrent, matched)",
                  failures, f"[{len(labeled)} queries, batch wall-clock {wall:.2f}s]")


def test_grade_slow_isolation():
    """1 slow /grade (times out -> blocked) concurrent with 10 fast correct
    /grade (pass). Fast ones must pass and must not be delayed by the slow one."""
    FAST = 10
    items = [("SLOW", None)] + [("FAST", f"gfast_{i:02d}") for i in range(FAST)]

    def work(item):
        kind, uid = item
        if kind == "SLOW":
            body, dt = post("/grade", {"milestone": "basic", "sql": SLOW_SQL})
            return kind, uid, body, dt
        body, dt = post("/grade", grade_payload(CORRECT_BASIC, uid))
        return kind, uid, body, dt

    out, wall = run_concurrent(items, work, max_workers=FAST + 1)
    failures = []
    slow_dt = None
    fast_dts = []
    for kind, uid, body, dt in out:
        if kind == "SLOW":
            slow_dt = dt
            if body.get("overall") != "blocked":
                failures.append(f"SLOW: expected overall=blocked (timeout), got={body.get('overall')}")
            elif "timeout" not in (body.get("error") or "").lower():
                failures.append(f"SLOW: blocked but error not a timeout: {body.get('error')}")
        else:
            fast_dts.append(dt)
            if body.get("overall") != "pass":
                failures.append(f"{uid}: fast grade not pass -> overall={body.get('overall')} error={body.get('error')}")
    slow_max_fast = max(fast_dts) if fast_dts else 0.0
    if slow_max_fast >= 4.0:
        failures.append(
            f"ISOLATION: a fast grade took {slow_max_fast:.2f}s (>=4.0s) — "
            f"appears serialized behind the slow query")
    detail = (f"[slow={slow_dt:.2f}s (blocked), fast n={len(fast_dts)} "
              f"min={min(fast_dts):.2f}s max={max(fast_dts):.2f}s "
              f"mean={sum(fast_dts)/len(fast_dts):.2f}s, batch wall-clock {wall:.2f}s]")
    return record("Test 4c /grade slow-query isolation (1 slow + 10 fast concurrent)",
                  failures, detail)


def main():
    if not API_KEY:
        print("ERROR: PULSEPOINT_API_KEY env var is not set.", file=sys.stderr)
        return 2
    # Preflight: service reachable?
    try:
        h = client.get("/health")
        print(f"service /health -> {h.status_code} {h.text.strip()}")
    except Exception as e:
        print(f"ERROR: cannot reach service at {BASE_URL}: {e}", file=sys.stderr)
        return 2

    print(f"\nTarget: {BASE_URL}   (5s server query timeout)\n" + "=" * 72)

    total_t0 = time.perf_counter()
    tests = [
        test_run_crosstalk,
        test_run_mixed_status,
        test_run_slow_isolation,
        test_grade_crosstalk,
        test_grade_mixed_status,
        test_grade_slow_isolation,
    ]
    for t in tests:
        t()
    total_wall = time.perf_counter() - total_t0

    print("\n" + "=" * 72)
    print("SUMMARY")
    all_pass = True
    for name, passed, detail in results_summary:
        all_pass = all_pass and passed
        print(f"  {'PASS' if passed else 'FAIL'}  {name}")
    print("=" * 72)
    print(f"Total wall-clock across all batches: {total_wall:.2f}s "
          f"(throughput signal only, not pass/fail)")
    print(f"OVERALL: {'ALL TESTS PASSED' if all_pass else 'SOME TESTS FAILED'}")
    return 0 if all_pass else 1


if __name__ == "__main__":
    try:
        code = main()
    finally:
        client.close()
    sys.exit(code)
