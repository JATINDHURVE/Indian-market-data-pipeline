"""Depth probe: earliest available 1minute and 1day data per asset.

Reads every found asset from instruments_resolved.json and, for each, finds the
earliest available date at 1minute and 1day. This is ONLY a depth probe -- it
never pulls full history. To keep call counts low it binary-searches over months
(from FLOOR_YEAR) for the first month that has data, which relies on the fact
that once data begins it is available for every later period.

Probe windows:
  1day    -> whole month (start day 1, ~28 days) -> 1 request, exact first
             daily bar of the start month.
  1minute -> short mid-month window (day 11, 4 days) during the search to stay
             cheap, then a day-1 refinement of the start month for precision.

Results are saved to depth_summary.csv and depth_summary.xlsx (header bold +
frozen) with columns: asset_name, stock_code, earliest_1min, earliest_1day.

Credentials are read from .env.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

from breeze_utils import connect, fetch_historical_chunked, utcnow

EXCHANGE = "NSE"
PRODUCT = "cash"
INTERVALS = ["1minute", "1day"]

# Lowered to 1995 so the true earliest daily start is found, not an artificial floor.
FLOOR_YEAR = 1995

# Per-interval probe shape. day=1/window=28 gives an exact whole-month probe for
# daily; the small mid-month window keeps 1-minute probes within the 1000-candle
# limit (and cheap) during the binary search.
PROBE_CONFIG = {
    "1minute": {"start_day": 11, "window": 4},
    "1day": {"start_day": 1, "window": 28},
}

# Paths are anchored to the project root (parent of src/), so they resolve
# regardless of the current working directory.
ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"
JSON_IN = CONFIG_DIR / "instruments_resolved.json"
CSV_OUT = CONFIG_DIR / "depth_summary.csv"
XLSX_OUT = CONFIG_DIR / "depth_summary.xlsx"
COLUMNS = ["asset_name", "stock_code", "earliest_1min", "earliest_1day"]


def load_found_assets() -> list[tuple[str, str]]:
    """Return [(asset_name, stock_code), ...] for found assets in the JSON."""
    if not JSON_IN.exists():
        raise SystemExit(f"{JSON_IN} not found -- run instruments.py first.")
    data = json.load(open(JSON_IN))
    assets = [(name, info["stock_code"])
              for name, info in data.items()
              if info.get("status") == "found" and info.get("stock_code")]
    if not assets:
        raise SystemExit("No found assets in instruments_resolved.json.")
    return assets


def probe(breeze, interval: str, stock_code: str, start: datetime) -> str | None:
    """Earliest bar timestamp in the probe window starting at `start`, or None."""
    if start > utcnow():
        return None
    end = start + timedelta(days=PROBE_CONFIG[interval]["window"])
    rows, _errors, _net = fetch_historical_chunked(
        breeze,
        interval=interval,
        from_dt=start,
        to_dt=end,
        stock_code=stock_code,
        exchange_code=EXCHANGE,
        product_type=PRODUCT,
    )
    if not rows:
        return None
    timestamps = sorted(b["datetime"] for b in rows if b.get("datetime"))
    return timestamps[0] if timestamps else None


def _month_list() -> list[tuple[int, int]]:
    now = utcnow()
    months, y, m = [], FLOOR_YEAR, 1
    while (y, m) <= (now.year, now.month):
        months.append((y, m))
        m, y = (1, y + 1) if m == 12 else (m + 1, y)
    return months


def find_earliest(breeze, interval: str, stock_code: str) -> str | None:
    """Binary-search months for the earliest one with data; return first bar ts."""
    months = _month_list()
    day = PROBE_CONFIG[interval]["start_day"]
    cache: dict[int, str | None] = {}

    def has(idx: int) -> str | None:
        if idx not in cache:
            y, m = months[idx]
            cache[idx] = probe(breeze, interval, stock_code,
                               datetime(y, m, day, tzinfo=timezone.utc))
        return cache[idx]

    # The most recent month must have data for a currently-trading asset; if the
    # very latest is empty (e.g. incomplete month), step back to a month that does.
    hi = len(months) - 1
    while hi >= 0 and has(hi) is None:
        hi -= 1
    if hi < 0:
        return None  # no data anywhere in range

    # Leftmost month with data (data availability is monotonic once it starts).
    lo, ans = 0, hi
    while lo <= hi:
        mid = (lo + hi) // 2
        if has(mid) is not None:
            ans = mid
            hi = mid - 1
        else:
            lo = mid + 1

    earliest = cache[ans]
    # Refine: probe the start month from day 1 to catch a start earlier in the
    # month than the mid-month search window saw.
    y, m = months[ans]
    refined = probe(breeze, interval, stock_code,
                    datetime(y, m, 1, tzinfo=timezone.utc))
    candidates = [t for t in (earliest, refined) if t]
    return min(candidates) if candidates else None


def save_outputs(records: list[dict]) -> None:
    pd.DataFrame(records, columns=COLUMNS).to_csv(CSV_OUT, index=False)

    wb = Workbook()
    ws = wb.active
    ws.title = "depth"
    ws.append(COLUMNS)
    for r in records:
        ws.append([r[c] for c in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, col in enumerate(COLUMNS, start=1):
        longest = max(len(col), *(len(str(r[col]) or "") for r in records))
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = longest + 2
    wb.save(XLSX_OUT)


def print_table(records: list[dict]) -> None:
    widths = {c: max(len(c), *(len(str(r[c]) or "") for r in records)) for c in COLUMNS}
    header = "  ".join(f"{c:<{widths[c]}}" for c in COLUMNS)
    print(f"\n{header}")
    print("-" * len(header))
    for r in records:
        print("  ".join(f"{str(r[c] or ''):<{widths[c]}}" for c in COLUMNS))


def main() -> None:
    assets = load_found_assets()
    print(f"Probing depth for {len(assets)} found assets "
          f"({', '.join(INTERVALS)}), floor year {FLOOR_YEAR}.")

    breeze = connect()
    print("Connected to Breeze.\n")

    records = []
    for name, code in assets:
        e1m = find_earliest(breeze, "1minute", code)
        e1d = find_earliest(breeze, "1day", code)
        print(f"  {name:<20} {code:<8} 1min={e1m or 'none':<22} 1day={e1d or 'none'}")
        records.append(dict(asset_name=name, stock_code=code,
                            earliest_1min=e1m, earliest_1day=e1d))

    save_outputs(records)
    print_table(records)
    print(f"\nSaved:\n  {CSV_OUT}\n  {XLSX_OUT}")


if __name__ == "__main__":
    main()
