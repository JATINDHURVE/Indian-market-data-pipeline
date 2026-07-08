"""Build a REVIEWABLE download manifest for MONTHLY options (Nifty + Bank Nifty),
Sept 2025 -> May 2026. This produces ONLY a plan (Excel + CSV). It downloads NO
option price data.

Pipeline (everything verified against the API, nothing assumed):
  1. Expiry: last Tuesday of each month, holiday-shifted to the previous trading
     day (NSE trading days come from the existing spot daily data). Each expiry
     is API-verified with a real option contract; if the computed day returns
     nothing, neighboring weekdays are tried (same fallback that caught the
     futures Wednesday era).
  2. Life window: end = expiry; start = the earliest 1-minute data the API
     actually has for an ATM contract of that expiry (probed, not assumed).
  3. Strike spacing: DISCOVERED per underlying from which strikes really exist
     around ATM for a sample expiry (50 / 100 / other), not hardcoded.
  4. Spot range: from the existing spot cash 1-minute data over the life window
     -> spot_low / spot_high.
  5. Strike band: one continuous band at the discovered spacing, from 20 strikes
     below spot_low through spot_high to 20 strikes above, edges rounded to
     valid strikes.
  6. Save config/options_monthly_manifest.{xlsx,csv} (bold + frozen header).

NOTE on intervals: option verification here uses interval='1day' purely to test
existence/derive the plan cheaply; the eventual price download will be 1-minute.
Credentials are read from .env.
"""

from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

import futures_probe as fp  # reuse trading-day + expiry helpers, connect, fetch
from breeze_utils import fetch_historical_chunked, iso

ROOT = Path(__file__).resolve().parent.parent
SPOT_1MIN = {u: ROOT / "data" / "raw" / "1min" / f"{u}.parquet" for u in ("NIFTY", "CNXBAN")}
CSV_OUT = ROOT / "config" / "options_monthly_manifest.csv"
XLSX_OUT = ROOT / "config" / "options_monthly_manifest.xlsx"

UNDERLYINGS = ["NIFTY", "CNXBAN"]
EXCHANGE = "NFO"
PRODUCT = "options"
SLEEP = 0.8
LOOKBACK_DAYS = 100
STRIKES_OUT = 20          # strikes beyond spot_low / spot_high on each side

# Months Sept 2025 .. May 2026 (inclusive).
MONTHS = [(2025, 9), (2025, 10), (2025, 11), (2025, 12),
          (2026, 1), (2026, 2), (2026, 3), (2026, 4), (2026, 5)]

# Expiry-weekday fallback order (primary Tuesday for this era).
WD = {"Tuesday": 1, "Wednesday": 2, "Monday": 0, "Thursday": 3, "Friday": 4}
FALLBACK_ORDER = ["Tuesday", "Wednesday", "Monday", "Thursday", "Friday"]

COLUMNS = ["underlying", "contract_month", "expiry_date", "expiry_day_of_week",
           "life_start", "life_end", "strike_spacing", "spot_low", "spot_high",
           "strike_low", "strike_high", "strike_count", "option_contracts"]


# ---------------------------------------------------------------------------
# Spot data (existing cash 1-minute) — ATM reference + spot range.
# ---------------------------------------------------------------------------

def load_spot(u: str) -> pd.DataFrame:
    df = pd.read_parquet(SPOT_1MIN[u], columns=["datetime", "low", "high", "close"])
    df["date"] = df["datetime"].dt.date
    return df


def spot_close_on(spot: pd.DataFrame, d: date) -> float:
    """Closing price on date d (or the most recent prior trading day)."""
    sub = spot[spot["date"] <= d]
    return float(sub["close"].iloc[-1])


def spot_range(spot: pd.DataFrame, start: date, end: date) -> tuple[float, float]:
    sub = spot[(spot["date"] >= start) & (spot["date"] <= end)]
    return float(sub["low"].min()), float(sub["high"].max())


