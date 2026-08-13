"""Regression tests for run_query.detect_non_mysql_dialect() — the lightweight
lint that flags obviously non-MySQL SQL syntax (Postgres/BigQuery-isms) as a
query_error, not a guardrail block.

The most important section here is the last one: every reference-solution
query this repo actually uses for grading is run through the lint and must
NOT be flagged. A false positive there would break grading for a legitimate
candidate, which is worse than missing an obvious dialect mistake.

Run:  ./.venv/bin/python test_mysql_dialect_lint.py
"""
import sys

import duckdb

import run_query as engine

results = []


def check(name, cond):
    results.append(bool(cond))
    print(f"  [{'ok ' if cond else 'BAD'}] {name}")


# =========================================================================
# True positives — one high-confidence marker each.
# =========================================================================
print("True positives (must be flagged):")

reason = engine.detect_non_mysql_dialect("SELECT amount::numeric FROM transactions")
check("PostgreSQL `::type` cast is flagged", reason is not None)

reason = engine.detect_non_mysql_dialect("SELECT * FROM user_profiles WHERE tags ILIKE '%sql%'")
check("PostgreSQL ILIKE is flagged", reason is not None)

reason = engine.detect_non_mysql_dialect("INSERT INTO t (x) VALUES (1) RETURNING id")
check("PostgreSQL RETURNING clause is flagged", reason is not None)

reason = engine.detect_non_mysql_dialect(
    "SELECT * FROM `my-project.usercbakliwal.vendor_table3`"
)
check("BigQuery triple-dot backtick table ref is flagged", reason is not None)

reason = engine.detect_non_mysql_dialect("SELECT SAFE_DIVIDE(numerator, denominator) FROM t")
check("BigQuery-only SAFE_DIVIDE() is flagged", reason is not None)


# =========================================================================
# True negatives — ordinary/ambiguous SQL must NOT be flagged.
# =========================================================================
print("\nTrue negatives (must NOT be flagged):")

reason = engine.detect_non_mysql_dialect(
    "SELECT u.user_id, COUNT(*) AS n FROM vendor_table3_raw u "
    "JOIN user_signups s ON s.email = u.user_id "
    "WHERE u.is_internal = 0 GROUP BY u.user_id LIMIT 10 OFFSET 5"
)
check("normal SELECT/JOIN/GROUP BY/LIMIT/OFFSET query is not flagged", reason is None)

reason = engine.detect_non_mysql_dialect(
    "SELECT `user_id`, `device` FROM `vendor_table3_raw` LIMIT 5"
)
check("ordinary single-identifier backtick quoting is not flagged", reason is None)

reason = engine.detect_non_mysql_dialect(
    "SELECT EXTRACT(YEAR FROM business_date) AS yr FROM vendor_table3_raw"
)
check("EXTRACT(... FROM ...) is not flagged", reason is None)

# Noise-stripping: a dialect keyword inside a string literal or comment is
# candidate DATA/commentary, not candidate SQL syntax, and must not trigger.
reason = engine.detect_non_mysql_dialect(
    "SELECT 'a::b' AS x, 'this text mentions ILIKE and RETURNING' AS y FROM t"
)
check("dialect keywords inside a string literal are not flagged", reason is None)

reason = engine.detect_non_mysql_dialect(
    "SELECT 1 AS n -- old postgres draft used ::int and ILIKE here, since removed\n"
    "FROM vendor_table3_raw"
)
check("dialect keywords inside a comment are not flagged", reason is None)


# =========================================================================
# Wiring: run_candidate_query() must raise a plain duckdb.Error (query_error
# shape), never a GuardrailError (blocked), for a dialect-flagged query — and
# must leave a normal correct query completely unaffected.
# =========================================================================
print("\nWiring into run_candidate_query():")

con = engine.load_dataset()

raised = None
try:
    engine.run_candidate_query(con, "SELECT amount::numeric FROM transactions")
except Exception as e:
    raised = e
check("dialect-flagged query raises an exception", raised is not None)
check("...and it is a plain duckdb.Error", isinstance(raised, duckdb.Error))
check("...and NOT a GuardrailError (must not be classified as blocked)",
      not isinstance(raised, engine.GuardrailError))
check("...with the candidate-facing rewrite message",
      raised is not None and "standard MySQL syntax" in str(raised))

CORRECT_BASIC = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id"
)
con2 = engine.load_dataset()
cols, rows = engine.run_candidate_query(con2, CORRECT_BASIC)
check("a normal correct query still executes fine through run_candidate_query",
      bool(cols) and len(rows) > 0)


