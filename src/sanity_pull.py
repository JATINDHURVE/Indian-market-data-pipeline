"""Sanity-check pull: last ~5 trading days of Nifty 50 1-minute cash data.

Resolves the Nifty 50 stock_code from the security master (not assumed),
fetches recent 1-minute bars (chunked under the 1000-candle limit), and prints
row count, first/last timestamps, and the first few rows so you can eyeball it.

Credentials are read from .env.
"""

from __future__ import annotations

from datetime import timedelta

import pandas as pd

from breeze_utils import (
    connect,
    fetch_historical_chunked,
    load_security_master,
    resolve_stock_code,
    utcnow,
)

INTERVAL = "1minute"
EXCHANGE = "NSE"
PRODUCT = "cash"
TRADING_DAYS = 5
# Look back ~10 calendar days to comfortably cover 5 trading days + weekend/holidays;
# we then trim to the most recent TRADING_DAYS distinct dates.
LOOKBACK_DAYS = 10
PREVIEW_ROWS = 8


def main() -> None:
    df = load_security_master("nse")
    stock_code = resolve_stock_code(df, index_name="NIFTY 50")
    print(f"Resolved Nifty 50 -> stock_code='{stock_code}' (exchange={EXCHANGE})")

    breeze = connect()
    print("Connected to Breeze.\n")

    to_dt = utcnow()
    from_dt = to_dt - timedelta(days=LOOKBACK_DAYS)
    print(f"Fetching {INTERVAL} {PRODUCT} bars {from_dt.date()} -> {to_dt.date()} ...")

    rows, errors, _net = fetch_historical_chunked(
        breeze,
        interval=INTERVAL,
        from_dt=from_dt,
        to_dt=to_dt,
        stock_code=stock_code,
        exchange_code=EXCHANGE,
        product_type=PRODUCT,
        verbose=True,
    )

    if errors:
        print("\nAPI returned errors on some chunks:")
        for e in errors:
            print(f"  - {e}")

    print(f"\nTotal rows: {len(rows)}")
    if not rows:
        print("No data returned. If this is unexpected, check the session token "
              "(run login.py) or market hours.")
        return

    frame = pd.DataFrame(rows)
    # Order chronologically and keep only the last TRADING_DAYS distinct dates.
    if "datetime" in frame.columns:
        frame = frame.sort_values("datetime").reset_index(drop=True)
        frame["_date"] = frame["datetime"].str[:10]
        keep_dates = sorted(frame["_date"].unique())[-TRADING_DAYS:]
        frame = frame[frame["_date"].isin(keep_dates)].reset_index(drop=True)
        print(f"Trimmed to last {TRADING_DAYS} trading days: {keep_dates}")
        print(f"Rows in window : {len(frame)}")
        print(f"First timestamp: {frame['datetime'].iloc[0]}")
        print(f"Last timestamp : {frame['datetime'].iloc[-1]}")

    cols = [c for c in ["datetime", "open", "high", "low", "close", "volume"]
            if c in frame.columns]
    print(f"\nFirst {PREVIEW_ROWS} rows:")
    with pd.option_context("display.max_columns", None, "display.width", 200):
        print(frame[cols].head(PREVIEW_ROWS).to_string(index=False))


if __name__ == "__main__":
    main()