# ---------------------------------------------------------------------------
# Options API probe (existence / life), with network retry.
# ---------------------------------------------------------------------------

def option_probe(breeze, u: str, expiry: date, strike: int, right: str,
                 days_before: int) -> list[dict]:
    start = fp.as_dt(expiry) - timedelta(days=days_before)
    end = fp.as_dt(expiry) + timedelta(days=1)
    for attempt in range(3):
        rows, _errors, net = fetch_historical_chunked(
            breeze, interval="1day", from_dt=start, to_dt=end,
            stock_code=u, exchange_code=EXCHANGE, product_type=PRODUCT,
            expiry_date=iso(fp.as_dt(expiry)), strike_price=str(int(strike)),
            right=right, sleep=SLEEP,
        )
        if net == 0:
            return rows
        print(f"    network error probing {u} {expiry} {strike}{right[0]} "
              f"(attempt {attempt + 1}/3); retrying in 5s...")
        time.sleep(5)
    raise SystemExit("Network appears down during options manifest probe -- "
                     "check connection and re-run.")


# ---------------------------------------------------------------------------
# Step 3 — discover strike spacing per underlying (from a sample expiry).
# ---------------------------------------------------------------------------

def discover_spacing(breeze, u: str, spot: pd.DataFrame, td) -> tuple[int, date]:
    """Probe strikes at the finest grid (50) around ATM for a sample (latest)
    expiry; spacing = smallest gap between strikes that actually return data."""
    y, m = MONTHS[-1]                              # 2026-05 sample
    expiry = None
    for name in FALLBACK_ORDER:
        cand = fp.shift_to_trading_day(fp.last_weekday_of_month(y, m, WD[name]), td)
        atm50 = round(spot_close_on(spot, cand) / 50) * 50
        existing = []
        for k in range(-6, 7):                     # ATM +/- 300 at step 50
            s = atm50 + k * 50
            if option_probe(breeze, u, cand, s, "call", days_before=6):
                existing.append(s)
        if len(existing) >= 2:
            expiry = cand
            gaps = [b - a for a, b in zip(existing, existing[1:])]
            spacing = min(gaps)
            print(f"  {u}: sample expiry {cand} ({name}); strikes with data: "
                  f"{existing} -> spacing {spacing}")
            return spacing, expiry
    raise SystemExit(f"Could not discover strike spacing for {u}.")


# ---------------------------------------------------------------------------
# Steps 1 + 2 — verify expiry and contract life via the API.
# ---------------------------------------------------------------------------

def resolve_contract(breeze, u: str, y: int, m: int, spacing: int,
                     spot: pd.DataFrame, td) -> dict | None:
    """Verify the expiry (weekday fallback) then find the contract SERIES
    inception. Because NSE adds strikes dynamically as spot moves, a single
    strike's data starts late; the series' true start is the EARLIEST data
    across strikes that were ATM at different points in the lookback. We probe
    ATM at expiry, -30, -45, -60, -90 days and keep the earliest first-bar."""
    primary = fp.shift_to_trading_day(fp.last_weekday_of_month(y, m, WD["Tuesday"]), td)
    atm0 = round(spot_close_on(spot, primary) / spacing) * spacing

    expiry = None
    for name in FALLBACK_ORDER:
        e = fp.shift_to_trading_day(fp.last_weekday_of_month(y, m, WD[name]), td)
        if option_probe(breeze, u, e, atm0, "call", days_before=LOOKBACK_DAYS):
            expiry = e
            break
    if expiry is None:
        return None

    starts, seen = [], set()
    for back in (0, 30, 45, 60, 90):
        d = expiry - timedelta(days=back)
        atm = round(spot_close_on(spot, d) / spacing) * spacing
        if atm in seen:
            continue
        seen.add(atm)
        rows = option_probe(breeze, u, expiry, atm, "call", days_before=LOOKBACK_DAYS)
        if rows:
            dts = sorted(r["datetime"] for r in rows if r.get("datetime"))
            starts.append(pd.to_datetime(dts[0]).date())
    if not starts:
        return None
    return {"expiry": expiry, "expiry_day_of_week": expiry.strftime("%A"),
            "life_start": min(starts), "era": expiry.strftime("%A")}


