"""Execute a candidate SQL query against the fixed vendor dataset in DuckDB and
grade it against the expected output for a milestone.

Loads data/vendor_table3_raw.csv into an in-memory DuckDB database as table
`vendor_table3_raw`, runs the candidate SQL, and (optionally) compares the
result semantically against the expected final report for a chosen milestone.

Local CLI usage
---------------
Just inspect (no grading):
    ./.venv/bin/python run_query.py
    ./.venv/bin/python run_query.py --sql "SELECT count(*) FROM vendor_table3_raw"

Grade a milestone (basic | intermediate | advanced):
    ./.venv/bin/python run_query.py --milestone basic    --file candidate_report.sql
    ./.venv/bin/python run_query.py --milestone advanced  --sql "SELECT ...;"

Add the optional intermediate cleaning/dedup diagnostic (vs vendor_table4):
    ./.venv/bin/python run_query.py --milestone intermediate \
        --file candidate_report.sql --intermediate-file candidate_clean.sql
"""
import argparse
import csv
import os
import re
import sys
import threading

import duckdb

import comparator

# Max wall-clock a single candidate query may run before being cancelled.
# Override with the PULSEPOINT_QUERY_TIMEOUT env var (seconds).
DEFAULT_QUERY_TIMEOUT_S = float(os.environ.get("PULSEPOINT_QUERY_TIMEOUT", "5"))


class GuardrailError(Exception):
    """A candidate query was rejected or cancelled by a security guardrail.

    Distinct from duckdb.Error (a genuine SQL bug/syntax error): a GuardrailError
    means the query was blocked by policy, not that the SQL was malformed.
    """


class QueryTimeout(GuardrailError):
    """Candidate query exceeded the execution timeout."""


class DisallowedStatement(GuardrailError):
    """Candidate query contained a non-SELECT (DDL/DML) statement."""


class FileAccessBlocked(GuardrailError):
    """Candidate query tried to access the filesystem (file access is disabled)."""


class NoResultProduced(Exception):
    """Raised when a query executes without error but produces no result set
    (e.g. a comment-only statement, or a no-op that DuckDB doesn't return a
    relation for). Classified as query_error, not blocked."""
    pass

RAW_CSV = "data/vendor_table3_raw.csv"
RAW_TABLE = "vendor_table3_raw"
EXPECTED_DIR = "expected"

# Explicit column types so loading is deterministic (no reliance on CSV sniffing).
RAW_COLUMNS = {
    "day": "DATE",
    "user_id": "VARCHAR",
    "device": "VARCHAR",
    "vendor_batch_id": "VARCHAR",
    "ingestion_date": "TIMESTAMP",
    "region": "VARCHAR",
    "app_version": "VARCHAR",
    "is_internal": "BOOLEAN",
}

# --- Grading schema: final report -----------------------------------------
FINAL_REPORT_KEY = ["user_id"]
FINAL_REPORT_TYPES = {
    "user_id": "str",
    "num_days_active": "int",
    "total_sessions": "int",
    "max_device": "pipeset",
    "max_device_sessions": "int",
    "top_transition": "pipeset",
    "top_transition_count": "int",
    "device_switches": "int",
    "distinct_devices": "int",
    "multi_device_days": "int",
    "longest_same_device_streak": "int",
    "first_seen_date": "date",
    "last_seen_date": "date",
}

# Cumulative milestone requirements (each builds on the previous).
_BASIC = ["num_days_active", "first_seen_date", "last_seen_date"]
_INTERMEDIATE = _BASIC + ["total_sessions", "distinct_devices"]
_ADVANCED = _INTERMEDIATE + [
    "max_device",
    "max_device_sessions",
    "top_transition",
    "device_switches",
    "multi_device_days",
    "longest_same_device_streak",
]
MILESTONE_COLUMNS = {
    "basic": _BASIC,
    "intermediate": _INTERMEDIATE,
    "advanced": _ADVANCED,
}
# Compared and reported, but never affects pass/fail (not in the official 11).
OPTIONAL_FINAL_COLUMNS = ["top_transition_count"]

