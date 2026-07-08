"""Futures probe for Nifty (NIFTY) and Bank Nifty (CNXBAN) monthly contracts.

This is a PROBE, not a bulk download. It:
  1. Confirms the Breeze API format for product_type='futures' (NFO, 1minute),
     pulling one recent contract per underlying and showing the returned schema,
     explicitly confirming volume AND open_interest are present and populated.
  2. Finds the real data depth (earliest retrievable monthly contract).
  3. Builds & API-verifies the monthly expiry calendar for the last 3 years
     through 2026-05-31, applying the expiry-day rule changes + holiday shift,
     and saves it to config/futures_expiry_calendar.{csv,xlsx}.

Expiry rules applied (verified empirically against the API per contract):
  - Historically: last Thursday of the expiry month.
  - Bank Nifty (CNXBAN): brief Monday window in early-mid 2025.
  - From 2025-09-01: last Tuesday.
  - From 2026-04-04: last Monday.
  - If the computed day is a trading holiday, shift to the previous trading day.
The actual NSE trading-day calendar is taken from the already-downloaded spot
daily data (data/raw/daily/NIFTY.parquet). Because the exact era boundaries are
fuzzy, each month also falls back to the other weekdays and we keep whichever
expiry the API actually returns data for -- so the saved calendar is verified.

Folder layout (created here; populated by the future bulk downloader):
  data/raw/futures/NIFTY/   data/raw/futures/CNXBAN/

Credentials are read from .env.
"""

from __future__ import annotations

import calendar as _cal
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

from breeze_utils import connect, fetch_historical_chunked, iso

# ---------------------------------------------------------------------------
# Configuration.
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent
SPOT_DAILY = ROOT / "data" / "raw" / "daily" / "NIFTY.parquet"   # trading-day calendar
FUTURES_DIR = ROOT / "data" / "raw" / "futures"
CONFIG_DIR = ROOT / "config"
CSV_OUT = CONFIG_DIR / "futures_expiry_calendar.csv"
XLSX_OUT = CONFIG_DIR / "futures_expiry_calendar.xlsx"

UNDERLYINGS = ["NIFTY", "CNXBAN"]   # stock_code; also the per-underlying folder name
EXCHANGE = "NFO"
PRODUCT = "futures"
SLEEP = 0.8

END_YM = (2026, 5)        # last contract month (through 2026-05-31)
# Hunt the FULL history: hard floor well below any plausible Breeze depth
# (NSE index futures launched 2000-06; Bank Nifty futures ~2005). The scan stops
# on its own once an underlying bottoms out, so this floor is rarely reached.
ABS_FLOOR_YM = (2000, 6)
KNOWN_GOOD_YM = (2021, 1)  # never declare "bottomed out" above this (data known to exist)
MISS_LIMIT = 4             # consecutive monthly misses (below KNOWN_GOOD) => underlying done

WEEKDAY_NUM = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3}

COLUMNS = ["underlying", "contract_month", "expiry_date", "day_of_week",
           "expiry_era", "data_available"]

# Intended STORED schema for the bulk download (shown for reference):
#   datetime (IST tz-aware), open, high, low, close, volume, open_interest,
#   expiry_date  -- one Parquet per contract grouped only by underlying folder.


# ---------------------------------------------------------------------------
# Trading-day calendar + expiry computation.
# ---------------------------------------------------------------------------

def load_trading_days() -> set[date]:
    df = pd.read_parquet(SPOT_DAILY, columns=["datetime"])
    return set(df["datetime"].dt.date)


def last_weekday_of_month(y: int, m: int, weekday: int) -> date:
    last_day = _cal.monthrange(y, m)[1]
    d = date(y, m, last_day)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def shift_to_trading_day(d: date, trading_days: set[date]) -> date:
    """Holiday rule: if d is not a trading day, step back to the previous one."""
    for _ in range(15):
        if d in trading_days:
            return d
        d -= timedelta(days=1)
    return d  # give up after 15 days (shouldn't happen within range)


def era_priority(underlying: str, y: int, m: int) -> list[str]:
    """Weekday rule(s) to try, primary first; the rest are safety fallbacks so
    only the true expiry (the one the API has data for) is kept.

    Primaries reflect what the API actually showed on the first probe run:
      - <=2024-02 and 2025-01..2025-08: last Thursday.
      - Bank Nifty (CNXBAN) 2024-03..2024-12: last WEDNESDAY (verified).
      - 2025-09 onward (incl. 2026-04/05): last Tuesday (the stated 'Monday from
        2026-04' did not appear in monthly futures within this window).
    Every weekday (incl. Wednesday) is in the fallback list regardless, so the
    result stays correct even where these primaries are wrong."""
    ym = (y, m)
    if ym >= (2025, 9):
        primary = "Tuesday"
    elif underlying == "CNXBAN" and (2024, 3) <= ym <= (2024, 12):
        primary = "Wednesday"
    else:
        primary = "Thursday"
    return [primary] + [w for w in ("Thursday", "Wednesday", "Tuesday", "Monday")
                        if w != primary]