# =========================================================================
# Regression — every reference-solution query this repo actually uses for
# grading must NOT be flagged. THE MOST IMPORTANT CHECK: a false positive
# here would break grading for a legitimate candidate.
# =========================================================================
print("\nRegression — reference-solution queries must never be flagged:")

# The "correct answer" basic-milestone query, as defined independently in
# each of the three existing test/regression files that use it.
REF_BASIC_SECURITY = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id"
)
REF_BASIC_NO_RESULT = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE NOT is_internal GROUP BY user_id"
)
REF_BASIC_CONCURRENCY = (
    "SELECT user_id, count(DISTINCT day) AS num_days_active, "
    "min(day) AS first_seen_date, max(day) AS last_seen_date "
    "FROM vendor_table3_raw WHERE is_internal = false GROUP BY user_id"
)

# The full real MySQL reference solution for this exercise (MYSQL Code.txt),
# adapted to the plain SELECT shape a candidate would actually submit:
#
# Part A: the intermediate cleaning/dedup diagnostic (vendor_table4 shape).
REF_MYSQL_INTERMEDIATE = """
WITH base AS (
  SELECT
      business_date,
      user_id,
      vendor_batch_id,
      ingestion_ts,
      region,
      app_version,
      REGEXP_REPLACE(
        REGEXP_REPLACE(
          TRIM(BOTH '|' FROM COALESCE(device,'')),
          '\\\\s*\\\\|\\\\s*', '|'
        ),
        '\\\\|{2,}', '|'
      )                                       AS device_clean
  FROM vendor_table3_raw
  WHERE is_internal = 0
),
exploded AS (
  SELECT
      b.business_date,
      b.user_id,
      b.vendor_batch_id,
      b.ingestion_ts,
      b.region,
      b.app_version,
      LOWER(TRIM(j.token))                    AS device_token,
      j.pos                                   AS pos_in_row
  FROM base b
  JOIN JSON_TABLE(
        CONCAT('["', REPLACE(REPLACE(b.device_clean,'"','\\\\"'),'|','","'), '"]'),
        '$[*]' COLUMNS (
           pos  FOR ORDINALITY,
           token TEXT PATH '$'
        )
  ) AS j
  WHERE NULLIF(TRIM(j.token),'') IS NOT NULL
    AND LOWER(TRIM(j.token)) NOT IN ('unknown','na','null')
),
ord AS (
  SELECT
      e.*,
      ROW_NUMBER() OVER (
        PARTITION BY e.user_id, e.business_date
        ORDER BY (e.ingestion_ts IS NULL), e.ingestion_ts, e.vendor_batch_id, e.pos_in_row
      ) AS seq_in_day
  FROM exploded e
),
dedup AS (
  SELECT
      o.*,
      LAG(o.device_token) OVER (
        PARTITION BY o.user_id, o.business_date
        ORDER BY o.seq_in_day
      ) AS prev_token
  FROM ord o
),
kept AS (
  SELECT *
  FROM dedup
  WHERE prev_token IS NULL OR prev_token <> device_token
),
normalized AS (
  SELECT
      business_date,
      user_id,
      ROW_NUMBER() OVER (
        PARTITION BY user_id, business_date
        ORDER BY (ingestion_ts IS NULL), ingestion_ts, vendor_batch_id, seq_in_day
      )                             AS session_idx_in_day,
      device_token                  AS device,
      vendor_batch_id,
      ingestion_ts,
      region,
      app_version
  FROM kept
)
SELECT * FROM normalized
ORDER BY user_id, business_date, session_idx_in_day;
"""

