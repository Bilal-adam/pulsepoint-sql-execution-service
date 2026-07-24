"""Regression tests for the comparison engine.

Simulates candidate output by reading the expected CSVs back through DuckDB
(so values arrive with realistic types: BIGINT, DATE, TIMESTAMP), then perturbs
them to exercise each pass/fail path. No real solution SQL required.

Run:  ./.venv/bin/python test_grading.py
"""
import copy
import sys

import comparator
import run_query as rq

# Fixtures are built by reading the expected CSVs, which requires file access,
# so this trusted internal harness uses a non-secure connection on purpose.
con = rq.load_dataset(secure=False)
results = []


def duck_read(path):
    cols, rows = rq.run_query(con, f"SELECT * FROM read_csv('{path}', header=true)")
    return cols, [list(r) for r in rows]


def check(name, cond):
    results.append(bool(cond))
    print(f"  [{'ok ' if cond else 'BAD'}] {name}")


fr_cols, fr_rows = duck_read("expected/final_report.csv")
expected_fr = rq.load_expected("expected/final_report.csv")


def grade_fr(cols, rows, milestone):
    return comparator.compare_result(
        expected_fr, cols, rows,
        rq.FINAL_REPORT_KEY, rq.MILESTONE_COLUMNS[milestone],
        rq.FINAL_REPORT_TYPES, rq.OPTIONAL_FINAL_COLUMNS,
    )


print("final_report:")
for m in ("basic", "intermediate", "advanced"):
    check(f"correct candidate passes {m}", grade_fr(fr_cols, fr_rows, m).passed)

rows = copy.deepcopy(fr_rows)
i = fr_cols.index("num_days_active")
rows[0][i] = float(rows[0][i])
check("int/float coercion (5 == 5.0)", grade_fr(fr_cols, rows, "advanced").passed)

rows = copy.deepcopy(fr_rows)
rows[0][i] = 99
r = grade_fr(fr_cols, rows, "basic")
check("wrong value fails with one cell mismatch",
      not r.passed and len(r.cell_mismatches) == 1 and r.cell_mismatches[0]["column"] == "num_days_active")

rows = copy.deepcopy(fr_rows)
rows[0][fr_cols.index("max_device")] = "mobile|desktop"  # expected 'desktop|mobile'
r = grade_fr(fr_cols, rows, "advanced")
check("pipeset set-match passes with an order note", r.passed and len(r.order_notes) == 1)

rows = copy.deepcopy(fr_rows)
rows[0][fr_cols.index("top_transition_count")] = 999
r = grade_fr(fr_cols, rows, "advanced")
check("optional top_transition_count never fails", r.passed and len(r.optional_mismatches) == 1)

rows = copy.deepcopy(fr_rows)
extra = copy.deepcopy(rows[0])
extra[fr_cols.index("user_id")] = "BOT01"
rows.append(extra)
check("extra row (bot not excluded) fails", not grade_fr(fr_cols, rows, "basic").passed)

cols_m = [c for c in fr_cols if c != "first_seen_date"]
rows_m = [[v for c, v in zip(fr_cols, row) if c != "first_seen_date"] for row in fr_rows]
r = grade_fr(cols_m, rows_m, "basic")
check("missing required column fails", not r.passed and "first_seen_date" in r.missing_columns)

# Case-sensitive matching: wrong casing is NOT auto-mapped.
cols_case = ["Num_Days_Active" if c == "num_days_active" else c for c in fr_cols]
r = grade_fr(cols_case, fr_rows, "basic")
check("wrong casing fails (case-sensitive)",
      not r.passed and "num_days_active" in r.missing_columns and "Num_Days_Active" in r.unexpected_columns)

# Misspelled required column surfaces as BOTH missing and unexpected.
cols_sp = ["total_session" if c == "total_sessions" else c for c in fr_cols]
r = grade_fr(cols_sp, fr_rows, "intermediate")
check("misspelling shows as missing + unexpected",
      not r.passed and "total_sessions" in r.missing_columns and "total_session" in r.unexpected_columns)

print("vendor_table4 diagnostic:")
v4_cols, v4_rows = duck_read("expected/vendor_table4.csv")
expected_v4 = rq.load_expected("expected/vendor_table4.csv")


def grade_v4(cols, rows):
    return comparator.compare_result(
        expected_v4, cols, rows,
        rq.VENDOR_TABLE4_KEY, rq.VENDOR_TABLE4_GRADED, rq.VENDOR_TABLE4_TYPES,
    )


check("correct vendor_table4 passes (incl. NULL ingestion_date)", grade_v4(v4_cols, v4_rows).passed)
rows = copy.deepcopy(v4_rows)
rows[0][v4_cols.index("device")] = "wrongdevice"
check("wrong device detected", not grade_v4(v4_cols, rows).passed)

print("\n" + ("ALL PASSED" if all(results) else "FAILURES PRESENT"))
sys.exit(0 if all(results) else 1)