def as_dt(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# API probing.
# ---------------------------------------------------------------------------

def probe_contract(breeze, stock_code: str, expiry: date, *, interval: str,
                   days_before: int) -> list[dict]:
    """Fetch a small window of one futures contract; retry on network errors."""
    start = as_dt(expiry) - timedelta(days=days_before)
    end = as_dt(expiry) + timedelta(days=1)
    for attempt in range(3):
        rows, _errors, net = fetch_historical_chunked(
            breeze,
            interval=interval,
            from_dt=start,
            to_dt=end,
            stock_code=stock_code,
            exchange_code=EXCHANGE,
            product_type=PRODUCT,
            expiry_date=iso(as_dt(expiry)),
            sleep=SLEEP,
        )
        if net == 0:
            return rows
        print(f"    network error probing {stock_code} {expiry} "
              f"(attempt {attempt + 1}/3); retrying in 5s...")
        time.sleep(5)
    raise SystemExit("Network appears down during the futures probe -- check your "
                     "connection and re-run.")


def verify_contract(breeze, underlying: str, y: int, m: int,
                    trading_days: set[date], cache: dict) -> dict:
    """Resolve & API-verify one monthly contract. Tries the era-appropriate
    weekday first, then fallbacks; keeps whichever expiry returns data."""
    key = (underlying, y, m)
    if key in cache:
        return cache[key]

    primary_era = None
    primary_expiry = None
    for era in era_priority(underlying, y, m):
        nominal = last_weekday_of_month(y, m, WEEKDAY_NUM[era])
        expiry = shift_to_trading_day(nominal, trading_days)
        if primary_era is None:
            primary_era, primary_expiry = era, expiry
        rows = probe_contract(breeze, underlying, expiry, interval="1day",
                              days_before=15)
        if rows:
            result = dict(expiry_date=expiry, expiry_era=era,
                          day_of_week=expiry.strftime("%A"),
                          available=True, rows=len(rows))
            cache[key] = result
            return result

    # Nothing returned data -> record the primary rule-based guess as unavailable.
    result = dict(expiry_date=primary_expiry, expiry_era=primary_era,
                  day_of_week=primary_expiry.strftime("%A"),
                  available=False, rows=0)
    cache[key] = result
    return result


# ---------------------------------------------------------------------------
# Month helpers.
# ---------------------------------------------------------------------------

def dec_month(y: int, m: int) -> tuple[int, int]:
    return (y - 1, 12) if m == 1 else (y, m - 1)


def months_ascending(start_ym, end_ym):
    y, m = start_ym
    while (y, m) <= end_ym:
        yield (y, m)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


# ---------------------------------------------------------------------------
# Phases.
# ---------------------------------------------------------------------------

def confirm_format(breeze, trading_days, cache) -> None:
    print("\n" + "=" * 72)
    print("1) FORMAT CONFIRMATION (product_type='futures', NFO, 1minute)")
    print("=" * 72)
    for u in UNDERLYINGS:
        # Find the most recent month (<= END_YM) that returns data.
        y, m = END_YM
        chosen = None
        while (y, m) >= (2025, 1):
            res = verify_contract(breeze, u, y, m, trading_days, cache)
            if res["available"]:
                chosen = res
                break
            y, m = dec_month(y, m)
        if not chosen:
            print(f"\n{u}: could not find a recent contract with data!")
            continue

        expiry = chosen["expiry_date"]
        print(f"\n{u}: recent contract expiry {expiry} ({chosen['day_of_week']}) "
              f"-- pulling 1minute to inspect schema...")
        rows = probe_contract(breeze, u, expiry, interval="1minute", days_before=3)
        if not rows:
            print(f"  no 1minute rows returned for {u} {expiry}")
            continue
        df = pd.DataFrame(rows)
        print(f"  rows: {len(df)}  |  raw columns: {list(df.columns)}")
        print("  dtypes (as returned by Breeze):")
        print("    " + df.dtypes.to_string().replace("\n", "\n    "))
        print(f"  sample row: {df.iloc[len(df) // 2].to_dict()}")
        for col in ("volume", "open_interest"):
            if col in df.columns:
                nums = pd.to_numeric(df[col], errors="coerce")
                populated = nums.notna().any() and (nums.fillna(0) > 0).any()
                print(f"  -> '{col}': PRESENT, populated={populated} "
                      f"(max={nums.max()}, nonzero rows={(nums.fillna(0) > 0).sum()})")
            else:
                print(f"  -> '{col}': MISSING")


def scan_depth(breeze, trading_days, cache) -> dict:
    """Probe backward to the TRUE earliest retrievable contract per underlying.

    Each underlying is scanned until it bottoms out independently (MISS_LIMIT
    consecutive misses below KNOWN_GOOD_YM), so a shorter-history underlying
    stops early without wasting calls and the deeper one keeps going."""
    print("\n" + "=" * 72)
    print("1) DEPTH PROBE (true earliest retrievable monthly contract)")
    print("=" * 72)
    earliest = {u: None for u in UNDERLYINGS}
    consec_miss = {u: 0 for u in UNDERLYINGS}
    done = {u: False for u in UNDERLYINGS}

    y, m = END_YM
    while (y, m) >= ABS_FLOOR_YM and not all(done.values()):
        cells = []
        for u in UNDERLYINGS:
            if done[u]:
                cells.append(f"{u}=.")
                continue
            res = verify_contract(breeze, u, y, m, trading_days, cache)
            if res["available"]:
                earliest[u] = (y, m)        # overwrite -> ends at the oldest hit
                consec_miss[u] = 0
                cells.append(f"{u}=Y")
            else:
                consec_miss[u] += 1
                cells.append(f"{u}=-")
                if consec_miss[u] >= MISS_LIMIT and (y, m) < KNOWN_GOOD_YM:
                    done[u] = True
        print(f"  {y}-{m:02d}: {'  '.join(cells)}")
        y, m = dec_month(y, m)

    print("\n  True earliest contract with data:")
    for u in UNDERLYINGS:
        ey = earliest[u]
        print(f"    {u}: {ey[0]}-{ey[1]:02d}" if ey else f"    {u}: none found")
    return earliest


def build_calendar(breeze, trading_days, cache, earliest: dict) -> list[dict]:
    """Full-history calendar: each underlying from its OWN true earliest month
    through END_YM. Every month in that span was already API-verified during the
    depth scan (reused from cache)."""
    print("\n" + "=" * 72)
    print("2) EXPIRY CALENDAR (verified per contract), full available history")
    print("=" * 72)
    records = []
    for u in UNDERLYINGS:
        start = earliest[u]
        if start is None:
            continue
        for (y, m) in months_ascending(start, END_YM):
            res = verify_contract(breeze, u, y, m, trading_days, cache)
            records.append({
                "underlying": u,
                "contract_month": f"{y}-{m:02d}",
                "expiry_date": res["expiry_date"].isoformat(),
                "day_of_week": res["day_of_week"],
                "expiry_era": res["expiry_era"],
                "data_available": "yes" if res["available"] else "no",
            })
    return records


def save_calendar(records: list[dict]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(records, columns=COLUMNS).to_csv(CSV_OUT, index=False)

    wb = Workbook()
    ws = wb.active
    ws.title = "expiry_calendar"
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
    if not SPOT_DAILY.exists():
        raise SystemExit(f"{SPOT_DAILY} not found -- needed as the trading-day calendar.")
    for u in UNDERLYINGS:
        (FUTURES_DIR / u).mkdir(parents=True, exist_ok=True)
    print(f"Created futures folders: {', '.join(str(FUTURES_DIR / u) for u in UNDERLYINGS)}")

    trading_days = load_trading_days()
    print(f"Trading-day calendar: {len(trading_days)} days "
          f"({min(trading_days)} .. {max(trading_days)})")

    breeze = connect()
    print("Connected to Breeze.")

    cache: dict = {}
    # Format already confirmed in the prior run; this run is depth + calendar only.
    earliest = scan_depth(breeze, trading_days, cache)
    records = build_calendar(breeze, trading_days, cache, earliest)
    save_calendar(records)

    # ---- summary ----
    df = pd.DataFrame(records)
    print("\n" + "=" * 72)
    print("CALENDAR SUMMARY")
    print("=" * 72)
    print(f"Saved:\n  {CSV_OUT}\n  {XLSX_OUT}\n")
    print("True earliest available contract per underlying:")
    for u in UNDERLYINGS:
        ey = earliest[u]
        print(f"  {u}: {ey[0]}-{ey[1]:02d}" if ey else f"  {u}: none found")
    print("\nContracts per underlying (data_available):")
    for u in UNDERLYINGS:
        sub = df[df["underlying"] == u]
        yes = (sub["data_available"] == "yes").sum()
        print(f"  {u}: {len(sub)} contracts, {yes} with data, {len(sub) - yes} without")
    print("\nContracts per era (underlying x expiry_era, available only):")
    avail = df[df["data_available"] == "yes"]
    for (u, era), n in avail.groupby(["underlying", "expiry_era"]).size().items():
        print(f"  {u:7} {era:9}: {n}")
    print("\nFull verified calendar:")
    with pd.option_context("display.max_rows", None, "display.width", 200):
        print(df.to_string(index=False))


if __name__ == "__main__":
    main()
