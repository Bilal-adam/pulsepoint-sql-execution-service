"""One-time utility: extract the three sheets of data/Data.xlsx into CSV files.

Produces:
  data/vendor_table3_raw.csv   <- sheet "vendor_table3"  (raw input)
  expected/vendor_table4.csv   <- sheet "vendor_table4"  (intermediate)
  expected/final_report.csv    <- sheet "Final Report"   (final output)

Run once (or whenever Data.xlsx changes):
    ./.venv/bin/python extract_data.py
"""
import csv
import datetime as dt
import os

import openpyxl

XLSX = "data/Data.xlsx"
OUTPUTS = {
    "vendor_table3": "data/vendor_table3_raw.csv",
    "vendor_table4": "expected/vendor_table4.csv",
    "Final Report": "expected/final_report.csv",
}


def fmt(value):
    """Render a cell value as a CSV-friendly string.

    - datetime at midnight -> 'YYYY-MM-DD' (these are DATE columns)
    - datetime with a time -> 'YYYY-MM-DD HH:MM:SS'
    - bool                 -> 'true' / 'false' (DuckDB-parseable)
    - None                 -> '' (becomes NULL on load)
    - everything else       -> str()
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dt.datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, dt.date):
        return value.strftime("%Y-%m-%d")
    return str(value)


def is_blank_row(row):
    return all(c is None or (isinstance(c, str) and c.strip() == "") for c in row)


def main():
    wb = openpyxl.load_workbook(XLSX, data_only=True)
    for sheet_name, out_path in OUTPUTS.items():
        ws = wb[sheet_name]
        rows = list(ws.iter_rows(values_only=True))
        header = list(rows[0])
        data_rows = [r for r in rows[1:] if not is_blank_row(r)]

        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            for r in data_rows:
                writer.writerow([fmt(c) for c in r])

        print(f"{sheet_name!r:>16}  ->  {out_path}   ({len(data_rows)} data rows, {len(header)} cols)")


if __name__ == "__main__":
    main()
