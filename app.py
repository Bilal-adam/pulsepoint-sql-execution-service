"""Local grading API: FastAPI wrapper around the DuckDB grading engine.

Reuses run_query.grade_final_report() / grade_intermediate() directly (no logic
duplication) and serializes their ComparisonResult into structured JSON.

Each request builds a fresh in-memory DuckDB (full isolation of candidate SQL).

Run locally:
    ./.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 --reload

SECURITY: candidate SQL runs under three guardrails (see run_query.py):
  1. file access disabled  (load_dataset locks the connection; no read_csv of
     the expected/ answer keys or any file)
  2. execution timeout     (run_candidate_query cancels overruns; default 5s,
     PULSEPOINT_QUERY_TIMEOUT env var)
  3. read-only             (only SELECT statements; DDL/DML rejected)
A final query rejected by a guardrail is reported as overall="blocked"; a
genuine SQL error (syntax, unknown table/column) is overall="query_error". The
reason is in `error` either way. The distinction matters downstream: a block may
be worth flagging as suspicious, a query_error is likely an honest mistake.

AUTH: POST /grade requires an `X-API-Key` header matching the PULSEPOINT_API_KEY
env var. This is required before exposing the service (e.g. via a tunnel to
Dify): the response echoes expected answer-key values in its diffs, so an
unauthenticated public endpoint would leak the answer keys. If PULSEPOINT_API_KEY
is unset, /grade fails closed with 503. /health needs no key.
"""
import hmac
import ipaddress
import os
from typing import Literal, Optional

import duckdb
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

import run_query as engine

app = FastAPI(title="PulsePoint SQL Grading API", version="1.1.0")

API_KEY_HEADER = "X-API-Key"

# ---------------------------------------------------------------------------
# Request size limit — defense-in-depth for direct callers that bypass the
# frontend BFF (which applies its own 256kb express.json limit).
# ---------------------------------------------------------------------------
# 16KB, not 10KB: the frontend BFF accepts candidate SQL up to SQL_MAX_LENGTH
# (10000 chars), and that SQL is forwarded inside a JSON envelope alongside
# `milestone` and an optional `intermediate_sql`. At a 10KB body limit a
# submission the BFF had already accepted could still be rejected here with a
# false 413, so the two limits are set to compose rather than conflict.
MAX_BODY_BYTES = int(os.environ.get("PULSEPOINT_MAX_BODY_BYTES", 16 * 1024))


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject oversized request bodies with 413 before any body is read.

    Checks Content-Length only (fast, no body read). Acceptable here because
    DuckDB/uvicorn already reject truncated or mismatched bodies naturally, and
    candidate SQL is never sent chunked-transfer-encoded from server.js.
    """

    async def dispatch(self, request, call_next):
        content_length = request.headers.get("content-length")
        if content_length is not None and int(content_length) > MAX_BODY_BYTES:
            return JSONResponse(
                status_code=413,
                content={"error": "Request body too large."},
            )
        return await call_next(request)


# ---------------------------------------------------------------------------
# IP-range observation — LOG ONLY by default ("crawl, walk, run").
#
# The CIDRs below are Render's Oregon-region shared outbound ranges (the same
# ones sent to Sanjeeb Lenka for the Athena YouTrack ticket). They are shared
# with other Render customers in the region, so they are NOT an exclusive
# identity for this frontend — which is exactly why enforcement stays off until
# real logs confirm the ranges are stable and correct.
# ---------------------------------------------------------------------------
ALLOWED_CIDRS = [
    c.strip()
    for c in os.environ.get(
        "PULSEPOINT_ALLOWED_CIDRS", "74.220.48.0/24,74.220.56.0/24"
    ).split(",")
    if c.strip()
]
ENFORCE_IP_ALLOWLIST = (
    os.environ.get("PULSEPOINT_ENFORCE_IP_ALLOWLIST", "false").lower() == "true"
)


def _client_in_allowed_ranges(client_ip: str) -> bool:
    try:
        ip = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    return any(ip in ipaddress.ip_network(cidr) for cidr in ALLOWED_CIDRS)


class IpAllowlistMiddleware(BaseHTTPMiddleware):
    """Log every out-of-range caller; only block when explicitly enforced.

    /health is exempt entirely so Render's own health checks can never be
    blocked once enforcement is eventually turned on.
    """

    async def dispatch(self, request, call_next):
        if request.url.path == "/health":
            return await call_next(request)

        client_ip = request.client.host if request.client else None
        in_range = client_ip and _client_in_allowed_ranges(client_ip)
        if not in_range:
            print(
                f"[ip-allowlist] out-of-range request from {client_ip} to {request.url.path}"
            )
            if ENFORCE_IP_ALLOWLIST:
                return JSONResponse(status_code=403, content={"error": "Forbidden."})
        return await call_next(request)


app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(IpAllowlistMiddleware)


def require_api_key(x_api_key: Optional[str] = Header(default=None, alias=API_KEY_HEADER)):
    """FastAPI dependency: require a valid X-API-Key header.

    Reads the expected key from PULSEPOINT_API_KEY at request time. Fails closed:
    if the server has no key configured, /grade is unavailable (503) rather than
    silently open. Uses a constant-time compare.
    """
    expected = os.environ.get("PULSEPOINT_API_KEY")
    if not expected:
        raise HTTPException(status_code=503, detail="Server misconfigured: PULSEPOINT_API_KEY is not set")
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Missing or invalid API key")


class GradeRequest(BaseModel):
    milestone: Literal["basic", "intermediate", "advanced"]
    sql: str
    intermediate_sql: Optional[str] = None


class GradeRequest(BaseModel):
    milestone: Literal["basic", "intermediate", "advanced"]
    sql: str
    intermediate_sql: Optional[str] = None


class RunRequest(BaseModel):
    sql: str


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


def _err_msg(e):
    """Human-readable message for a failed/blocked candidate query. Guardrail
    violations already carry a clear message; DuckDB errors get their type."""
    if isinstance(e, engine.GuardrailError):
        return str(e)
    return f"{type(e).__name__}: {e}"


def _failure_status(e):
    """Classify why a candidate query produced no result set:
      - "blocked"     -> rejected by a security guardrail (file access,
                         read-only, timeout). Policy violation, not a SQL bug;
                         may warrant flagging as suspicious.
      - "query_error" -> a genuine DuckDB error (syntax, unknown table/column,
                         type mismatch). An honest SQL mistake.
    """
    return "blocked" if isinstance(e, engine.GuardrailError) else "query_error"


# Errors that mean "this candidate query did not produce a result set":
# guardrail blocks (GuardrailError) plus genuine DuckDB errors.
QUERY_FAILURES = (engine.GuardrailError, duckdb.Error, engine.NoResultProduced)


def _json_cell(v):
    """Coerce one DuckDB result cell into something FastAPI's JSON encoder can
    serialize. Primitives pass through; dates/timestamps/Decimals and any other
    exotic type are stringified so the response never fails to encode."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/run", dependencies=[Depends(require_api_key)])