# ---------------------------------------------------------------------------
# Build + save.
# ---------------------------------------------------------------------------

def build_band(spacing: int, spot_low: float, spot_high: float):
    base_low = math.floor(spot_low / spacing) * spacing
    base_high = math.ceil(spot_high / spacing) * spacing
    strike_low = int(base_low - STRIKES_OUT * spacing)
    strike_high = int(base_high + STRIKES_OUT * spacing)
    strike_count = (strike_high - strike_low) // spacing + 1
    return strike_low, strike_high, int(strike_count)


def save_manifest(records: list[dict]) -> None:
    pd.DataFrame(records, columns=COLUMNS).to_csv(CSV_OUT, index=False)
    wb = Workbook(); ws = wb.active; ws.title = "options_manifest"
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
    spot = {u: load_spot(u) for u in UNDERLYINGS}
    print(f"Trading-day calendar: {len(td)} days; spot 1-min loaded for {UNDERLYINGS}.")

    breeze = fp.connect()
    print("Connected to Breeze.\n")

    print("Step 3 — discovering strike spacing per underlying:")
    spacing = {u: discover_spacing(breeze, u, spot[u], td)[0] for u in UNDERLYINGS}

    print("\nSteps 1/2/4/5 — resolving each monthly contract:")
    records = []
    for u in UNDERLYINGS:
        for (y, m) in MONTHS:
            info = resolve_contract(breeze, u, y, m, spacing[u], spot[u], td)
            cm = f"{y}-{m:02d}"
            if not info:
                print(f"  {u} {cm}: NO option data found (skipped)")
                continue
            e = info["expiry"]
            slow, shigh = spot_range(spot[u], info["life_start"], e)
            klow, khigh, kcount = build_band(spacing[u], slow, shigh)
            rec = {
                "underlying": u, "contract_month": cm,
                "expiry_date": e.isoformat(), "expiry_day_of_week": info["expiry_day_of_week"],
                "life_start": info["life_start"].isoformat(), "life_end": e.isoformat(),
                "strike_spacing": spacing[u], "spot_low": round(slow, 2), "spot_high": round(shigh, 2),
                "strike_low": klow, "strike_high": khigh, "strike_count": kcount,
                "option_contracts": kcount * 2,
            }
            records.append(rec)
            print(f"  {u} {cm}: exp {e} ({info['expiry_day_of_week']}), "
                  f"life {info['life_start']}->{e}, spot {slow:.0f}-{shigh:.0f}, "
                  f"strikes {klow}-{khigh} ({kcount}) -> {kcount*2} option contracts")

    records.sort(key=lambda r: (r["underlying"], r["contract_month"]))
    save_manifest(records)

    # ---- summary ----
    df = pd.DataFrame(records)
    print("\n" + "=" * 72)
    print("OPTIONS MONTHLY MANIFEST SUMMARY")
    print("=" * 72)
    print(f"Saved:\n  {CSV_OUT}\n  {XLSX_OUT}\n")
    for u in UNDERLYINGS:
        sub = df[df.underlying == u]
        print(f"  {u}: {len(sub)} contracts, spacing {spacing[u]}, "
              f"{int(sub.option_contracts.sum()):,} option-contracts")
    print(f"\n  TOTAL option-contracts to download (1-minute, calls+puts): "
          f"{int(df.option_contracts.sum()):,}")
    print("\nFull manifest:")
    with pd.option_context("display.max_rows", None, "display.width", 220):
        print(df.to_string(index=False))


if __name__ == "__main__":
    main()
