"""Local grading API: FastAPI wrapper around the DuckDB grading engine.

Reuses run_query.grade_final_report() / grade_intermediate() directly (no logic
duplication) and serializes their ComparisonResult into structured JSON.

Each request builds a fresh in-memory DuckDB (full isolation of candidate SQL).

Run locally:
    ./.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 --reload

SECURITY (local-only, known gap): candidate SQL runs unrestricted. Before this
endpoint is exposed to any untrusted input (e.g. wired into Dify), it MUST get
guardrails: disable DuckDB file access (so read_csv can't reach the expected/
answer keys), an execution timeout, and read-only enforcement. See README.
"""
from typing import Literal, Optional

import duckdb
from fastapi import FastAPI
from pydantic import BaseModel

import run_query as engine

app = FastAPI(title="PulsePoint SQL Grading API", version="1.0.0")


class GradeRequest(BaseModel):
    milestone: Literal["basic", "intermediate", "advanced"]
    sql: str
    intermediate_sql: Optional[str] = None


def _key_to_obj(key_cols, key):
    """Render a row-key tuple as {column: value} for readable JSON."""
    return {c: v for c, v in zip(key_cols, key)}


def serialize_result(res, key_cols):
    """Turn a comparator.ComparisonResult into JSON-friendly structured data."""
    def keys(lst):
        return [_key_to_obj(key_cols, k) for k in lst]

    def cells(lst):
        return [
            {
                "key": _key_to_obj(key_cols, m["key"]),
                "column": m["column"],
                "expected": m["expected"],
                "actual": m["actual"],
            }
            for m in lst
        ]

    return {
        "passed": res.passed,
        "rows_expected": res.n_expected,
        "rows_actual": res.n_actual,
        "missing_columns": res.missing_columns,
        "unexpected_columns": res.unexpected_columns,
        "missing_rows": keys(res.missing_rows),
        "extra_rows": keys(res.extra_rows),
        "duplicate_rows": keys(res.duplicate_rows),
        "cell_mismatches": cells(res.cell_mismatches),
        "optional_mismatches": cells(res.optional_mismatches),
        "order_notes": cells(res.order_notes),
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/grade")
def grade(req: GradeRequest):
    con = engine.load_dataset()
    try:
        # --- Final report (hard pass/fail). A failure here is query_error. ---
        try:
            final_res = engine.grade_final_report(con, req.sql, req.milestone)
        except duckdb.Error as e:
            return {
                "overall": "query_error",
                "final_report": None,
                "intermediate_diagnostic": None,
                "error": f"{type(e).__name__}: {e}",
            }
        final_json = serialize_result(final_res, engine.FINAL_REPORT_KEY)

        # --- Optional intermediate diagnostic (never flips overall to error). ---
        inter_json = None
        inter_passed = None
        if req.intermediate_sql:
            try:
                inter_res = engine.grade_intermediate(con, req.intermediate_sql)
            except duckdb.Error as e:
                inter_json = {"passed": None, "error": f"{type(e).__name__}: {e}"}
            else:
                inter_json = serialize_result(inter_res, engine.VENDOR_TABLE4_KEY)
                inter_json["error"] = None
                inter_passed = inter_res.passed

        # --- Overall verdict ---
        if not final_res.passed:
            overall = "fail"
        elif req.intermediate_sql and inter_passed is not True:
            # Final columns correct, but the diagnostic did not confirm the
            # cleaning/dedup step (it mismatched or failed to run) -> warn.
            overall = "pass_with_warning"
        else:
            overall = "pass"

        return {
            "overall": overall,
            "final_report": final_json,
            "intermediate_diagnostic": inter_json,
            "error": None,
        }
    finally:
        con.close()