def run(req: RunRequest):
    """Run a candidate query and return its result set — no grading/comparison.

    Backs the candidate-facing "run and iterate" editor. Candidate SQL goes
    through the exact same guardrails as /grade (file access disabled, read-only,
    timeout) via engine.run_candidate_query. Failures are classified the same
    way: a guardrail block -> "blocked", a genuine DuckDB error -> "query_error".
    Auth matches /grade (X-API-Key) for consistency, even though no answer keys
    are echoed here.
    """
    con = engine.load_dataset()
    try:
        try:
            columns, rows = engine.run_candidate_query(con, req.sql)
        except QUERY_FAILURES as e:
            return {
                "status": _failure_status(e),
                "columns": [],
                "rows": [],
                "error": _err_msg(e),
            }
        return {
            "status": "ok",
            "columns": columns,
            "rows": [[_json_cell(v) for v in row] for row in rows],
            "error": None,
        }
    finally:
        con.close()


@app.post("/grade", dependencies=[Depends(require_api_key)])
def grade(req: GradeRequest):
    con = engine.load_dataset()
    try:
        # --- Final report (hard pass/fail). A failure here ends the request. ---
        # A guardrail block -> "blocked"; a genuine SQL error -> "query_error".
        # The reason is in `error` either way.
        try:
            final_res = engine.grade_final_report(con, req.sql, req.milestone)
        except QUERY_FAILURES as e:
            return {
                "overall": _failure_status(e),
                "final_report": None,
                "intermediate_diagnostic": None,
                "error": _err_msg(e),
            }
        final_json = serialize_result(final_res, engine.FINAL_REPORT_KEY)

        # --- Optional intermediate diagnostic (never flips overall to error). ---
        inter_json = None
        inter_passed = None
        if req.intermediate_sql:
            try:
                inter_res = engine.grade_intermediate(con, req.intermediate_sql)
            except QUERY_FAILURES as e:
                inter_json = {"passed": None, "status": _failure_status(e), "error": _err_msg(e)}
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
