"""Combine the daily Parquet files into one Excel workbook for visual review.

Reads each found asset's daily file (data/raw/daily/{stock_code}.parquet) and
writes it to its own sheet in daily_data_review.xlsx, named by the asset's
friendly name, in the same order as instruments_resolved.json. Each sheet holds
the full daily series (datetime, open, high, low, close, volume) with a bold,
frozen header row.

DAILY ONLY -- the 1-minute files are far too large for Excel; do not use this
for them.

Note: the stored datetimes are IST tz-aware; Excel cannot hold a timezone, so
the tz is dropped on write (the IST wall-clock values are preserved as-is).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
from openpyxl.styles import Font

# Anchored to the project root (parent of src/) so paths resolve from anywhere.
ROOT = Path(__file__).resolve().parent.parent
DAILY_DIR = ROOT / "data" / "raw" / "daily"
INSTRUMENTS_JSON = ROOT / "config" / "instruments_resolved.json"
OUT_PATH = ROOT / "reports" / "daily_data_review.xlsx"

COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]
_INVALID_SHEET = re.compile(r"[:\\/?*\[\]]")


def sheet_name(name: str) -> str:
    """Excel sheet names: no : \\ / ? * [ ], max 31 chars."""
    return _INVALID_SHEET.sub(" ", name)[:31]


def main() -> None:
    if not INSTRUMENTS_JSON.exists():
        raise SystemExit(f"{INSTRUMENTS_JSON} not found -- run instruments.py first.")
    instruments = json.load(open(INSTRUMENTS_JSON))

    # Found assets, in JSON order: (friendly_name, stock_code).
    assets = [(name, info["stock_code"])
              for name, info in instruments.items()
              if info.get("status") == "found" and info.get("stock_code")]

    written = []   # (sheet, rows)
    missing = []   # friendly names with no daily file

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(OUT_PATH, engine="openpyxl") as writer:
        for name, code in assets:
            path = DAILY_DIR / f"{code}.parquet"   # final per-asset file only
            if not path.exists():
                missing.append(name)
                continue

            df = pd.read_parquet(path)[COLUMNS].copy()
            # Excel can't store tz-aware datetimes -> drop tz, keep IST wall-clock.
            df["datetime"] = df["datetime"].dt.tz_localize(None)

            sname = sheet_name(name)
            df.to_excel(writer, sheet_name=sname, index=False)

            ws = writer.sheets[sname]
            for cell in ws[1]:
                cell.font = Font(bold=True)
            ws.freeze_panes = "A2"
            ws.column_dimensions["A"].width = 20  # datetime is widest

            written.append((sname, len(df)))

        if not written:
            raise SystemExit(f"No daily Parquet files found in {DAILY_DIR}.")

    print(f"Wrote {len(written)} sheets to {OUT_PATH}\n")
    print(f"{'sheet':<22} rows")
    print("-" * 30)
    for sname, rows in written:
        print(f"{sname:<22} {rows:>6,}")
    if missing:
        print(f"\nNo daily file for: {', '.join(missing)}")


if __name__ == "__main__":
    main()
