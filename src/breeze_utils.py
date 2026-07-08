"""Shared helpers for the Breeze data scripts.

- load_security_master(): download + parse the ICICI security master.
- find_* / resolve_stock_code(): look codes up IN the master (never assumed).
- connect(): open a Breeze session from .env credentials.
- fetch_historical_chunked(): pull historical data respecting the v2 limit of
  max 1000 candles per request by splitting the range into chunks.

Credentials come from .env via credentials.py -- nothing here is hardcoded.
This module is deliberately NOT named config.py (that would shadow the
breeze_connect library's internal `import config`).
"""

from __future__ import annotations

import io
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pandas as pd

# Official ICICI Breeze security-master archive (public CDN file, not a
# credential). Same URL the breeze_connect library uses internally
# (breeze_connect.config.SECURITY_MASTER_URL).
SECURITY_MASTER_URL = "https://directlink.icicidirect.com/MotherAppMaster/SecurityMaster.zip"

# File inside the zip per exchange.
MASTER_FILES = {
    "nse": "NSEScripMaster.txt",
    "bse": "BSEScripMaster.txt",
    "nfo": "FONSEScripMaster.txt",
    "bfo": "FOBSEScripMaster.txt",
    "cdnse": "CDNSEScripMaster.txt",
    "mcx": "MCXScripMaster.txt",
}

# Series markers in the NSE master.
SERIES_INDEX = "0"      # spot indices (NIFTY 50, NIFTY BANK, INDIA VIX, ...)
SERIES_EQUITY = "EQ"    # ordinary equity shares

# Per-interval chunk size (calendar days) kept comfortably under the v2
# limit of 1000 candles/request. NSE session is ~375 one-minute bars/day.
#   1minute : 2 cal days  -> <=2 trading days -> ~750 candles
#   5minute : 10 cal days -> ~7 trading days  -> ~525 candles
#   30minute: 60 cal days -> ~43 trading days -> ~600 candles
#   1day    : 700 cal days-> ~500 trading days-> ~500 candles
INTERVAL_CHUNK_DAYS = {
    "1minute": 2,
    "5minute": 10,
    "30minute": 60,
    "1day": 700,
}

MAX_CANDLES = 1000
SLEEP_BETWEEN_CALLS = 0.4

# Substrings that identify a network/connection failure (DNS, unreachable,
# refused, reset, timeout, retries exhausted) as opposed to a genuine API
# response. Matched case-insensitively against the exception/error text.
NETWORK_ERROR_MARKERS = (
    "failed to resolve",
    "nameresolutionerror",
    "name resolution",
    "temporary failure in name resolution",
    "getaddrinfo",
    "network is unreachable",
    "no route to host",
    "connection refused",
    "connection aborted",
    "connection reset",
    "connection error",
    "newconnectionerror",
    "maxretryerror",
    "max retries exceeded",
    "read timed out",
    "timed out",
    "connecttimeout",
    "readtimeout",
    "remotedisconnected",
    "remote end closed connection",
)


def is_network_error(exc_or_msg) -> bool:
    """True if the exception/message looks like a network/connection failure.

    Network failures mean the request never got a real answer, so the caller
    must NOT treat the window as 'done'. A genuine API response (even an empty
    one) is not a network error.
    """
    # Type-based check (covers requests/urllib3/socket if available).
    if isinstance(exc_or_msg, BaseException):
        try:
            import socket
            import requests  # bundled with breeze-connect
            if isinstance(exc_or_msg, (requests.exceptions.ConnectionError,
                                       requests.exceptions.Timeout,
                                       socket.gaierror,
                                       socket.timeout)):
                return True
        except Exception:
            pass
    msg = str(exc_or_msg).lower()
    return any(marker in msg for marker in NETWORK_ERROR_MARKERS)


# ---------------------------------------------------------------------------
# Security master
# ---------------------------------------------------------------------------

def load_security_master(exchange: str = "nse") -> pd.DataFrame:
    """Download the security master and return a cleaned DataFrame.

    Column names in the raw file are quoted/space-padded (e.g. ' "ShortName"');
    we strip them so columns are plain: ShortName, ExchangeCode, CompanyName,
    Series, Token, etc.
    """
    exchange = exchange.lower()
    if exchange not in MASTER_FILES:
        raise ValueError(f"Unknown exchange '{exchange}'. Known: {list(MASTER_FILES)}")

    raw = urllib.request.urlopen(SECURITY_MASTER_URL, timeout=60).read()
    z = zipfile.ZipFile(io.BytesIO(raw))
    df = pd.read_csv(z.open(MASTER_FILES[exchange]), sep=",", engine="python", dtype=str)

    df.columns = [c.strip().strip('"') for c in df.columns]
    for col in ("ShortName", "ExchangeCode", "CompanyName", "Series"):
        if col in df.columns:
            df[col] = df[col].fillna("").str.strip().str.strip('"')
    return df


@dataclass
class Match:
    name: str            # friendly asset name we searched for
    short_name: str      # Breeze stock_code (ISEC ShortName)
    exchange_code: str   # exchange trading symbol
    company_name: str
    series: str


def find_index(df: pd.DataFrame, company_contains: str) -> Match | None:
    """Find a spot index by company-name substring within the index series."""
    pool = df[df["Series"] == SERIES_INDEX]
    needle = company_contains.upper()
    hits = pool[pool["CompanyName"].str.upper().str.contains(needle, regex=False, na=False)]
    if hits.empty:
        return None
    # Prefer an exact name match; otherwise the shortest containing name
    # (the bare index rather than a longer variant).
    exact = hits[hits["CompanyName"].str.upper() == needle]
    row = (exact if not exact.empty else
           hits.loc[[hits["CompanyName"].str.len().idxmin()]]).iloc[0]
    return Match("", row["ShortName"], row["ExchangeCode"], row["CompanyName"], row["Series"])


