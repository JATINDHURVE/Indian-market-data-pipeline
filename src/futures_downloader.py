"""Futures bulk downloader — Nifty (NIFTY) & Bank Nifty (CNXBAN) monthly futures.

Pulls 1-MINUTE data for every verified contract in
config/futures_expiry_calendar.csv (370 contracts, 2011-01 .. 2026-05).

EVERYTHING here is 1-minute. The daily feed is NOT used anywhere — it has holes
the 1-minute feed doesn't (that is what produced false "gaps" during probing).

Per contract: request 1-minute data from LOOKBACK_DAYS calendar days before the
verified expiry through the expiry, and keep whatever the API returns (the API
decides the true earliest data per contract). One Parquet per contract:
    data/raw/futures/NIFTY/NIFTY_<expiry_date>.parquet
    data/raw/futures/CNXBAN/CNXBAN_<expiry_date>.parquet

Schema (futures carry volume AND open_interest):
    datetime (IST tz-aware), open, high, low, close, volume, open_interest,
    expiry_date  -- contract grouping is by the expiry_date column, not folders.

Reuses the spot downloader's safety machinery (breeze_utils.fetch_historical_chunked):
single-threaded, ~0.8s/call, 1000-candle chunking, network-error handling
(distinguish network failure from genuine empty, retry, pause cleanly on repeated
failures), contract-level checkpoint/resume (skips completed contracts), atomic
temp-then-replace Parquet writes, daily call-count cap (~4,800), per-contract
progress printing. A human-readable index is (re)generated after every contract
at reports/futures_download_summary.xlsx.

Run (one underlying-agnostic pass; resume-safe — re-run the same command):
    caffeinate -i ~/quant_venv/bin/python src/futures_downloader.py
    ~/quant_venv/bin/python src/futures_downloader.py check   # resume summary only

Credentials are read from .env.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font

from breeze_utils import connect, fetch_historical_chunked, iso

# ---------------------------------------------------------------------------
# Single toggle.
# ---------------------------------------------------------------------------
TEST_MODE = False    # True -> only the most-recent contracts per underlying
TEST_CONTRACTS_PER_UNDERLYING = 2

# ---------------------------------------------------------------------------
# Configuration.
# ---------------------------------------------------------------------------
PRODUCT = "futures"
EXCHANGE = "NFO"
INTERVAL = "1minute"          # EVERYTHING is 1-minute; never the daily feed
IST = "Asia/Kolkata"
LOOKBACK_DAYS = 100           # calendar days before expiry to request

SLEEP_SECONDS = 0.8           # between every API call -> <100/min
DAILY_CALL_LIMIT = 5000       # Breeze historical daily cap
DAILY_CALL_SAFETY = 4800      # pause before a contract could push us past this
# A 100-day 1-minute window chunks into ~50 sub-requests (2-day chunks).
EST_CALLS_PER_CONTRACT = 55

NETWORK_STRIKE_LIMIT = 3      # consecutive network-failed attempts -> pause
NETWORK_RETRY_BACKOFF = 5     # seconds before retrying a network-failed contract

UNDERLYINGS = ["NIFTY", "CNXBAN"]

SCHEMA_COLS = ["datetime", "open", "high", "low", "close",
               "volume", "open_interest", "expiry_date"]
SUMMARY_COLS = ["underlying", "contract_month", "expiry_date", "expiry_day_of_week",
                "expiry_era", "rows_downloaded", "first_datetime", "last_datetime"]

ROOT = Path(__file__).resolve().parent.parent
CALENDAR_CSV = ROOT / "config" / "futures_expiry_calendar.csv"
FUTURES_DIR = ROOT / "data" / "raw" / "futures"
DATA_DIR = ROOT / "data"
REPORTS_DIR = ROOT / "reports"

# Separate progress + summary namespaces for TEST so it never blocks/pollutes a
# real run (the full run rewrites the same per-contract Parquet paths anyway).
_SUFFIX = ".test" if TEST_MODE else ""
PROGRESS_PATH = DATA_DIR / f"futures_progress{_SUFFIX}.json"
SUMMARY_XLSX = REPORTS_DIR / f"futures_download_summary{_SUFFIX}.xlsx"


class DailyCapReached(Exception):
    """Raised to unwind cleanly when the daily call budget is exhausted."""


class NetworkDown(Exception):
    """Raised to pause cleanly when the connection appears to be down."""


# ---------------------------------------------------------------------------
# Inputs.
# ---------------------------------------------------------------------------

def load_contracts() -> list[dict]:
    """Every data_available=yes contract from the calendar, sorted underlying
    then contract_month. In TEST_MODE, only the most-recent few per underlying."""
    if not CALENDAR_CSV.exists():
        raise SystemExit(f"{CALENDAR_CSV} not found -- run futures_probe.py first.")
    df = pd.read_csv(CALENDAR_CSV, dtype=str)
    df = df[df["data_available"] == "yes"]

    contracts = [{
        "underlying": r["underlying"],
        "contract_month": r["contract_month"],
        "expiry_date": r["expiry_date"],            # 'YYYY-MM-DD'
        "expiry_day_of_week": r["day_of_week"],
        "expiry_era": r["expiry_era"],
    } for _, r in df.iterrows()]
    contracts.sort(key=lambda c: (c["underlying"], c["contract_month"]))

    if TEST_MODE:
        sel = []
        for u in UNDERLYINGS:
            us = [c for c in contracts if c["underlying"] == u]
            sel += us[-TEST_CONTRACTS_PER_UNDERLYING:]
        contracts = sel
    return contracts


# ---------------------------------------------------------------------------
# Progress (atomic) + checkpointing at the contract level.
# ---------------------------------------------------------------------------

def load_progress() -> dict:
    if PROGRESS_PATH.exists():
        return json.load(open(PROGRESS_PATH))
    return {"completed": {u: {} for u in UNDERLYINGS}, "calls": {}}


def save_progress(progress: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_PATH.with_suffix(PROGRESS_PATH.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(progress, f, indent=2)
    os.replace(tmp, PROGRESS_PATH)


def contract_done(progress, underlying, contract_month) -> bool:
    return contract_month in progress["completed"].get(underlying, {})


# ---------------------------------------------------------------------------
# Transform + atomic Parquet write.
# ---------------------------------------------------------------------------

def to_frame(rows: list[dict], expiry_iso: str) -> pd.DataFrame:
    """Normalise raw Breeze futures bars to the schema (IST tz-aware datetime,
    volume + open_interest, expiry_date column). Sorted, de-duplicated."""
    if not rows:
        return pd.DataFrame(columns=SCHEMA_COLS)
    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"]).dt.tz_localize(IST)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    df["volume"] = pd.to_numeric(df.get("volume"), errors="coerce").fillna(0).astype("int64")
    df["open_interest"] = pd.to_numeric(df.get("open_interest"), errors="coerce").fillna(0).astype("int64")
    df["expiry_date"] = expiry_iso                         # canonical YYYY-MM-DD
    df = (df[SCHEMA_COLS]
          .drop_duplicates(subset="datetime")
          .sort_values("datetime")
          .reset_index(drop=True))
    return df


def contract_path(underlying: str, expiry_iso: str) -> Path:
    return FUTURES_DIR / underlying / f"{underlying}_{expiry_iso}.parquet"


def write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Summary workbook (regenerated after every completed contract).
# ---------------------------------------------------------------------------

def regenerate_summary(progress: dict) -> None:
    records = []
    for u in UNDERLYINGS:
        for cm, info in progress["completed"].get(u, {}).items():
            records.append({
                "underlying": u,
                "contract_month": cm,
                "expiry_date": info["expiry_date"],
                "expiry_day_of_week": info["expiry_day_of_week"],
                "expiry_era": info["expiry_era"],
                "rows_downloaded": info["rows_downloaded"],
                "first_datetime": info["first_datetime"],
                "last_datetime": info["last_datetime"],
            })
    records.sort(key=lambda r: (r["underlying"], r["contract_month"]))

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "futures_index"
    ws.append(SUMMARY_COLS)
    for r in records:
        ws.append([r[c] for c in SUMMARY_COLS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, col in enumerate(SUMMARY_COLS, start=1):
        longest = max(len(col), *(len(str(r[col])) for r in records)) if records else len(col)
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = longest + 2
    tmp = SUMMARY_XLSX.with_suffix(".xlsx.tmp")
    wb.save(tmp)
    os.replace(tmp, SUMMARY_XLSX)


# ---------------------------------------------------------------------------
# Per-contract download.
# ---------------------------------------------------------------------------

def process_contract(breeze, contract: dict, progress: dict, state: dict,
                     idx: int, n: int) -> None:
    u = contract["underlying"]
    cm = contract["contract_month"]
    expiry_iso = contract["expiry_date"]
    expiry = date.fromisoformat(expiry_iso)
    today = date.today().isoformat()

    from_dt = datetime(expiry.year, expiry.month, expiry.day, tzinfo=timezone.utc) \
        - timedelta(days=LOOKBACK_DAYS)
    to_dt = datetime(expiry.year, expiry.month, expiry.day, 23, 59, 59, tzinfo=timezone.utc)

    def _count():
        state["calls_today"] += 1

    while True:
        # Daily budget guard -- stop before a contract could push us over.
        if state["calls_today"] + EST_CALLS_PER_CONTRACT > DAILY_CALL_SAFETY:
            progress["calls"][today] = state["calls_today"]
            save_progress(progress)
            raise DailyCapReached(
                f"~{state['calls_today']} calls today; pausing before "
                f"{u} {cm} (exp {expiry_iso})."
            )

        rows, errors, net_errors = fetch_historical_chunked(
            breeze,
            interval=INTERVAL,
            from_dt=from_dt,
            to_dt=to_dt,
            stock_code=u,
            exchange_code=EXCHANGE,
            product_type=PRODUCT,
            expiry_date=iso(datetime(expiry.year, expiry.month, expiry.day, tzinfo=timezone.utc)),
            sleep=SLEEP_SECONDS,
            on_call=_count,
        )

        if net_errors:
            # Network failure -- do NOT mark complete; retry the whole contract.
            state["net_strikes"] += 1
            progress["calls"][today] = state["calls_today"]
            save_progress(progress)
            if state["net_strikes"] >= NETWORK_STRIKE_LIMIT:
                raise NetworkDown(
                    f"{state['net_strikes']} consecutive network failures "
                    f"(last: {u} {cm})."
                )
            print(f"    ! network error on {u} {cm} "
                  f"(strike {state['net_strikes']}/{NETWORK_STRIKE_LIMIT}) "
                  f"— NOT marked done; retrying in {NETWORK_RETRY_BACKOFF}s...")
            time.sleep(NETWORK_RETRY_BACKOFF)
            continue

        # API responded.
        state["net_strikes"] = 0
        df = to_frame(rows, expiry_iso)
        if not df.empty:
            write_parquet(contract_path(u, expiry_iso), df)
            first_dt, last_dt = str(df["datetime"].iloc[0]), str(df["datetime"].iloc[-1])
        else:
            first_dt = last_dt = ""

        progress["completed"].setdefault(u, {})[cm] = {
            "expiry_date": expiry_iso,
            "expiry_day_of_week": contract["expiry_day_of_week"],
            "expiry_era": contract["expiry_era"],
            "rows_downloaded": int(len(df)),
            "first_datetime": first_dt,
            "last_datetime": last_dt,
        }
        progress["calls"][today] = state["calls_today"]
        save_progress(progress)
        regenerate_summary(progress)

        calls = f"calls {state['calls_today']}/{DAILY_CALL_SAFETY}"
        if df.empty:
            print(f"[{idx}/{n}] {u} {cm} (exp {expiry_iso}): 0 rows (empty response) | {calls}")
            if errors:
                print(f"      note: {errors[0]}")
        else:
            print(f"[{idx}/{n}] {u} {cm} (exp {expiry_iso}): {len(df):,} rows | "
                  f"{first_dt} -> {last_dt} | {calls}")
        break


# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------

def main() -> None:
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    check_only = arg == "check"

    for u in UNDERLYINGS:
        (FUTURES_DIR / u).mkdir(parents=True, exist_ok=True)

    contracts = load_contracts()
    progress = load_progress()
    today = date.today().isoformat()
    state = {"calls_today": progress["calls"].get(today, 0), "net_strikes": 0}

    done = sum(1 for c in contracts
               if contract_done(progress, c["underlying"], c["contract_month"]))
    mode = (f"TEST ({TEST_CONTRACTS_PER_UNDERLYING} most-recent contracts/underlying)"
            if TEST_MODE else "FULL")
    print(f"Futures downloader [{mode}] — interval={INTERVAL}, lookback={LOOKBACK_DAYS}d")
    print(f"Contracts: {len(contracts)} | completed: {done} | remaining: {len(contracts) - done} "
          f"| calls used today: {state['calls_today']}/{DAILY_CALL_SAFETY}")
    by_u = {u: sum(1 for c in contracts if c["underlying"] == u) for u in UNDERLYINGS}
    print("  per underlying: " + ", ".join(f"{u}={by_u[u]}" for u in UNDERLYINGS) + "\n")

    if check_only:
        print("Check mode: read calendar + progress; no Breeze connection or download.")
        return

    breeze = connect()
    print("Connected to Breeze.\n")

    try:
        for idx, c in enumerate(contracts, start=1):
            if contract_done(progress, c["underlying"], c["contract_month"]):
                continue
            process_contract(breeze, c, progress, state, idx, len(contracts))
    except DailyCapReached as stop:
        print(f"\nDaily call budget reached: {stop}")
        print("Progress checkpointed. Re-run the SAME command tomorrow (cap resets "
              "daily) to resume — completed contracts are skipped.")
        return
    except NetworkDown as stop:
        print(f"\n⚠ Network appears DOWN: {stop}")
        print("No incomplete contract was saved or marked done. Check your connection "
              "and re-run the SAME command to resume.")
        return

    progress["calls"][today] = state["calls_today"]
    save_progress(progress)
    regenerate_summary(progress)
    total_done = sum(len(v) for v in progress["completed"].values())
    print(f"\nDone. Contracts complete: {total_done}. Calls used today: {state['calls_today']}.")
    print(f"Summary: {SUMMARY_XLSX}")


if __name__ == "__main__":
    main()
