"""Historical cash-data downloader for the ICICI Breeze watchlist.

Pulls 1minute and 1day OHLCV for every found asset in instruments_resolved.json,
using the per-asset start dates in depth_summary.csv, through 2026-05-31.

One Parquet file per asset, named by stock_code, in the matching folder:
    data/raw/1min/{stock_code}.parquet
    data/raw/daily/{stock_code}.parquet
Assets are never combined. No resampling, no cross-asset alignment.

Schema (cash products have NO open interest -- OI exists only for F&O):
    datetime (IST, tz-aware), open, high, low, close, volume

Design highlights
-----------------
* Single-threaded. ~0.8s sleep between every API call (<100/min).
* Respects the 1000-candle/request cap via breeze_utils.fetch_historical_chunked.
* Checkpoint/resume that survives ANY interruption (laptop closed, network drop,
  daily call cap, crash):
    - Work is split into chunks (1minute -> per calendar month, 1day -> per year).
    - Each downloaded chunk is written to its own part-file under a hidden
      .parts/ dir using temp-then-rename (an interrupted write cannot corrupt
      anything), then recorded in data/progress.json.
    - On startup the progress file is read and every completed chunk is skipped,
      so already-saved data is never re-downloaded.
    - The single per-asset Parquet is (re)assembled from the part-files with a
      temp-then-replace write, so the final file is always atomic and complete.
* Daily call budget: tracks calls/day; when close to 5,000 it checkpoints and
  exits cleanly. Re-run the next day (budget resets) to continue.

Run (one interval at a time -- see the commands printed at the end):
    python src/downloader.py daily   # 1day  -> data/raw/daily/
    python src/downloader.py 1min    # 1minute -> data/raw/1min/
    python src/downloader.py both    # both (default)
    python src/downloader.py check   # print resume summary only, no API calls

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
from tqdm import tqdm

from breeze_utils import connect, fetch_historical_chunked

# ---------------------------------------------------------------------------
# Single toggle.
# ---------------------------------------------------------------------------
TEST_MODE = False   # True -> pull only the last 1 trading day per asset (cheap check)

# ---------------------------------------------------------------------------
# Configuration.
# ---------------------------------------------------------------------------
PRODUCT = "cash"
EXCHANGE = "NSE"
IST = "Asia/Kolkata"
SCHEMA_COLS = ["datetime", "open", "high", "low", "close", "volume"]

# Inclusive end of the pull window (end of day so the 31st's bars are included).
END_DT = datetime(2026, 5, 31, 23, 59, 59, tzinfo=timezone.utc)
END_DATE_LABEL = "2026-05-31"

SLEEP_SECONDS = 0.8           # between every API call -> <100/min
DAILY_CALL_LIMIT = 5000       # Breeze historical daily cap
DAILY_CALL_SAFETY = 4800      # stop a bit early so one more chunk can't overshoot
# Conservative per-chunk call estimates (1minute month ~= 16 sub-chunks of 2 days).
EST_CALLS_PER_CHUNK = {"1minute": 16, "1day": 2}

# Network resilience: retry the SAME chunk on a network/connection failure, and
# pause the whole run cleanly after this many consecutive failed attempts so we
# never mark network-failed chunks complete.
NETWORK_STRIKE_LIMIT = 3
NETWORK_RETRY_BACKOFF = 5     # seconds to wait before retrying a failed chunk

# All paths anchored to the project root (parent of src/) so they resolve no
# matter where the script is launched from. data/ is unchanged from before the
# reorg, so already-downloaded data and resume state are picked up as-is.
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
RAW_DIRS = {"1minute": DATA_DIR / "raw" / "1min", "1day": DATA_DIR / "raw" / "daily"}
INSTRUMENTS_JSON = ROOT / "config" / "instruments_resolved.json"
DEPTH_CSV = ROOT / "config" / "depth_summary.csv"

# Progress + part files are namespaced by mode so a TEST run never blocks or
# pollutes a real full run (they use different files/dirs entirely).
_SUFFIX = ".test" if TEST_MODE else ""
PROGRESS_PATH = DATA_DIR / f"progress{_SUFFIX}.json"
PARTS_DIRNAME = f".parts{_SUFFIX}"

START_FIELD = {"1minute": "earliest_1min", "1day": "earliest_1day"}


class DailyCapReached(Exception):
    """Raised to unwind cleanly when the daily call budget is exhausted."""


class NetworkDown(Exception):
    """Raised to pause cleanly when the connection appears to be down."""


# ---------------------------------------------------------------------------
# Inputs.
# ---------------------------------------------------------------------------

def load_assets() -> list[dict]:
    """Found assets joined with their per-interval start dates."""
    if not INSTRUMENTS_JSON.exists():
        raise SystemExit(f"{INSTRUMENTS_JSON} not found -- run instruments.py first.")
    if not DEPTH_CSV.exists():
        raise SystemExit(f"{DEPTH_CSV} not found -- run depth_scan.py first.")

    instruments = json.load(open(INSTRUMENTS_JSON))
    depth = pd.read_csv(DEPTH_CSV, dtype=str).set_index("stock_code")

    assets = []
    for name, info in instruments.items():
        if info.get("status") != "found" or not info.get("stock_code"):
            continue
        code = info["stock_code"]
        row = depth.loc[code] if code in depth.index else None
        assets.append({
            "name": name,
            "stock_code": code,
            "earliest_1min": (row["earliest_1min"] if row is not None else None),
            "earliest_1day": (row["earliest_1day"] if row is not None else None),
        })
    if not assets:
        raise SystemExit("No found assets to download.")
    return assets


# ---------------------------------------------------------------------------
# Progress file (atomic).
# ---------------------------------------------------------------------------

def load_progress() -> dict:
    if PROGRESS_PATH.exists():
        return json.load(open(PROGRESS_PATH))
    return {"completed": {"1minute": {}, "1day": {}}, "calls": {}}


def save_progress(progress: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PROGRESS_PATH.with_suffix(PROGRESS_PATH.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(progress, f, indent=2)
    os.replace(tmp, PROGRESS_PATH)


def chunk_done(progress, interval, code, chunk_id) -> bool:
    return chunk_id in progress["completed"].get(interval, {}).get(code, [])


def mark_chunk_done(progress, interval, code, chunk_id) -> None:
    by_code = progress["completed"].setdefault(interval, {}).setdefault(code, [])
    if chunk_id not in by_code:
        by_code.append(chunk_id)


# ---------------------------------------------------------------------------
# Chunk windows.
# ---------------------------------------------------------------------------

def _utc(y, m, d, hh=0, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)


def chunk_windows(interval: str, start: datetime, end: datetime):
    """Yield (chunk_id, win_start, win_end) checkpoint windows.

    1minute -> one calendar month per chunk; 1day -> one calendar year.
    """
    if interval == "1minute":
        cur = _utc(start.year, start.month, 1)
        while cur <= end:
            nxt = _utc(cur.year + 1, 1, 1) if cur.month == 12 else _utc(cur.year, cur.month + 1, 1)
            win_start = max(cur, start)
            win_end = min(nxt - timedelta(seconds=1), end)
            yield f"{cur.year}-{cur.month:02d}", win_start, win_end
            cur = nxt
    elif interval == "1day":
        cur = _utc(start.year, 1, 1)
        while cur <= end:
            nxt = _utc(cur.year + 1, 1, 1)
            win_start = max(cur, start)
            win_end = min(nxt - timedelta(seconds=1), end)
            yield f"{cur.year}", win_start, win_end
            cur = nxt
    else:
        raise ValueError(interval)


def parse_start(value: str | None) -> datetime | None:
    if not value or str(value).lower() in ("nan", "none", ""):
        return None
    dt = pd.to_datetime(value).to_pydatetime()
    return _utc(dt.year, dt.month, dt.day)  # date floor, UTC-tagged (IST wall-clock)


def windows_for(interval: str, asset: dict) -> list[tuple] | None:
    """The checkpoint windows for one asset/interval (None if no start date)."""
    start = parse_start(asset[START_FIELD[interval]])
    if start is None:
        return None
    if TEST_MODE:
        # Cheap validation: just the last trading day in the window.
        return [("TEST", END_DT - timedelta(days=6), END_DT)]
    return list(chunk_windows(interval, start, END_DT))


def asset_chunk_counts(progress: dict, interval: str, asset: dict) -> tuple[int, int]:
    """(done_chunks, total_chunks) for one asset/interval -- reporting only."""
    windows = windows_for(interval, asset)
    if not windows:
        return 0, 0
    code = asset["stock_code"]
    done = sum(1 for cid, _, _ in windows if chunk_done(progress, interval, code, cid))
    return done, len(windows)


# ---------------------------------------------------------------------------
# Transform + Parquet I/O.
# ---------------------------------------------------------------------------

def to_frame(rows: list[dict]) -> pd.DataFrame:
    """Normalise raw Breeze bars to the cash schema (IST tz-aware datetime)."""
    if not rows:
        return pd.DataFrame(columns=SCHEMA_COLS)
    df = pd.DataFrame(rows)
    df["datetime"] = pd.to_datetime(df["datetime"]).dt.tz_localize(IST)
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df.get(c), errors="coerce")
    df["volume"] = pd.to_numeric(df.get("volume"), errors="coerce").fillna(0).astype("int64")
    return df[SCHEMA_COLS]


def parts_dir(interval: str, code: str) -> Path:
    return RAW_DIRS[interval] / PARTS_DIRNAME / code


def write_part(interval: str, code: str, chunk_id: str, df: pd.DataFrame) -> None:
    """Atomically write one chunk's data to its own part-file."""
    pdir = parts_dir(interval, code)
    pdir.mkdir(parents=True, exist_ok=True)
    path = pdir / f"{chunk_id}.parquet"
    tmp = path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def assemble_final(interval: str, code: str) -> pd.DataFrame | None:
    """Rebuild the single per-asset Parquet from its part-files (atomic)."""
    pdir = parts_dir(interval, code)
    parts = sorted(pdir.glob("*.parquet")) if pdir.exists() else []
    if not parts:
        return None
    df = pd.concat((pd.read_parquet(p) for p in parts), ignore_index=True)
    df = (df.drop_duplicates(subset="datetime")
            .sort_values("datetime")
            .reset_index(drop=True))
    final = RAW_DIRS[interval] / f"{code}.parquet"
    tmp = final.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, final)
    return df


