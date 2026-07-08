"""Probe how far back ICICI Breeze 1-minute historical data goes.

Runs two scans and reports the earliest date that returns data for each:

  1. NIFTY index (cash / NSE) -- scans backwards year by year to find the
     start of the continuous index history.
  2. A sample past NIFTY option expiry (options / NFO) -- a specific option
     contract only has data in the weeks leading up to its expiry, so this
     scans backwards from the expiry date to find how early that contract's
     1-minute data is available.

Nothing is downloaded/saved here; this is purely a depth probe so you can see
the real data availability before we build the bulk downloader.

Credentials are read from .env via credentials.get_credentials() -- never
hardcoded.

NOTE: edit the OPTION_* constants below to point at a real PAST Nifty option
expiry/strike/right that you know existed, otherwise the options scan will
(correctly) report "no data" for a contract that never traded.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from breeze_connect import BreezeConnect

from credentials import get_credentials

# ---------------------------------------------------------------------------
# Probe configuration -- tweak these freely.
# ---------------------------------------------------------------------------

INTERVAL = "1minute"

# Index (cash) probe -------------------------------------------------------
INDEX_STOCK_CODE = "NIFTY"
INDEX_EXCHANGE = "NSE"
# Scan from this year up to the current year, oldest first.
INDEX_FIRST_YEAR = 2010

# Option probe -------------------------------------------------------------
# >>> Set these to a real PAST Nifty option expiry you want to test. <<<
OPTION_STOCK_CODE = "NIFTY"
OPTION_EXCHANGE = "NFO"
OPTION_EXPIRY = "2025-12-30"   # a past monthly expiry (YYYY-MM-DD)
OPTION_STRIKE = "24000"        # strike that was near-the-money around then
OPTION_RIGHT = "call"          # "call" or "put"
# How many days before expiry to probe (oldest first).
OPTION_DAYS_BEFORE = [180, 120, 90, 60, 45, 30, 21, 14, 7, 3]

# A small probe window (calendar days) -- wide enough to span a trading day
# or two without tripping the API's per-request limit for 1-minute data.
WINDOW_DAYS = 5

# Polite pause between API calls so we don't hit rate limits.
SLEEP_BETWEEN_CALLS = 0.5


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def iso(dt: datetime) -> str:
    """Breeze expects ISO-8601 with a trailing Z, e.g. 2024-01-01T07:00:00.000Z."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


@dataclass
class ProbeResult:
    label: str
    from_date: str
    to_date: str
    rows: int
    first_ts: str | None
    error: str | None


def run_probe(
    breeze: BreezeConnect,
    *,
    label: str,
    from_dt: datetime,
    to_dt: datetime,
    product_type: str,
    exchange_code: str,
    stock_code: str,
    expiry_date: str = "",
    strike_price: str = "",
    right: str = "",
) -> ProbeResult:
    """Run a single historical-data call and summarise what came back."""
    from_s, to_s = iso(from_dt), iso(to_dt)
    try:
        resp = breeze.get_historical_data_v2(
            interval=INTERVAL,
            from_date=from_s,
            to_date=to_s,
            stock_code=stock_code,
            exchange_code=exchange_code,
            product_type=product_type,
            expiry_date=expiry_date,
            right=right,
            strike_price=strike_price,
        )
    except Exception as exc:  # network / library errors
        return ProbeResult(label, from_s, to_s, 0, None, f"exception: {exc}")

    if not isinstance(resp, dict):
        return ProbeResult(label, from_s, to_s, 0, None, f"unexpected response: {resp!r}")

    # Breeze returns {"Success": [...], "Status": 200, "Error": None}
    if resp.get("Error"):
        return ProbeResult(label, from_s, to_s, 0, None, str(resp["Error"]))

    data = resp.get("Success") or []
    rows = len(data)
    first_ts = data[0].get("datetime") if rows else None
    return ProbeResult(label, from_s, to_s, rows, first_ts, None)