# --- Grading schema: intermediate diagnostic (vendor_table4) ---------------
VENDOR_TABLE4_KEY = ["user_id", "day", "session_idx_in_day"]
VENDOR_TABLE4_TYPES = {
    "day": "date",
    "user_id": "str",
    "session_idx_in_day": "int",
    "device": "str",
    "vendor_batch_id": "str",
    "ingestion_date": "datetime",
    "region": "str",
    "app_version": "str",
}
VENDOR_TABLE4_GRADED = ["device", "vendor_batch_id", "ingestion_date", "region", "app_version"]


# --------------------------------------------------------------------------
# Data loading & execution
# --------------------------------------------------------------------------
def _columns_struct(cols):
    return "{" + ", ".join(f"'{n}': '{t}'" for n, t in cols.items()) + "}"


def _lock_down(con):
    """Disable all external/file-system access before candidate SQL runs, so a
    candidate cannot read_csv() the expected/ answer keys or any other file.

    This is irreversible for the life of the connection (DuckDB does not allow
    re-enabling external access once disabled), so a candidate cannot turn it
    back on. Must be called AFTER the dataset has been loaded from CSV.
    """
    con.execute("SET enable_external_access=false")


def load_dataset(csv_path=RAW_CSV, table=RAW_TABLE, columns=RAW_COLUMNS, secure=True):
    """Create an in-memory DuckDB connection with the raw vendor table loaded.

    secure=True (default) locks the connection down (no file access) after
    loading — this is what all candidate-facing grading uses. secure=False is
    for trusted internal use only (e.g. building test fixtures that must read
    other CSVs); never expose a non-secure connection to candidate SQL.
    """
    con = duckdb.connect(":memory:")
    con.execute(
        f"CREATE TABLE {table} AS "
        f"SELECT * FROM read_csv('{csv_path}', header=true, "
        f"columns={_columns_struct(columns)}, nullstr='')"
    )

    # Additional reference datasets for the screening-stage Dify bot (candidates
    # run ad-hoc SQL against these). These are always present alongside
    # vendor_table3_raw and do not affect grading. Built from inline VALUES so
    # they need no CSV files or extra dependencies. Declared as CREATE TABLE
    # (typed columns) + INSERT so each table keeps the exact column names/types
    # below (DuckDB's CTAS does not accept a column-definition list).
    # Section 6 item 3 fix: this table's real column types must match what
    # candidates are told in server.js's problem bank (EXPECTED_TYPES.A —
    # "transaction_id = INTEGER, amount = DECIMAL"). It previously declared
    # transaction_id VARCHAR and amount DOUBLE — the DOUBLE mismatch is the
    # actual cause of Charchit's "150 in one panel, 150.00 in another" report
    # (DOUBLE drops trailing zeros on display; DECIMAL does not). Fixed both
    # mismatches together since they're the same two lines.
    con.execute(
        "CREATE TABLE transactions "
        "(transaction_id INTEGER, customer_id VARCHAR, amount DECIMAL(10,2), transaction_date DATE)"
    )
    con.execute(
        "INSERT INTO transactions VALUES "
        "(101,'C1',250.00, DATE '2024-01-03'), "
        "(102,'C1',90.00,  DATE '2024-01-05'), "
        "(103,'C2',400.00, DATE '2024-01-04'), "
        "(104,'C2',150.00, DATE '2024-01-04')"
    )
    con.execute(
        "CREATE TABLE sales_reps (rep_id VARCHAR, region VARCHAR, total_sales INTEGER)"
    )
    con.execute(
        "INSERT INTO sales_reps VALUES "
        "('R1','West',50000), "
        "('R2','West',50000), "
        "('R3','West',42000), "
        "('R4','East',61000)"
    )
    con.execute(
        "CREATE TABLE user_profiles (user_id VARCHAR, tags VARCHAR)"
    )
    con.execute(
        "INSERT INTO user_profiles VALUES "
        "('U1','python|sql|excel'), "
        "('U2','sql|tableau'), "
        "('U3','python|sql')"
    )
    con.execute(
        "CREATE TABLE user_signups (signup_id INTEGER, email VARCHAR, signup_date DATE)"
    )
    con.execute(
        "INSERT INTO user_signups VALUES "
        "(1,'a@example.com', DATE '2024-01-01'), "
        "(2,'b@example.com', DATE '2024-01-02'), "
        "(3,'a@example.com', DATE '2024-01-05'), "
        "(4,'c@example.com', DATE '2024-01-03')"
    )

    if secure:
        _lock_down(con)
    return con