def find_equity(df: pd.DataFrame, exchange_code: str) -> Match | None:
    """Find an equity share by its exchange trading symbol (EQ series)."""
    pool = df[df["Series"] == SERIES_EQUITY]
    hits = pool[pool["ExchangeCode"].str.upper() == exchange_code.upper()]
    if hits.empty:
        return None
    row = hits.iloc[0]
    return Match("", row["ShortName"], row["ExchangeCode"], row["CompanyName"], row["Series"])


def resolve_stock_code(df: pd.DataFrame, *, index_name: str | None = None,
                       equity_code: str | None = None) -> str:
    """Return the Breeze stock_code (ShortName) for one asset, or raise."""
    m = find_index(df, index_name) if index_name else find_equity(df, equity_code)
    if m is None:
        raise SystemExit(
            f"Could not resolve {'index ' + index_name if index_name else 'equity ' + equity_code} "
            "in the security master."
        )
    return m.short_name


# ---------------------------------------------------------------------------
# Breeze session + historical data
# ---------------------------------------------------------------------------

def connect():
    """Open an authenticated Breeze session from .env credentials."""
    from breeze_connect import BreezeConnect  # lazy: heavy import + master download

    from credentials import get_credentials

    creds = get_credentials()
    breeze = BreezeConnect(api_key=creds.api_key)
    try:
        breeze.generate_session(
            api_secret=creds.secret_key, session_token=creds.session_token
        )
    except Exception as exc:
        raise SystemExit(
            f"Failed to start Breeze session: {exc}\n"
            "Your session token may be expired -- run `python login.py` for a "
            "fresh one and update .env."
        )
    return breeze


def iso(dt: datetime) -> str:
    """Breeze ISO-8601 with trailing Z, e.g. 2024-01-01T07:00:00.000Z."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_historical_chunked(
    breeze,
    *,
    interval: str,
    from_dt: datetime,
    to_dt: datetime,
    stock_code: str,
    exchange_code: str,
    product_type: str,
    expiry_date: str = "",
    strike_price: str = "",
    right: str = "",
    verbose: bool = False,
    sleep: float | None = None,
    on_call=None,
    network_abort_after: int = 2,
) -> tuple[list[dict], list[str], int]:
    """Fetch historical data over [from_dt, to_dt], chunked to stay under the
    1000-candle/request limit. Returns (rows, errors, network_errors).

    Rows are de-duplicated on 'datetime' and kept in chronological order.
    `network_errors` counts sub-requests that failed because of a network/
    connection problem (NOT a genuine empty API response). When it is > 0 the
    returned data for this window is INCOMPLETE and the caller must not treat
    the window as done.

    sleep               -- seconds to pause after each API call (default
                           SLEEP_BETWEEN_CALLS). Pass 0.8 to stay <~100/min.
    on_call             -- optional zero-arg callback, once per API request
                           (used by the downloader to track the daily call count).
    network_abort_after -- stop the window early after this many consecutive
                           network errors (avoids hammering a dead connection).
    """
    if interval not in INTERVAL_CHUNK_DAYS:
        raise ValueError(f"Unsupported interval '{interval}'.")
    chunk = timedelta(days=INTERVAL_CHUNK_DAYS[interval])
    slp = SLEEP_BETWEEN_CALLS if sleep is None else sleep

    rows: list[dict] = []
    seen: set[str] = set()
    errors: list[str] = []
    network_errors = 0
    consecutive_net = 0

    cursor = from_dt
    while cursor <= to_dt:
        window_end = min(cursor + chunk, to_dt)
        label = f"{cursor.date()}->{window_end.date()}"
        try:
            resp = breeze.get_historical_data_v2(
                interval=interval,
                from_date=iso(cursor),
                to_date=iso(window_end),
                stock_code=stock_code,
                exchange_code=exchange_code,
                product_type=product_type,
                expiry_date=expiry_date,
                right=right,
                strike_price=strike_price,
            )
        except Exception as exc:
            if on_call:
                on_call()
            if is_network_error(exc):
                network_errors += 1
                consecutive_net += 1
                errors.append(f"{label}: NETWORK error: {exc}")
                if consecutive_net >= network_abort_after:
                    break
            else:
                consecutive_net = 0
                errors.append(f"{label}: exception: {exc}")
            cursor = window_end + timedelta(seconds=1)
            time.sleep(slp)
            continue

        if on_call:
            on_call()

        if not isinstance(resp, dict):
            consecutive_net = 0
            errors.append(f"{label}: unexpected: {resp!r}")
        elif resp.get("Error"):
            # The API responded with an Error string. Usually a genuine
            # 'no data' message, but it can also wrap a connection failure.
            if is_network_error(resp["Error"]):
                network_errors += 1
                consecutive_net += 1
                errors.append(f"{label}: NETWORK error: {resp['Error']}")
                if consecutive_net >= network_abort_after:
                    break
            else:
                consecutive_net = 0
                errors.append(f"{label}: {resp['Error']}")
        else:
            consecutive_net = 0
            data = resp.get("Success") or []
            for bar in data:
                ts = bar.get("datetime")
                if ts not in seen:
                    seen.add(ts)
                    rows.append(bar)
            if verbose:
                print(f"    {label}: {len(data)} bars")

        cursor = window_end + timedelta(seconds=1)
        time.sleep(slp)

    return rows, errors, network_errors


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
