"""Build a REVIEWABLE download manifest for WEEKLY Nifty options (NIFTY only;
Bank Nifty has no weeklies), every Tuesday Sept 2025 -> May 2026. Plan only —
downloads NO option price data.

Reuses the monthly manifest's verified machinery (options_manifest.py):
  - strike spacing DISCOVERED from the API (not hardcoded),
  - expiry API-verified with weekday fallback + holiday-shift (trading days from
    the existing spot daily data),
  - contract life = API-determined (true earliest data, via multi-ATM probing to
    beat NSE's dynamic strike listing), short lookback for weeklies,
  - spot_low/high from the existing spot cash 1-minute data over the life window,
  - one continuous strike band: 20 strikes below spot_low .. 20 above spot_high.

The last Tuesday of each month is both a weekly and the monthly — listed here as
a weekly too, by design (every Tuesday gets a row).

Credentials are read from .env.
"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

import options_manifest as om
from options_manifest import (build_band, discover_spacing, load_spot,
                              option_probe, spot_close_on, spot_range)

fp = om.fp

ROOT = Path(__file__).resolve().parent.parent
CSV_OUT = ROOT / "config" / "options_weekly_manifest.csv"
XLSX_OUT = ROOT / "config" / "options_weekly_manifest.xlsx"

UNDERLYING = "NIFTY"
RANGE_START = date(2025, 9, 1)
RANGE_END = date(2026, 5, 31)
# Life window is capped to the last CAP_DAYS before expiry so every contract
# stays genuinely short-dated (true weekly window), even the last-Tuesday-of-month
# expiries that are shared with the long-dated monthly. life_start =
# max(API's true earliest data, expiry - CAP_DAYS).
CAP_DAYS = 21
WEEKLY_LOOKBACK = CAP_DAYS
LIFE_BACK_POINTS = (0, 7, 14, 21)            # multi-ATM probe offsets within the cap
EXPIRY_OFFSETS = [0, 1, -1, 2, -2]   # days around the nominal Tuesday (fallback)

COLUMNS = ["underlying", "expiry_date", "expiry_day_of_week", "life_start",
           "life_end", "strike_spacing", "spot_low", "spot_high",
           "strike_low", "strike_high", "strike_count", "option_contracts"]


def all_tuesdays(start: date, end: date) -> list[date]:
    d = start
    while d.weekday() != 1:        # 1 == Tuesday
        d += timedelta(days=1)
    out = []
    while d <= end:
        out.append(d)
        d += timedelta(days=7)
    return out


def resolve_weekly(breeze, tuesday: date, spacing: int, spot, td) -> dict | None:
    """Verify the weekly expiry around `tuesday` and find its true life start."""
    base = fp.shift_to_trading_day(tuesday, td)
    atm0 = round(spot_close_on(spot, base) / spacing) * spacing

    expiry, tried = None, set()
    for off in EXPIRY_OFFSETS:
        e = fp.shift_to_trading_day(tuesday + timedelta(days=off), td)
        if e in tried:
            continue
        tried.add(e)
        if option_probe(breeze, UNDERLYING, e, atm0, "call", days_before=WEEKLY_LOOKBACK):
            expiry = e
            break
    if expiry is None:
        return None

    starts, seen = [], set()
    for back in LIFE_BACK_POINTS:
        d = expiry - timedelta(days=back)
        atm = round(spot_close_on(spot, d) / spacing) * spacing
        if atm in seen:
            continue
        seen.add(atm)
        rows = option_probe(breeze, UNDERLYING, expiry, atm, "call", days_before=WEEKLY_LOOKBACK)
        if rows:
            dts = sorted(r["datetime"] for r in rows if r.get("datetime"))
            starts.append(pd.to_datetime(dts[0]).date())
    if not starts:
        return None
    # Cap: never start more than CAP_DAYS before expiry, even if data exists earlier.
    life_start = max(min(starts), expiry - timedelta(days=CAP_DAYS))
    return {"expiry": expiry, "expiry_day_of_week": expiry.strftime("%A"),
            "life_start": life_start}


def save_manifest(records: list[dict]) -> None:
    pd.DataFrame(records, columns=COLUMNS).to_csv(CSV_OUT, index=False)
    wb = Workbook(); ws = wb.active; ws.title = "options_weekly_manifest"
    ws.append(COLUMNS)
    for r in records:
        ws.append([r[c] for c in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, col in enumerate(COLUMNS, start=1):
        longest = max(len(col), *(len(str(r[col])) for r in records))
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = longest + 2
    wb.save(XLSX_OUT)


def main() -> None:
    if not fp.SPOT_DAILY.exists():
        raise SystemExit(f"{fp.SPOT_DAILY} not found (needed as trading-day calendar).")
    td = fp.load_trading_days()
    spot = load_spot(UNDERLYING)
    tuesdays = all_tuesdays(RANGE_START, RANGE_END)
    print(f"Trading-day calendar: {len(td)} days; spot 1-min loaded for {UNDERLYING}.")
    print(f"Tuesdays in range {RANGE_START}..{RANGE_END}: {len(tuesdays)}")

    breeze = fp.connect()
    print("Connected to Breeze.\n")

    print("Step 3 — discovering Nifty strike spacing:")
    spacing, _ = discover_spacing(breeze, UNDERLYING, spot, td)

    print("\nSteps 1/2/4/5 — resolving each weekly contract:")
    records, seen_expiry = [], set()
    for t in tuesdays:
        info = resolve_weekly(breeze, t, spacing, spot, td)
        if not info:
            print(f"  Tue {t}: NO option data found (skipped)")
            continue
        e = info["expiry"]
        if e.isoformat() in seen_expiry:
            continue                      # de-dup if a shift collides
        seen_expiry.add(e.isoformat())
        slow, shigh = spot_range(spot, info["life_start"], e)
        klow, khigh, kcount = build_band(spacing, slow, shigh)
        rec = {
            "underlying": UNDERLYING, "expiry_date": e.isoformat(),
            "expiry_day_of_week": info["expiry_day_of_week"],
            "life_start": info["life_start"].isoformat(), "life_end": e.isoformat(),
            "strike_spacing": spacing, "spot_low": round(slow, 2), "spot_high": round(shigh, 2),
            "strike_low": klow, "strike_high": khigh, "strike_count": kcount,
            "option_contracts": kcount * 2,
        }
        records.append(rec)
        print(f"  {e} ({info['expiry_day_of_week']}): life {info['life_start']}->{e}, "
              f"spot {slow:.0f}-{shigh:.0f}, strikes {klow}-{khigh} ({kcount}) "
              f"-> {kcount*2} option contracts")

    records.sort(key=lambda r: r["expiry_date"])
    save_manifest(records)

    df = pd.DataFrame(records)
    print("\n" + "=" * 72)
    print("OPTIONS WEEKLY MANIFEST SUMMARY (Nifty only)")
    print("=" * 72)
    print(f"Saved:\n  {CSV_OUT}\n  {XLSX_OUT}\n")
    print(f"  Weekly contracts: {len(df)} | strike_spacing: {spacing}")
    print(f"  TOTAL option-contracts to download (1-minute, calls+puts): "
          f"{int(df.option_contracts.sum()):,}")
    print("\nFull manifest:")
    with pd.option_context("display.max_rows", None, "display.width", 220):
        print(df.to_string(index=False))


if __name__ == "__main__":
    main()