def print_result(r: ProbeResult) -> None:
    window = f"{r.from_date[:10]} -> {r.to_date[:10]}"
    if r.error:
        print(f"  [{window}] ERROR: {r.error}")
    elif r.rows:
        print(f"  [{window}] {r.rows:>5} rows | first bar: {r.first_ts}")
    else:
        print(f"  [{window}]     0 rows (no data)")


# ---------------------------------------------------------------------------
# Scans
# ---------------------------------------------------------------------------

def scan_index(breeze: BreezeConnect) -> ProbeResult | None:
    """Year-by-year backward scan for the start of NIFTY index history."""
    print(f"\n=== NIFTY index ({INDEX_EXCHANGE}, cash, {INTERVAL}) ===")
    current_year = datetime.now(timezone.utc).year
    earliest_hit: ProbeResult | None = None

    # Oldest year first -> the first year that returns data is the depth.
    for year in range(INDEX_FIRST_YEAR, current_year + 1):
        # Probe an early-January window; markets are open early in the year.
        from_dt = datetime(year, 1, 1, tzinfo=timezone.utc)
        to_dt = from_dt + timedelta(days=WINDOW_DAYS + 5)
        r = run_probe(
            breeze,
            label=f"index {year}",
            from_dt=from_dt,
            to_dt=to_dt,
            product_type="cash",
            exchange_code=INDEX_EXCHANGE,
            stock_code=INDEX_STOCK_CODE,
        )
        print_result(r)
        if r.rows and earliest_hit is None:
            earliest_hit = r
        time.sleep(SLEEP_BETWEEN_CALLS)

    return earliest_hit


def scan_option(breeze: BreezeConnect) -> ProbeResult | None:
    """Backward scan from expiry for how early this option contract has data."""
    print(
        f"\n=== NIFTY option ({OPTION_EXCHANGE}, options, {INTERVAL}) "
        f"expiry={OPTION_EXPIRY} strike={OPTION_STRIKE} right={OPTION_RIGHT} ==="
    )
    expiry_dt = datetime.strptime(OPTION_EXPIRY, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    expiry_iso = iso(expiry_dt)
    earliest_hit: ProbeResult | None = None

    # Oldest offset first -> the first offset that returns data is the depth.
    for days in sorted(OPTION_DAYS_BEFORE, reverse=True):
        from_dt = expiry_dt - timedelta(days=days)
        to_dt = from_dt + timedelta(days=WINDOW_DAYS)
        r = run_probe(
            breeze,
            label=f"option -{days}d",
            from_dt=from_dt,
            to_dt=to_dt,
            product_type="options",
            exchange_code=OPTION_EXCHANGE,
            stock_code=OPTION_STOCK_CODE,
            expiry_date=expiry_iso,
            strike_price=OPTION_STRIKE,
            right=OPTION_RIGHT,
        )
        print_result(r)
        if r.rows and earliest_hit is None:
            earliest_hit = r
        time.sleep(SLEEP_BETWEEN_CALLS)

    return earliest_hit


def main() -> None:
    creds = get_credentials()
    breeze = BreezeConnect(api_key=creds.api_key)
    try:
        breeze.generate_session(
            api_secret=creds.secret_key, session_token=creds.session_token
        )
    except Exception as exc:
        raise SystemExit(
            f"Failed to start Breeze session: {exc}\n"
            "Your session token may be expired -- run `python login.py` to get "
            "a fresh one and update .env."
        )
    print("Connected to Breeze. Starting depth probe...")

    index_hit = scan_index(breeze)
    option_hit = scan_option(breeze)

    print("\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    if index_hit:
        print(f"NIFTY index : earliest data found at {index_hit.first_ts} "
              f"(from_date {index_hit.from_date[:10]})")
    else:
        print("NIFTY index : no data returned in any probed window.")

    if option_hit:
        print(f"NIFTY option: earliest data found at {option_hit.first_ts} "
              f"(from_date {option_hit.from_date[:10]}, "
              f"{OPTION_EXPIRY} {OPTION_STRIKE} {OPTION_RIGHT})")
    else:
        print("NIFTY option: no data returned -- check the OPTION_* constants "
              "point at a real expiry/strike/right.")
    print("=" * 70)


if __name__ == "__main__":
    main()
