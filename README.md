# PulsePoint SQL Execution & Grading Service

Local tool that executes a candidate's SQL against a fixed vendor dataset in
DuckDB and grades the result against expected output for a milestone. Built for
technical-interview screening. DuckDB is used for **local validation only** — a
production version may support multiple engines (e.g. MySQL, BigQuery).

## Setup

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install duckdb openpyxl
./.venv/bin/python extract_data.py   # (re)build CSVs from data/Data.xlsx
```

`extract_data.py` converts `data/Data.xlsx` into:

| File | Meaning |
|------|---------|
| `data/vendor_table3_raw.csv` | Raw vendor input (18 rows) — loaded as table `vendor_table3_raw` |
| `expected/vendor_table4.csv` | Expected intermediate cleaned/deduped sessions (36 rows) |
| `expected/final_report.csv`  | Expected per-user final report (3 users) |

## Usage

**Inspect** (no grading — runs a query and prints the result):

```bash
./.venv/bin/python run_query.py
./.venv/bin/python run_query.py --sql "SELECT count(*) FROM vendor_table3_raw"
```

**Grade a milestone** (`basic` | `intermediate` | `advanced`):

```bash
./.venv/bin/python run_query.py --milestone advanced --file candidate_report.sql
./.venv/bin/python run_query.py --milestone basic --sql "SELECT ...;"
cat candidate.sql | ./.venv/bin/python run_query.py --milestone basic --sql -
```

**Optional intermediate diagnostic** — also check the candidate's cleaning/dedup
output against `vendor_table4` (a warning, never a hard failure):

```bash
./.venv/bin/python run_query.py --milestone intermediate \
    --file candidate_report.sql --intermediate-file candidate_clean.sql
```

Exit codes: `0` pass, `1` fail, `2` query error.

## HTTP API (local)

`app.py` is a FastAPI wrapper that reuses `grade_final_report()` /
`grade_intermediate()` directly. Each request builds a fresh in-memory DuckDB
(full isolation of candidate SQL).

```bash
./.venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 --reload
```

`POST /grade`

```json
{
  "milestone": "basic | intermediate | advanced",
  "sql": "<candidate final-report SQL>",
  "intermediate_sql": "<optional; runs the vendor_table4 diagnostic>"
}
```

Response (always HTTP 200 unless the request body itself is invalid → 422):

```json
{
  "overall": "pass | fail | pass_with_warning | query_error",
  "final_report": { "passed": true, "cell_mismatches": [ ... ], "...": "..." },
  "intermediate_diagnostic": { "passed": false, "error": null, "...": "..." },
  "error": null
}
```

- `overall` is driven by the **final report** only. `query_error` means the
  final-report SQL failed to execute (`final_report` is then `null`).
- A broken *optional* `intermediate_sql` does **not** produce `query_error`; its
  message lands in `intermediate_diagnostic.error`, and `overall` becomes
  `pass_with_warning` if the final report passed.
- `pass_with_warning` = final columns correct, but the intermediate diagnostic
  mismatched or failed to run (final numbers may be right for the wrong reasons).

## Grading rules

All milestones grade against `final_report.csv`, keyed on `user_id`, requiring
progressively more columns:

- **basic**: `num_days_active`, `first_seen_date`, `last_seen_date`
- **intermediate**: basic + `total_sessions`, `distinct_devices`
- **advanced**: intermediate + `max_device`, `max_device_sessions`,
  `top_transition`, `device_switches`, `multi_device_days`,
  `longest_same_device_streak`

Comparison is **semantic**, not string-based:

- Column names must match the expected names **exactly (case-sensitive)** — the
  candidate is responsible for aliasing. Names are never auto-mapped: a required
  column produced under the wrong name/casing fails as a *missing column*, and
  the offending name is also reported as an *unexpected column*.
- Rows are aligned by key, order-independent.
- Ints coerce numerically (`17 == 17.0 == "17"`); dates normalize to `YYYY-MM-DD`.
- Tie fields (`max_device`, `top_transition`) compare as **sets** split on `|`;
  a set match with different ordering passes but emits an informational note
  (the spec asks for alphabetical order).
- `top_transition_count` is **informational only** — reported but never fails a
  candidate (not one of the 11 official columns).
- The `--intermediate-*` diagnostic is keyed on
  `user_id + day + session_idx_in_day` and only ever produces a **warning**.

## ⚠️ Known security gap — MUST fix before any untrusted input (e.g. Dify)

The API executes candidate SQL **unrestricted**. This is acceptable *only*
because it currently runs locally with a trusted single operator. Before this
endpoint is reachable by any untrusted input — explicitly including wiring it
into Dify — the following are **hard requirements**, not nice-to-haves:

1. **Disable DuckDB file access** — a candidate can otherwise
   `read_csv('expected/final_report.csv')` to copy the answer key, or read other
   files on disk. (e.g. `SET enable_external_access=false;` and/or a locked-down
   filesystem, so `read_csv`/`read_parquet`/`glob` cannot reach `expected/`.)
2. **Execution timeout** — bound runtime so a pathological query can't hang the
   service.
3. **Read-only enforcement** — no `CREATE`/`DROP`/`INSERT` reaching real files.
   The fresh-per-request in-memory DB already contains blast radius, but make it
   explicit.

Until these land, do not expose the port beyond localhost or feed it SQL from
anyone but the operator.

## Files

- `run_query.py` — data loading, execution, CLI, grading orchestration, schema config
- `comparator.py` — pure semantic comparison engine (no DuckDB dependency)
- `app.py` — FastAPI local grading API (`POST /grade`)
- `extract_data.py` — one-time xlsx → CSV extractor
- `test_grading.py` — regression tests (`./.venv/bin/python test_grading.py`)