# ---------------------------------------------------------------------------
# Per-asset download.
# ---------------------------------------------------------------------------

def process_asset(breeze, interval: str, asset: dict, progress: dict, state: dict,
                  idx: int, n_assets: int) -> None:
    code = asset["stock_code"]
    name = asset["name"]
    windows = windows_for(interval, asset)
    if not windows:
        print(f"[{idx}/{n_assets}] {code} ({interval}): no start date -- skipping.")
        return

    total = len(windows)
    done_before = sum(1 for cid, _, _ in windows
                      if chunk_done(progress, interval, code, cid))
    resume_at = min(done_before + 1, total)
    print(f"[{idx}/{n_assets}] Now downloading: {code} ({interval}) "
          f"— chunk {resume_at} of {total}")

    today = date.today().isoformat()
    processed_any = False

    bar = tqdm(total=total, initial=done_before, desc=f"{code} {interval}",
               unit="chunk", leave=False)
    bar.set_postfix(calls=f"{state['calls_today']}/{DAILY_CALL_SAFETY}")
    def _count():
        state["calls_today"] += 1

    try:
        for chunk_id, win_start, win_end in windows:
            if chunk_done(progress, interval, code, chunk_id):
                continue  # already saved -- never re-downloaded

            # Retry the SAME chunk on network failure; only break out once the
            # API actually responded (so we never mark a network-failed chunk
            # done). A network error never advances to mark_chunk_done.
            while True:
                # Daily budget guard -- stop before a chunk could push us over.
                if state["calls_today"] + EST_CALLS_PER_CHUNK[interval] > DAILY_CALL_SAFETY:
                    progress["calls"][today] = state["calls_today"]
                    save_progress(progress)
                    raise DailyCapReached(
                        f"~{state['calls_today']} calls today; pausing before {code} "
                        f"{interval} chunk {chunk_id}."
                    )

                rows, errors, net_errors = fetch_historical_chunked(
                    breeze,
                    interval=interval,
                    from_dt=win_start,
                    to_dt=win_end,
                    stock_code=code,
                    exchange_code=EXCHANGE,
                    product_type=PRODUCT,
                    sleep=SLEEP_SECONDS,
                    on_call=_count,
                )

                if net_errors:
                    # Network/connection failure -- do NOT mark complete.
                    state["net_strikes"] += 1
                    progress["calls"][today] = state["calls_today"]
                    save_progress(progress)  # persist call count only
                    if state["net_strikes"] >= NETWORK_STRIKE_LIMIT:
                        raise NetworkDown(
                            f"{state['net_strikes']} consecutive network failures "
                            f"(last: {code} {interval} chunk {chunk_id})."
                        )
                    tqdm.write(
                        f"    ! network error on {code} {interval} {chunk_id} "
                        f"(strike {state['net_strikes']}/{NETWORK_STRIKE_LIMIT}) "
                        f"— NOT marked complete; retrying in {NETWORK_RETRY_BACKOFF}s..."
                    )
                    time.sleep(NETWORK_RETRY_BACKOFF)
                    continue  # retry the same chunk

                # The API responded (possibly with a legit empty period).
                state["net_strikes"] = 0
                df = to_frame(rows)

                if TEST_MODE and not df.empty:
                    # keep only the most recent trading day
                    last_day = df["datetime"].dt.date.max()
                    df = df[df["datetime"].dt.date == last_day].reset_index(drop=True)

                if not df.empty:
                    write_part(interval, code, chunk_id, df)

                mark_chunk_done(progress, interval, code, chunk_id)
                progress["calls"][today] = state["calls_today"]
                save_progress(progress)
                processed_any = True

                bar.update(1)
                bar.set_postfix(calls=f"{state['calls_today']}/{DAILY_CALL_SAFETY}")

                if errors:  # non-network anomalies on an otherwise-complete chunk
                    tqdm.write(f"    {code} {interval} {chunk_id}: {len(df)} rows "
                               f"({len(errors)} chunk notes, first: {errors[0]})")
                break  # chunk done -> next chunk
    finally:
        bar.close()

    # (Re)assemble the single per-asset Parquet from parts.
    final_path = RAW_DIRS[interval] / f"{code}.parquet"
    if processed_any or not final_path.exists():
        df = assemble_final(interval, code)
    else:
        df = pd.read_parquet(final_path, columns=["datetime"])

    calls = f"calls today {state['calls_today']}/{DAILY_CALL_SAFETY}"
    if df is None or df.empty:
        print(f"  ✓ {name} [{interval}]: 0 rows | {calls}")
    else:
        print(f"  ✓ {name} [{interval}]: {len(df):,} rows | "
              f"{df['datetime'].min()} -> {df['datetime'].max()} | {calls}")