def run_query(con, sql):
    """Execute arbitrary SQL and return (column_names, rows). Trusted callers
    only (no guardrails) — candidate SQL must go through run_candidate_query."""
    rel = con.execute(sql)
    if rel is None:
        return [], []
    columns = [d[0] for d in rel.description] if rel.description else []
    rows = rel.fetchall()
    return columns, rows


_STRING_LITERAL_OR_COMMENT_RE = re.compile(
    r"'(?:[^'\\]|\\.)*'"       # single-quoted string
    r"|\"(?:[^\"\\]|\\.)*\""   # double-quoted string
    r"|--[^\n]*"               # line comment
    r"|/\*.*?\*/",             # block comment
    re.DOTALL,
)

# BigQuery-only function names with no MySQL equivalent naming. Deliberately
# narrow: the SAFE_* family of error-suppressing arithmetic/cast functions has
# no MySQL counterpart at all, so matching one of these names is unambiguous.
_BIGQUERY_ONLY_FUNCTIONS = (
    "SAFE_DIVIDE",
    "SAFE_CAST",
    "SAFE_ADD",
    "SAFE_SUBTRACT",
    "SAFE_MULTIPLY",
    "SAFE_NEGATE",
)

_PG_CAST_RE = re.compile(r"::\s*[A-Za-z_]\w*")
_PG_ILIKE_RE = re.compile(r"(?i)\bILIKE\b")
_PG_RETURNING_RE = re.compile(r"(?i)\bRETURNING\b")
# BigQuery fully-qualified `project.dataset.table` backtick ref: exactly the
# three dot-separated segments inside a single pair of backticks. Standard
# MySQL backtick identifiers never contain a dot, so any dot inside backticks
# is already suspicious; requiring two dots (three segments) keeps this to
# the unambiguous BigQuery shape rather than flagging every stray dot.
_BQ_BACKTICK_REF_RE = re.compile(r"`[\w-]+\.[\w-]+\.[\w-]+`")


def detect_non_mysql_dialect(sql):
    """Best-effort, low-false-positive scan for unambiguous non-MySQL syntax
    markers (PostgreSQL/BigQuery-isms). Returns a short human-readable reason
    string if a high-confidence marker is found, else None.

    Deliberately conservative: only flags syntax that is never valid MySQL.
    Anything ambiguous (standard single-identifier backtick quoting,
    LIMIT/OFFSET, ordinary JOIN/GROUP BY/subqueries, EXTRACT(... FROM ...),
    etc.) is left alone -- a false positive here would reject a legitimate
    candidate's correct MySQL query, which is worse than missing an obvious
    dialect mistake.

    This is a text-only lint (no SQL parsing), so string literals and
    comments are blanked out first to avoid matching a dialect keyword that
    only appears inside candidate data or a comment.
    """
    clean = _STRING_LITERAL_OR_COMMENT_RE.sub(" ", sql)

    if _PG_CAST_RE.search(clean):
        return "PostgreSQL-only `::type` cast syntax"
    if _PG_ILIKE_RE.search(clean):
        return "PostgreSQL-only ILIKE operator"
    if _PG_RETURNING_RE.search(clean):
        return "PostgreSQL-only RETURNING clause"
    if _BQ_BACKTICK_REF_RE.search(clean):
        return "BigQuery-style fully-qualified `project.dataset.table` backtick reference"
    for fn in _BIGQUERY_ONLY_FUNCTIONS:
        if re.search(rf"(?i)\b{fn}\s*\(", clean):
            return f"BigQuery-only function {fn}()"

    return None