# Part B: the full advanced-milestone user summary report.
REF_MYSQL_ADVANCED = """
WITH per_day AS (
  SELECT user_id, business_date,
         COUNT(*)                       AS sessions_in_day,
         COUNT(DISTINCT device)         AS day_distinct_devices
  FROM clean_sessions
  GROUP BY user_id, business_date
),
timeline AS (
  SELECT
      c.*,
      ROW_NUMBER() OVER (
        PARTITION BY user_id
        ORDER BY business_date, session_idx_in_day
      ) AS global_idx,
      LAG(device) OVER (
        PARTITION BY user_id
        ORDER BY business_date, session_idx_in_day
      ) AS prev_device
  FROM clean_sessions c
),
transitions AS (
  SELECT
      t.*,
      CASE WHEN t.prev_device IS NOT NULL AND t.prev_device <> t.device THEN 1 ELSE 0 END AS is_switch,
      CASE WHEN t.prev_device IS NOT NULL THEN CONCAT(t.prev_device,'→',t.device) END       AS transition
  FROM timeline t
),
device_counts AS (
  SELECT user_id, device, COUNT(*) AS cnt
  FROM clean_sessions
  GROUP BY user_id, device
),
device_ranks AS (
  SELECT
      user_id, device, cnt,
      DENSE_RANK() OVER (PARTITION BY user_id ORDER BY cnt DESC) AS rnk
  FROM device_counts
),
top_device AS (
  SELECT
      user_id,
      GROUP_CONCAT(device ORDER BY device SEPARATOR '|') AS max_device,
      MAX(cnt)                                           AS max_device_sessions
  FROM device_ranks
  WHERE rnk = 1
  GROUP BY user_id
),
trans_counts AS (
  SELECT user_id, transition, COUNT(*) AS cnt
  FROM transitions
  WHERE transition IS NOT NULL
  GROUP BY user_id, transition
),
trans_ranks AS (
  SELECT
      user_id, transition, cnt,
      DENSE_RANK() OVER (PARTITION BY user_id ORDER BY cnt DESC) AS rnk
  FROM trans_counts
),
top_transition AS (
  SELECT
      user_id,
      GROUP_CONCAT(transition ORDER BY transition SEPARATOR '|') AS top_transition,
      MAX(cnt)                                                   AS top_transition_count
  FROM trans_ranks
  WHERE rnk = 1
  GROUP BY user_id
),
streak_groups AS (
  SELECT
      user_id, device,
      SUM(CASE WHEN prev_device IS NULL OR prev_device <> device THEN 1 ELSE 0 END)
          OVER (PARTITION BY user_id ORDER BY business_date, session_idx_in_day) AS grp
  FROM transitions
),
streak_lengths AS (
  SELECT user_id, device, grp, COUNT(*) AS streak_len
  FROM streak_groups
  GROUP BY user_id, device, grp
),
longest_streak AS (
  SELECT user_id, MAX(streak_len) AS longest_same_device_streak
  FROM streak_lengths
  GROUP BY user_id
),
user_span AS (
  SELECT user_id,
         MIN(business_date) AS first_seen_date,
         MAX(business_date) AS last_seen_date
  FROM clean_sessions
  GROUP BY user_id
),
user_totals AS (
  SELECT user_id,
         COUNT(DISTINCT business_date)      AS num_days_active,
         COUNT(*)                           AS total_sessions,
         COUNT(DISTINCT device)             AS distinct_devices
  FROM clean_sessions
  GROUP BY user_id
),
multi_device_days AS (
  SELECT user_id,
         SUM(CASE WHEN day_distinct_devices > 1 THEN 1 ELSE 0 END) AS multi_device_days
  FROM per_day
  GROUP BY user_id
)
SELECT
  u.user_id,
  u.num_days_active,
  u.total_sessions,
  td.max_device,
  td.max_device_sessions,
  COALESCE(tt.top_transition, '')              AS top_transition,
  COALESCE(tt.top_transition_count, 0)         AS top_transition_count,
  COALESCE(sw.device_switches, 0)              AS device_switches,
  u.distinct_devices,
  md.multi_device_days,
  ls.longest_same_device_streak,
  sp.first_seen_date,
  sp.last_seen_date
FROM user_totals u
JOIN top_device td         ON td.user_id = u.user_id
LEFT JOIN top_transition tt ON tt.user_id = u.user_id
LEFT JOIN (
  SELECT user_id, SUM(is_switch) AS device_switches
  FROM transitions
  GROUP BY user_id
) sw ON sw.user_id = u.user_id
LEFT JOIN multi_device_days md  ON md.user_id = u.user_id
LEFT JOIN longest_streak ls      ON ls.user_id = u.user_id
LEFT JOIN user_span sp           ON sp.user_id = u.user_id
ORDER BY u.user_id;
"""

REFERENCE_SOLUTIONS = {
    "CORRECT_BASIC (test_security.py)": REF_BASIC_SECURITY,
    "CORRECT_BASIC (test_no_result_produced.py)": REF_BASIC_NO_RESULT,
    "CORRECT_BASIC (tests/concurrency_test.py)": REF_BASIC_CONCURRENCY,
    "MYSQL Code.txt — Part A (intermediate/vendor_table4)": REF_MYSQL_INTERMEDIATE,
    "MYSQL Code.txt — Part B (advanced report)": REF_MYSQL_ADVANCED,
}

for name, sql in REFERENCE_SOLUTIONS.items():
    reason = engine.detect_non_mysql_dialect(sql)
    check(f"reference solution not flagged: {name}", reason is None)
    if reason is not None:
        print(f"        -> FALSE POSITIVE reason: {reason}")


print("\n" + ("ALL PASSED" if all(results) else "FAILURES PRESENT"))
sys.exit(0 if all(results) else 1)
