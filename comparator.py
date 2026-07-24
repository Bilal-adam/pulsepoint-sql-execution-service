"""Semantic, type-aware comparison of a candidate query result against an
expected result set. Pure Python: no DuckDB dependency, so it is easy to test.

The engine aligns rows by a key (order-independent), compares only the columns
requested, and coerces values by declared type so that e.g. 17 == 17.0 == "17"
and 2021-01-01 == a datetime at midnight. Multi-value "tie" fields joined with
'|' (max_device, top_transition) are compared as sets.
"""
import datetime as dt


# --------------------------------------------------------------------------
# Value normalizers, one per declared column type.
# Each returns a canonical, comparable Python value (or None for empty).
# --------------------------------------------------------------------------
def _is_empty(v):
    return v is None or (isinstance(v, str) and v.strip() == "")


def norm_int(v):
    if _is_empty(v):
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else v
    f = float(str(v).strip())
    return int(f) if f.is_integer() else f


def norm_date(v):
    """Canonical 'YYYY-MM-DD' (date part only)."""
    if _is_empty(v):
        return None
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    s = str(v).strip().replace("T", " ")
    return s.split(" ")[0]


def norm_datetime(v):
    """Canonical 'YYYY-MM-DD HH:MM:SS'."""
    if _is_empty(v):
        return None
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, dt.date):
        return v.strftime("%Y-%m-%d 00:00:00")
    s = str(v).strip().replace("T", " ")
    # Drop fractional seconds if present, pad a bare date to midnight.
    s = s.split(".")[0]
    if len(s) == 10:  # date only
        s += " 00:00:00"
    return s


def norm_str(v):
    if _is_empty(v):
        return None
    return str(v).strip()


def _pipe_parts(v):
    if _is_empty(v):
        return []
    return [p.strip() for p in str(v).split("|") if p.strip() != ""]


def norm_pipeset(v):
    """Order-independent: split on '|', drop blanks, return a sorted tuple."""
    if _is_empty(v):
        return None
    return tuple(sorted(_pipe_parts(v)))


NORMALIZERS = {
    "int": norm_int,
    "date": norm_date,
    "datetime": norm_datetime,
    "str": norm_str,
    "pipeset": norm_pipeset,
}


def _col_key(name):
    """Column-name key for matching. Case-SENSITIVE: exact column names are part
    of the graded deliverable, so we strip surrounding whitespace only and do not
    fold case. A candidate must alias to the exact expected name."""
    return str(name).strip()


def display_value(raw, ctype):
    """Canonical, human-readable rendering of a value for diff output, so that
    expected and actual are shown in the same form regardless of source type."""
    norm = NORMALIZERS[ctype](raw)
    if norm is None:
        return "NULL"
    if ctype == "pipeset":
        return "|".join(norm)
    return str(norm)


class ComparisonResult:
    """Structured outcome of one comparison."""

    def __init__(self):
        self.missing_columns = []      # required/key columns absent from candidate output
        self.unexpected_columns = []   # candidate columns not in the expected schema (info only)
        self.missing_rows = []         # keys present in expected, absent in candidate
        self.extra_rows = []           # keys present in candidate, absent in expected
        self.duplicate_rows = []       # keys appearing more than once in candidate output
        self.cell_mismatches = []      # graded-column value mismatches (cause failure)
        self.optional_mismatches = []  # informational-only column mismatches
        self.order_notes = []          # pipeset matched as a set but string order differed
        self.n_expected = 0
        self.n_actual = 0

    @property
    def passed(self):
        return not (
            self.missing_columns
            or self.missing_rows
            or self.extra_rows
            or self.duplicate_rows
            or self.cell_mismatches
        )


def compare_result(
    expected_rows,
    actual_columns,
    actual_rows,
    key_cols,
    graded_cols,
    col_types,
    optional_cols=(),
):
    """Compare a candidate result set against expected rows.

    expected_rows : list[dict]  column name -> raw string (e.g. from csv.DictReader)
    actual_columns: list[str]   column names from the executed query
    actual_rows   : list[tuple] rows from the executed query
    key_cols      : list[str]   columns used to align rows (order-independent)
    graded_cols   : list[str]   columns whose values must match to pass
    col_types     : dict        column name -> type key in NORMALIZERS
    optional_cols : iterable    columns compared for info only (never fail)
    """
    res = ComparisonResult()
    res.n_expected = len(expected_rows)
    res.n_actual = len(actual_rows)

    # Map candidate columns by exact (case-sensitive) name; first occurrence wins.
    name_to_idx = {}
    for i, c in enumerate(actual_columns):
        name_to_idx.setdefault(_col_key(c), i)

    def actual_get(row, name):
        idx = name_to_idx.get(_col_key(name))
        return row[idx] if idx is not None else None

    # Columns the candidate produced that are not part of the expected schema
    # (e.g. a misspelled or wrongly-cased expected column). Informational: it
    # explains a corresponding missing_columns entry without itself failing.
    known = {_col_key(c) for c in col_types}
    res.unexpected_columns = [c for c in actual_columns if _col_key(c) not in known]

    # Required columns (keys + graded) must be present to proceed meaningfully.
    required = list(key_cols) + list(graded_cols)
    res.missing_columns = [c for c in required if _col_key(c) not in name_to_idx]
    if any(_col_key(k) not in name_to_idx for k in key_cols):
        # Cannot align rows without the key columns; return early.
        return res

    def make_key(get_value):
        return tuple(NORMALIZERS[col_types[k]](get_value(k)) for k in key_cols)

    # Index expected rows by key.
    expected_index = {}
    for row in expected_rows:
        k = make_key(lambda c, r=row: r.get(c))
        expected_index[k] = row

    # Index candidate rows by key, tracking duplicates.
    actual_index = {}
    seen = set()
    for row in actual_rows:
        k = make_key(lambda c, r=row: actual_get(r, c))
        if k in seen and k not in res.duplicate_rows:
            res.duplicate_rows.append(k)
        seen.add(k)
        actual_index[k] = row

    expected_keys = set(expected_index)
    actual_keys = set(actual_index)
    res.missing_rows = sorted(expected_keys - actual_keys, key=lambda t: [str(x) for x in t])
    res.extra_rows = sorted(actual_keys - expected_keys, key=lambda t: [str(x) for x in t])

    # Only compare columns actually present in the candidate output.
    gradeable = [c for c in graded_cols if _col_key(c) in name_to_idx]
    optionals = [c for c in optional_cols if _col_key(c) in name_to_idx]

    for k in sorted(expected_keys & actual_keys, key=lambda t: [str(x) for x in t]):
        exp_row = expected_index[k]
        act_row = actual_index[k]
        for col in gradeable + optionals:
            ctype = col_types[col]
            norm = NORMALIZERS[ctype]
            exp_raw = exp_row.get(col)
            act_raw = actual_get(act_row, col)
            exp_val = norm(exp_raw)
            act_val = norm(act_raw)
            entry = {
                "key": k,
                "column": col,
                "expected": display_value(exp_raw, ctype),
                "actual": display_value(act_raw, ctype),
            }
            if exp_val != act_val:
                if col in optionals:
                    res.optional_mismatches.append(entry)
                else:
                    res.cell_mismatches.append(entry)
            elif ctype == "pipeset":
                # Values match as a set; note if raw string order still differs.
                if str(exp_raw).strip() != str(act_raw).strip():
                    res.order_notes.append({
                        "key": k,
                        "column": col,
                        "expected": str(exp_raw).strip(),
                        "actual": str(act_raw).strip(),
                    })

    return res