def _assert_read_only(con, sql):
    """Reject candidate SQL that contains any non-SELECT statement.

    Uses DuckDB's own parser (extract_statements) rather than regex, so every
    statement's type is known exactly. Only StatementType.SELECT is allowed;
    CREATE/DROP/INSERT/UPDATE/DELETE/ALTER/COPY/ATTACH/PRAGMA/SET/etc. are all
    rejected before execution. Malformed SQL is left to fail at execution with
    its real parser error (reported as a query error, not a guardrail block).
    """
    try:
        statements = con.extract_statements(sql)
    except duckdb.Error:
        return  # genuinely invalid SQL; let execution surface the parser error
    for st in statements:
        if st.type != duckdb.StatementType.SELECT:
            kind = str(st.type).split(".")[-1]
            raise DisallowedStatement(
                f"Only read-only SELECT statements are allowed; found a {kind} statement. "
                f"DDL/DML (CREATE, DROP, INSERT, UPDATE, DELETE, ALTER, ...) is blocked."
            )


def run_candidate_query(con, sql, timeout=None):
    """Execute candidate SQL under the security guardrails and return
    (column_names, rows).

    Enforces:
      - read-only: only SELECT statements are allowed (raises DisallowedStatement)
      - timeout: the query is cancelled after `timeout` seconds (raises QueryTimeout)

    File access is already disabled at the connection level (see load_dataset).
    """
    if timeout is None:
        timeout = DEFAULT_QUERY_TIMEOUT_S

    _assert_read_only(con, sql)

    # Dialect lint: an obvious non-MySQL syntax marker (Postgres/BigQuery-ism)
    # is a candidate mistake, not a policy violation, so it's raised as a
    # plain duckdb.Error (query_error) rather than a GuardrailError (blocked).
    dialect_reason = detect_non_mysql_dialect(sql)
    if dialect_reason:
        raise duckdb.Error(
            f"This looks like non-MySQL syntax ({dialect_reason}). This exercise "
            f"uses standard MySQL syntax — please rewrite your query accordingly."
        )

    # DuckDB has no statement timeout, so run in a worker thread and interrupt
    # it from here if it overruns. The connection is single-use per request, so
    # leaving it in an interrupted state afterward is fine.
    box = {}

    def work():
        try:
            rel = con.execute(sql)
            if rel is None:
                raise NoResultProduced(
                    "Query did not produce a result set. Make sure your query "
                    "includes a SELECT statement that returns rows."
                )
            box["columns"] = [d[0] for d in rel.description] if rel.description else []
            box["rows"] = rel.fetchall()
        except BaseException as e:  # capture DuckDB errors and the interrupt
            box["error"] = e

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        con.interrupt()      # asks DuckDB to abort the running query
        worker.join()        # let the worker unwind before we return
        raise QueryTimeout(f"Query exceeded the {timeout:g}s execution timeout and was cancelled")
    if "error" in box:
        err = box["error"]
        # A permission error here means the query tried to touch the filesystem
        # (external access is disabled) — reclassify as a guardrail block rather
        # than a generic SQL error.
        if isinstance(err, duckdb.PermissionException):
            raise FileAccessBlocked(f"File access is disabled by guardrail: {err}") from err
        raise err
    return box["columns"], box["rows"]


