"""Download the ICICI Breeze security master and resolve our watchlist.

Looks each asset up IN the master (codes are never assumed), prints a table,
and saves the resolved table to three files in the project root:
    instruments_resolved.csv
    instruments_resolved.json   (a dict keyed by asset_name)
    instruments_resolved.xlsx   (bold + frozen header)
All three carry the same columns:
    asset_name, stock_code, exchange_code, company_name, series, status
and include every asset we looked up, with Nifty Energy / Nifty FMCG marked
not_found (they have no spot-index row in the NSE cash master).

These output files contain only public instrument codes -- no secrets -- so
they are intentionally NOT gitignored.

The security master is a public file, so this script needs no credentials.
(The other scripts read credentials from .env.)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

# This script lives in config/ but depends on the shared helpers in src/, so add
# src/ to the import path (anchored to the project root, not the CWD).
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))

from breeze_utils import find_equity, find_index, load_security_master

# Each target: friendly name + how to find it in the master.
#   index  -> matched by company-name substring within the index series ('0')
#   equity -> matched by exchange trading symbol within the EQ series
INDEX_TARGETS = [
    ("Nifty 50", "NIFTY 50"),
    ("Bank Nifty", "NIFTY BANK"),
    ("FinNifty", "NIFTY FINANCIAL"),
    ("Nifty Midcap Select", "NIFTY MIDCAP SELECT"),
    ("India VIX", "INDIA VIX"),
    ("Nifty IT", "NIFTY IT"),
]

EQUITY_TARGETS = [
    ("Reliance", "RELIANCE"),
    ("HDFC Bank", "HDFCBANK"),
    ("Infosys", "INFY"),
    ("TCS", "TCS"),
    ("SBI", "SBIN"),
    ("ICICI Bank", "ICICIBANK"),
]

# Indices we still want a row for even though they are not in the NSE cash
# master -- emitted last, marked not_found.
EXTRA_INDEX_TARGETS = [
    ("Nifty Energy", "NIFTY ENERGY"),
    ("Nifty FMCG", "NIFTY FMCG"),
]

EXCHANGE = "NSE"  # all of these resolve from the NSE cash master

COLUMNS = ["asset_name", "stock_code", "exchange_code", "company_name", "series", "status"]

OUT_DIR = _ROOT / "config"   # reference files live alongside this script
CSV_PATH = OUT_DIR / "instruments_resolved.csv"
JSON_PATH = OUT_DIR / "instruments_resolved.json"
XLSX_PATH = OUT_DIR / "instruments_resolved.xlsx"


def resolve_all(df) -> list[dict]:
    """Build a uniform record per asset, found or not."""
    records: list[dict] = []

    def index_record(name, needle):
        m = find_index(df, needle)
        if m:
            return dict(asset_name=name, stock_code=m.short_name,
                        exchange_code=m.exchange_code, company_name=m.company_name,
                        series="index", status="found")
        return dict(asset_name=name, stock_code="", exchange_code="",
                    company_name="", series="index", status="not_found")

    for name, needle in INDEX_TARGETS:
        records.append(index_record(name, needle))

    for name, symbol in EQUITY_TARGETS:
        m = find_equity(df, symbol)
        if m:
            records.append(dict(asset_name=name, stock_code=m.short_name,
                                exchange_code=m.exchange_code,
                                company_name=m.company_name,
                                series="EQ", status="found"))
        else:
            records.append(dict(asset_name=name, stock_code="", exchange_code="",
                                company_name="", series="EQ", status="not_found"))

    for name, needle in EXTRA_INDEX_TARGETS:
        records.append(index_record(name, needle))

    return records


def print_table(records: list[dict]) -> None:
    widths = {c: max(len(c), *(len(str(r[c])) for r in records)) for c in COLUMNS}
    header = "  ".join(f"{c:<{widths[c]}}" for c in COLUMNS)
    print(header)
    print("-" * len(header))
    for r in records:
        print("  ".join(f"{str(r[c]):<{widths[c]}}" for c in COLUMNS))


def save_csv(df: pd.DataFrame) -> None:
    df.to_csv(CSV_PATH, index=False)


def save_json(records: list[dict]) -> None:
    # dict keyed by asset_name; value holds the remaining columns.
    keyed = {
        r["asset_name"]: {c: r[c] for c in COLUMNS if c != "asset_name"}
        for r in records
    }
    with open(JSON_PATH, "w") as f:
        json.dump(keyed, f, indent=2)


def save_xlsx(records: list[dict]) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "instruments"
    ws.append(COLUMNS)
    for r in records:
        ws.append([r[c] for c in COLUMNS])

    # Bold the header row and freeze it.
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"

    # Reasonable column widths for readability.
    for i, col in enumerate(COLUMNS, start=1):
        longest = max(len(col), *(len(str(r[col])) for r in records))
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = longest + 2

    wb.save(XLSX_PATH)


def main() -> None:
    print("Downloading ICICI security master (NSE)...")
    df_master = load_security_master("nse")
    print(f"Loaded {len(df_master):,} NSE instruments.\n")

    records = resolve_all(df_master)
    print_table(records)

    found = sum(r["status"] == "found" for r in records)
    print(f"\n{found}/{len(records)} resolved; "
          f"{len(records) - found} not_found.")

    out_df = pd.DataFrame(records, columns=COLUMNS)
    save_csv(out_df)
    save_json(records)
    save_xlsx(records)

    print("\nSaved:")
    for path in (CSV_PATH, JSON_PATH, XLSX_PATH):
        print(f"  {path}")


if __name__ == "__main__":
    main()
