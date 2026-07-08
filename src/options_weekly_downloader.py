"""Weekly Nifty OPTIONS bulk downloader — drives the verified manifest
config/options_weekly_manifest.csv.

For each weekly contract (row) it pulls every strike in the strike_low->strike_high
band (at strike_spacing), for BOTH call and put, at 1-MINUTE over the contract's
life_start->life_end window.

Parameters: product_type='options', exchange_code='NFO', stock_code='NIFTY',
interval='1minute', verified expiry_date, each strike_price, right in {call, put}.

Schema per Parquet (options carry volume AND open_interest):
    datetime (IST tz-aware), open, high, low, close, volume, open_interest,
    expiry_date, strike, right
Sorted by datetime, duplicate timestamps dropped.

Storage — one Parquet per (expiry, strike, right):
    data/raw/options/NIFTY/<expiry>/NIFTY_<expiry>_<strike>_<CE|PE>.parquet

Reuses the spot/futures safety machinery (breeze_utils.fetch_historical_chunked):
single-threaded, ~0.8s/call, 1000-candle chunking, network-error handling
(distinguish network failure from genuine empty, retry, pause cleanly on repeated
failures), (expiry,strike,right)-level checkpoint/resume (skips completed combos),
atomic temp-then-replace Parquet writes, daily call-count cap (~4,800), and
per-combo progress printing with an overall counter. A human-readable index is
(re)generated after every combo at reports/options_weekly_download_summary.xlsx.

Run (resume-safe — re-run the same command to continue):
    caffeinate -i ~/quant_venv/bin/python src/options_weekly_downloader.py
    ~/quant_venv/bin/python src/options_weekly_downloader.py check   # resume summary only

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
TEST_MODE = False    # True -> only ONE weekly expiry's full band (cheapest one)

# ---------------------------------------------------------------------------
# Configuration.
# ---------------------------------------------------------------------------
STOCK = "NIFTY"
PRODUCT = "options"
EXCHANGE = "NFO"
INTERVAL = "1minute"          # EVERYTHING is 1-minute
IST = "Asia/Kolkata"

SLEEP_SECONDS = 0.8
DAILY_CALL_LIMIT = 5000
DAILY_CALL_SAFETY = 4800
# A ~21-day 1-minute window chunks into ~11 sub-requests (2-day chunks).
EST_CALLS_PER_CONTRACT = 12

NETWORK_STRIKE_LIMIT = 3
NETWORK_RETRY_BACKOFF = 5

RIGHTS = [("call", "CE"), ("put", "PE")]   # (API value, file/column label)

SCHEMA_COLS = ["datetime", "open", "high", "low", "close", "volume",
               "open_interest", "expiry_date", "strike", "right"]
SUMMARY_COLS = ["expiry_date", "strike", "right", "rows_downloaded",
                "first_datetime", "last_datetime"]

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_CSV = ROOT / "config" / "options_weekly_manifest.csv"
OPTIONS_DIR = ROOT / "data" / "raw" / "options" / STOCK
DATA_DIR = ROOT / "data"
REPORTS_DIR = ROOT / "reports"

_SUFFIX = ".test" if TEST_MODE else ""
PROGRESS_PATH = DATA_DIR / f"options_weekly_progress{_SUFFIX}.json"
SUMMARY_XLSX = REPORTS_DIR / f"options_weekly_download_summary{_SUFFIX}.xlsx"


class DailyCapReached(Exception):
    """Raised to unwind cleanly when the daily call budget is exhausted."""


class NetworkDown(Exception):
    """Raised to pause cleanly when the connection appears to be down."""


# ---------------------------------------------------------------------------
# Work list from the manifest.
# ---------------------------------------------------------------------------

def load_tasks() -> list[dict]:
    """Expand each manifest row into (expiry, strike, right) tasks."""
    if not MANIFEST_CSV.exists():
        raise SystemExit(f"{MANIFEST_CSV} not found -- run options_weekly_manifest.py first.")
    df = pd.read_csv(MANIFEST_CSV, dtype=str)

    if TEST_MODE:
        # cheapest validation: the single expiry with the fewest strikes
        df["_n"] = df["strike_count"].astype(int)
        pick = df.sort_values(["_n", "expiry_date"]).iloc[0]["expiry_date"]
        df = df[df["expiry_date"] == pick]
        print(f"TEST_MODE: only expiry {pick} (its full band, both rights).")

    tasks = []
    for _, r in df.iterrows():
        spacing = int(r["strike_spacing"])
        klow, khigh = int(r["strike_low"]), int(r["strike_high"])
        for strike in range(klow, khigh + spacing, spacing):
            for right_api, right_label in RIGHTS:
                tasks.append({
                    "expiry": r["expiry_date"], "strike": strike,
                    "right_api": right_api, "right_label": right_label,
                    "life_start": r["life_start"], "life_end": r["life_end"],
                })
    return tasks


def task_key(t: dict) -> str:
    return f"{t['expiry']}|{t['strike']}|{t['right_label']}"


# ---------------------------------------------------------------------------
# Progress (atomic) + checkpointing.
# ---------------------------------------------------------------------------

def load_progress() -> dict:
    if PROGRESS_PATH.exists():
        return json.load(open(PROGRESS_PATH))
    return {"completed": {}, "calls": {}}


def save_progress(progress: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_PATH.with_suffix(PROGRESS_PATH.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(progress, f, indent=2)
    os.replace(tmp, PROGRESS_PATH)


# ---------------------------------------------------------------------------
# Transform + atomic Parquet write.
# ---------------------------------------------------------------------------

def to_frame(rows: list[dict], expiry_iso: str, strike: int, right_label: str) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=SCHEMA_COLS)
    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"]).dt.tz_localize(IST)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    df["volume"] = pd.to_numeric(df.get("volume"), errors="coerce").fillna(0).astype("int64")
    df["open_interest"] = pd.to_numeric(df.get("open_interest"), errors="coerce").fillna(0).astype("int64")
    df["expiry_date"] = expiry_iso
    df["strike"] = int(strike)
    df["right"] = right_label
    return (df[SCHEMA_COLS].drop_duplicates(subset="datetime")
            .sort_values("datetime").reset_index(drop=True))


def contract_path(expiry_iso: str, strike: int, right_label: str) -> Path:
    return OPTIONS_DIR / expiry_iso / f"{STOCK}_{expiry_iso}_{strike}_{right_label}.parquet"


def write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Summary workbook (regenerated after every completed combo).
# ---------------------------------------------------------------------------

def regenerate_summary(progress: dict) -> None:
    records = list(progress["completed"].values())
    records.sort(key=lambda r: (r["expiry_date"], int(r["strike"]), r["right"]))
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    wb = Workbook(); ws = wb.active; ws.title = "options_weekly_index"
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
# Per-(expiry, strike, right) download.
# ---------------------------------------------------------------------------

def process_task(breeze, t: dict, progress: dict, state: dict, idx: int, n: int) -> None:
    expiry_iso = t["expiry"]
    strike = t["strike"]
    right_api, right_label = t["right_api"], t["right_label"]
    expiry = date.fromisoformat(expiry_iso)
    life_start = date.fromisoformat(t["life_start"])
    today = date.today().isoformat()

    from_dt = datetime(life_start.year, life_start.month, life_start.day, tzinfo=timezone.utc)
    to_dt = datetime(expiry.year, expiry.month, expiry.day, 23, 59, 59, tzinfo=timezone.utc)

    def _count():
        state["calls_today"] += 1

    while True:
        if state["calls_today"] + EST_CALLS_PER_CONTRACT > DAILY_CALL_SAFETY:
            progress["calls"][today] = state["calls_today"]
            save_progress(progress)
            raise DailyCapReached(
                f"~{state['calls_today']} calls today; pausing before "
                f"{expiry_iso} {strike}{right_label}."
            )

        rows, errors, net_errors = fetch_historical_chunked(
            breeze, interval=INTERVAL, from_dt=from_dt, to_dt=to_dt,
            stock_code=STOCK, exchange_code=EXCHANGE, product_type=PRODUCT,
            expiry_date=iso(datetime(expiry.year, expiry.month, expiry.day, tzinfo=timezone.utc)),
            strike_price=str(int(strike)), right=right_api,
            sleep=SLEEP_SECONDS, on_call=_count,
        )

        if net_errors:
            state["net_strikes"] += 1
            progress["calls"][today] = state["calls_today"]
            save_progress(progress)
            if state["net_strikes"] >= NETWORK_STRIKE_LIMIT:
                raise NetworkDown(
                    f"{state['net_strikes']} consecutive network failures "
                    f"(last: {expiry_iso} {strike}{right_label})."
                )
            print(f"    ! network error on {expiry_iso} {strike}{right_label} "
                  f"(strike {state['net_strikes']}/{NETWORK_STRIKE_LIMIT}) "
                  f"— NOT marked done; retrying in {NETWORK_RETRY_BACKOFF}s...")
            time.sleep(NETWORK_RETRY_BACKOFF)
            continue

        state["net_strikes"] = 0
        df = to_frame(rows, expiry_iso, strike, right_label)
        if not df.empty:
            write_parquet(contract_path(expiry_iso, strike, right_label), df)
            first_dt, last_dt = str(df["datetime"].iloc[0]), str(df["datetime"].iloc[-1])
        else:
            first_dt = last_dt = ""

        progress["completed"][task_key(t)] = {
            "expiry_date": expiry_iso, "strike": int(strike), "right": right_label,
            "rows_downloaded": int(len(df)),
            "first_datetime": first_dt, "last_datetime": last_dt,
        }
        progress["calls"][today] = state["calls_today"]
        save_progress(progress)
        regenerate_summary(progress)

        calls = f"calls {state['calls_today']}/{DAILY_CALL_SAFETY}"
        tag = f"{len(df):,} rows" if not df.empty else "0 rows (empty)"
        print(f"[{idx:,}/{n:,}] {expiry_iso} {strike} {right_label}: {tag} | {calls}")
        break


# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------

def main() -> None:
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    check_only = arg == "check"

    OPTIONS_DIR.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks()
    progress = load_progress()
    today = date.today().isoformat()
    state = {"calls_today": progress["calls"].get(today, 0), "net_strikes": 0}

    done = sum(1 for t in tasks if task_key(t) in progress["completed"])
    n_expiries = len({t["expiry"] for t in tasks})
    mode = "TEST" if TEST_MODE else "FULL"
    print(f"Options weekly downloader [{mode}] — {STOCK}, interval={INTERVAL}")
    print(f"Expiries: {n_expiries} | option-contracts (strike x right): {len(tasks):,} "
          f"| completed: {done:,} | remaining: {len(tasks) - done:,} "
          f"| calls used today: {state['calls_today']}/{DAILY_CALL_SAFETY}\n")

    if check_only:
        print("Check mode: read manifest + progress; no Breeze connection or download.")
        return

    breeze = connect()
    print("Connected to Breeze.\n")

    try:
        for idx, t in enumerate(tasks, start=1):
            if task_key(t) in progress["completed"]:
                continue
            process_task(breeze, t, progress, state, idx, len(tasks))
    except DailyCapReached as stop:
        print(f"\nDaily call budget reached: {stop}")
        print("Progress checkpointed. Re-run the SAME command tomorrow (cap resets "
              "daily) to resume — completed (expiry,strike,right) combos are skipped.")
        return
    except NetworkDown as stop:
        print(f"\n⚠ Network appears DOWN: {stop}")
        print("No incomplete combo was saved or marked done. Check your connection "
              "and re-run the SAME command to resume.")
        return

    progress["calls"][today] = state["calls_today"]
    save_progress(progress)
    regenerate_summary(progress)
    print(f"\nDone. Combos complete: {len(progress['completed']):,}. "
          f"Calls used today: {state['calls_today']}.")
    print(f"Summary: {SUMMARY_XLSX}")


if __name__ == "__main__":
    main()