def load_expected(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --------------------------------------------------------------------------
# Grading
# --------------------------------------------------------------------------
def grade_final_report(con, sql, milestone, expected_dir=EXPECTED_DIR, timeout=None):
    columns, rows = run_candidate_query(con, sql, timeout=timeout)
    expected = load_expected(os.path.join(expected_dir, "final_report.csv"))
    return comparator.compare_result(
        expected_rows=expected,
        actual_columns=columns,
        actual_rows=rows,
        key_cols=FINAL_REPORT_KEY,
        graded_cols=MILESTONE_COLUMNS[milestone],
        col_types=FINAL_REPORT_TYPES,
        optional_cols=OPTIONAL_FINAL_COLUMNS,
    )


def grade_intermediate(con, sql, expected_dir=EXPECTED_DIR, timeout=None):
    columns, rows = run_candidate_query(con, sql, timeout=timeout)
    expected = load_expected(os.path.join(expected_dir, "vendor_table4.csv"))
    return comparator.compare_result(
        expected_rows=expected,
        actual_columns=columns,
        actual_rows=rows,
        key_cols=VENDOR_TABLE4_KEY,
        graded_cols=VENDOR_TABLE4_GRADED,
        col_types=VENDOR_TABLE4_TYPES,
    )


# --------------------------------------------------------------------------
# Output formatting
# --------------------------------------------------------------------------
def _fmt_key(key_cols, key):
    return ", ".join(f"{c}={v!r}" for c, v in zip(key_cols, key))


def print_result(res, key_cols, title, hard=True):
    """Render a ComparisonResult. `hard`=False marks it as diagnostic/warning."""
    status = "PASS" if res.passed else ("FAIL" if hard else "MISMATCH")
    banner = "=" * 60
    print(banner)
    print(f"{title}: {status}   (expected {res.n_expected} rows, got {res.n_actual})")
    print(banner)

    if res.missing_columns:
        print(f"  Missing required columns: {', '.join(res.missing_columns)}")
    if res.unexpected_columns:
        print(f"  Unexpected columns (not in expected schema; check name/casing): "
              f"{', '.join(res.unexpected_columns)}")
    if res.duplicate_rows:
        print(f"  Duplicate keys in output ({len(res.duplicate_rows)}):")
        for k in res.duplicate_rows:
            print(f"    - {_fmt_key(key_cols, k)}")
    if res.missing_rows:
        print(f"  Rows expected but missing ({len(res.missing_rows)}):")
        for k in res.missing_rows:
            print(f"    - {_fmt_key(key_cols, k)}")
    if res.extra_rows:
        print(f"  Unexpected extra rows ({len(res.extra_rows)}):")
        for k in res.extra_rows:
            print(f"    - {_fmt_key(key_cols, k)}")
    if res.cell_mismatches:
        print(f"  Value mismatches ({len(res.cell_mismatches)}):")
        for m in res.cell_mismatches:
            print(
                f"    - [{_fmt_key(key_cols, m['key'])}] column '{m['column']}': "
                f"expected {m['expected']!r}, got {m['actual']!r}"
            )

    if res.optional_mismatches:
        print(f"  Informational (optional columns, not graded):")
        for m in res.optional_mismatches:
            print(
                f"    - [{_fmt_key(key_cols, m['key'])}] column '{m['column']}': "
                f"expected {m['expected']!r}, got {m['actual']!r}"
            )
    if res.order_notes:
        print(f"  Note: tie-field values matched as a set but string order differed "
              f"(spec asks for alphabetical):")
        for m in res.order_notes:
            print(
                f"    - [{_fmt_key(key_cols, m['key'])}] column '{m['column']}': "
                f"expected {m['expected']!r}, got {m['actual']!r}"
            )

    if res.passed and not (res.optional_mismatches or res.order_notes or res.unexpected_columns):
        print("  All checked columns match.")
    print()


def print_table(columns, rows, max_rows=100):
    """Minimal tabular printer for the no-grading inspection mode."""
    if not columns:
        print("(no result set)")
        return
    shown = rows[:max_rows]
    str_rows = [["NULL" if v is None else str(v) for v in r] for r in shown]
    widths = [len(c) for c in columns]
    for r in str_rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(cell))

    def line(cells):
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells))

    print(line(columns))
    print("-+-".join("-" * w for w in widths))
    for r in str_rows:
        print(line(r))
    if len(rows) > max_rows:
        print(f"... ({len(rows) - max_rows} more rows not shown)")
    print(f"\n[{len(rows)} row(s), {len(columns)} column(s)]")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _read_sql(sql_arg, file_arg):
    if file_arg:
        with open(file_arg, encoding="utf-8") as f:
            return f.read()
    if sql_arg == "-":
        return sys.stdin.read()
    return sql_arg