# ---------------------------------------------------------------------------
# Main.
# ---------------------------------------------------------------------------

def select_intervals(arg: str) -> list[str]:
    if arg in ("daily", "1day"):
        return ["1day"]
    if arg in ("1min", "1minute"):
        return ["1minute"]
    if arg in ("both", "check"):
        return ["1day", "1minute"]  # daily first (fast), then 1-minute
    raise SystemExit(f"Unknown argument '{arg}'. Use: daily | 1min | both | check")


def main() -> None:
    arg = sys.argv[1] if len(sys.argv) > 1 else "both"
    check_only = arg == "check"   # print the resume summary, make no API calls
    intervals = select_intervals(arg)

    for iv in intervals:
        RAW_DIRS[iv].mkdir(parents=True, exist_ok=True)

    assets = load_assets()
    progress = load_progress()
    today = date.today().isoformat()
    state = {"calls_today": progress["calls"].get(today, 0), "net_strikes": 0}

    mode = "TEST (last 1 trading day per asset)" if TEST_MODE else f"FULL (through {END_DATE_LABEL})"
    print(f"Downloader mode: {mode}")
    print(f"Intervals: {intervals} | assets: {len(assets)} | "
          f"calls used today: {state['calls_today']}/{DAILY_CALL_SAFETY}")

    # ---- resume summary (from progress.json) ----
    print("\nResume state:")
    total_tasks = completed_tasks = 0
    for interval in intervals:
        iv_done = 0
        for asset in assets:
            done, total = asset_chunk_counts(progress, interval, asset)
            total_tasks += 1
            if total > 0 and done >= total:
                completed_tasks += 1
                iv_done += 1
        print(f"  {interval:<8}: {iv_done}/{len(assets)} assets complete")
    remaining = total_tasks - completed_tasks
    print(f"  overall : {completed_tasks}/{total_tasks} asset-tasks complete, "
          f"{remaining} remaining\n")

    if check_only:
        print("Check mode: paths resolved and progress.json read successfully; "
              "no Breeze connection or download performed.")
        return

    breeze = connect()
    print("Connected to Breeze.\n")

    try:
        for interval in intervals:
            print(f"=== {interval} ===")
            for idx, asset in enumerate(assets, start=1):
                process_asset(breeze, interval, asset, progress, state, idx, len(assets))
            print()
    except DailyCapReached as stop:
        print(f"\nDaily call budget reached: {stop}")
        print("Progress checkpointed. Re-run the SAME command tomorrow (the cap "
              "resets daily) to resume exactly where this left off.")
        return
    except NetworkDown as stop:
        print(f"\n⚠ Network appears to be DOWN: {stop}")
        print("No incomplete data was saved or marked complete. Check your "
              "internet connection, then re-run the SAME command to resume — "
              "the failed chunk(s) will be retried, nothing is re-downloaded.")
        return

    progress["calls"][today] = state["calls_today"]
    save_progress(progress)
    print(f"Done. Calls used today: {state['calls_today']}.")


if __name__ == "__main__":
    main()