def main():
    parser = argparse.ArgumentParser(
        description="Run and grade a candidate SQL query against the vendor dataset."
    )
    parser.add_argument("--sql", help="Candidate SQL for the final report (use '-' for stdin).")
    parser.add_argument("--file", help="Path to a .sql file for the final report.")
    parser.add_argument(
        "--milestone",
        choices=["basic", "intermediate", "advanced"],
        help="Grade the query against this milestone. Omit to just run and print.",
    )
    parser.add_argument("--intermediate-sql", help="Optional SQL producing the vendor_table4 shape (diagnostic).")
    parser.add_argument("--intermediate-file", help="Optional .sql file producing the vendor_table4 shape.")
    parser.add_argument("--expected-dir", default=EXPECTED_DIR, help="Directory of expected CSVs.")
    parser.add_argument("--max-rows", type=int, default=100, help="Max rows to print in inspection mode.")
    args = parser.parse_args()

    con = load_dataset()

    # Inspection mode: no milestone -> just execute and print.
    if not args.milestone:
        sql = _read_sql(args.sql, args.file) if (args.sql or args.file) else f"SELECT * FROM {RAW_TABLE}"
        try:
            columns, rows = run_query(con, sql)
        except duckdb.Error as e:
            print(f"QUERY ERROR: {type(e).__name__}: {e}", file=sys.stderr)
            sys.exit(2)
        print_table(columns, rows, max_rows=args.max_rows)
        return

    # Grading mode.
    if not (args.sql or args.file):
        parser.error("--milestone requires --sql or --file (the candidate's report query).")
    report_sql = _read_sql(args.sql, args.file)

    try:
        final_res = grade_final_report(con, report_sql, args.milestone, args.expected_dir)
    except GuardrailError as e:
        print(f"BLOCKED (final report): {e}", file=sys.stderr)
        sys.exit(3)
    except duckdb.Error as e:
        print(f"QUERY ERROR (final report): {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
    print_result(final_res, FINAL_REPORT_KEY, f"Milestone '{args.milestone}' (final_report)", hard=True)

    inter_res = None
    if args.intermediate_sql or args.intermediate_file:
        inter_sql = _read_sql(args.intermediate_sql, args.intermediate_file)
        try:
            inter_res = grade_intermediate(con, inter_sql, args.expected_dir)
        except GuardrailError as e:
            # Diagnostic is optional: report and continue, don't exit.
            print(f"BLOCKED (intermediate diagnostic): {e}", file=sys.stderr)
            inter_res = None
        except duckdb.Error as e:
            print(f"QUERY ERROR (intermediate diagnostic): {type(e).__name__}: {e}", file=sys.stderr)
            inter_res = None
        else:
            print_result(inter_res, VENDOR_TABLE4_KEY, "Intermediate diagnostic (vendor_table4)", hard=False)

    # Overall verdict: only the final-report milestone is a hard pass/fail.
    if final_res.passed:
        if inter_res is not None and not inter_res.passed:
            print("OVERALL: PASS (with WARNING) — milestone columns correct, but the "
                  "intermediate cleaning/dedup output does not match vendor_table4. "
                  "The final numbers may be right for the wrong reasons; review the diagnostic above.")
        else:
            print(f"OVERALL: PASS — milestone '{args.milestone}' satisfied.")
        sys.exit(0)
    else:
        print(f"OVERALL: FAIL — milestone '{args.milestone}' not satisfied (see details above).")
        sys.exit(1)


if __name__ == "__main__":
    main()
