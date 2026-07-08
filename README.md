# Indian Market Data Pipeline (ICICI Breeze)

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![API](https://img.shields.io/badge/API-ICICI%20Breeze-F26522)
![Data format](https://img.shields.io/badge/Data-Parquet-1E88E5)
![Status](https://img.shields.io/badge/Status-Research%20tooling-9E9E9E)

A set of Python scripts that download **historical Indian market data** — spot
indices/stocks, index futures, and index options — from the **ICICI Direct
Breeze API**, and save it as tidy [Parquet](https://parquet.apache.org/) files
for quantitative research and backtesting.

In plain terms: you give it your Breeze API login, and it downloads years of
1‑minute price history for Nifty, Bank Nifty and friends, contract by contract,
in a way that is safe to leave running overnight and can resume if it stops.

> **The data itself is NOT in this repository.** Market data is large and is
> yours to generate by running these scripts with your own account. This repo
> contains only the **code** and small **reference/plan files** (instrument
> codes, expiry calendars, download manifests, summary spreadsheets). Your
> credentials are never committed.

---

## Contents

- [What it downloads](#what-it-downloads)
- [Data coverage](#data-coverage)
- [Architecture](#architecture)
- [Prerequisites](#prerequisites)
- [Setup](#setup)
- [Running the pipelines](#running-the-pipelines)
- [Data format and layout](#data-format-and-layout)
- [Repository layout](#repository-layout)
- [Notes and caveats](#notes-and-caveats)

---

## What it downloads

| Pipeline | Instruments | Notes |
|---|---|---|
| **Spot / cash** | 12 assets — Nifty 50, Bank Nifty, FinNifty, Nifty Midcap Select, India VIX, Nifty IT, and stocks Reliance, HDFC Bank, Infosys, TCS, SBI, ICICI Bank | daily + 1‑minute; indices have no volume, stocks do |
| **Futures** | Nifty & Bank Nifty **monthly** futures | one file per contract, 1‑minute, with volume + open interest |
| **Options** | Nifty **weekly** options | calls + puts across a strike band, 1‑minute, with volume + open interest |

Everything is stored at a **1‑minute base grain** so any coarser timeframe
(5‑min, hourly, daily) can be derived later by resampling — you only download
once.

---

## Data coverage

What a full run produces:

- **Spot / cash — 12 assets.** Daily history goes back to roughly **2000**
  (e.g. Nifty 50 daily from 2000‑03); 1‑minute history goes back to **Jan 2011**;
  both run through **May 2026**. Indices carry no volume/open interest (an index
  is a computed level, not a traded instrument); the six stocks carry volume.
- **Futures — 370 monthly contracts** (185 Nifty + 185 Bank Nifty), covering
  **Jan 2011 → May 2026**, 1‑minute, with volume and open interest. Each contract
  holds roughly its ~3‑month trading life and ends on its expiry date; an
  `expiry_date` column identifies the contract. NSE's expiry weekday changed over
  time (Thursday historically, a Bank‑Nifty Wednesday spell in 2024, Tuesday from
  Sep 2025) — the calendars in `config/` capture the verified dates.
- **Options — Nifty weekly**, **39 weekly expiries Sep 2025 → May 2026** (the
  current Tuesday‑expiry regime). For each expiry the scripts pull a continuous
  strike band (±20 strikes around the price range the underlying actually traded
  during that contract's life), **both calls and puts**, 1‑minute, with volume and
  open interest. Files are grouped by expiry and labelled by strike and CE/PE.

Exact per‑file row counts and date ranges (for a completed run) are in
`reports/data_inventory.xlsx`, and a fuller written description is in
`reports/data_documentation.docx`.

---

## Architecture

```mermaid
flowchart LR
    ENV[".env<br/>API key · secret · token"]
    LOGIN["login.py<br/>daily session token"]
    API{{"ICICI Breeze API"}}
    SPOT["downloader.py<br/>spot: daily + 1-min"]
    FUT["futures_downloader.py<br/>monthly futures"]
    OPT["options_weekly_downloader.py<br/>weekly options"]
    CFG["config/<br/>instrument codes ·<br/>expiry calendars · manifests"]
    STORE[("Parquet<br/>data/raw/")]
    REP["reports/<br/>summaries + inventory"]

    ENV --> LOGIN --> API
    API --> SPOT
    API --> FUT
    API --> OPT
    CFG -. drives .-> FUT
    CFG -. drives .-> OPT
    SPOT --> STORE
    FUT --> STORE
    OPT --> STORE
    STORE --> REP
```

Credentials feed `login.py`, which produces the daily session token used to call
the Breeze API. Three downloaders pull spot, futures, and options; the futures
and options downloaders are driven by the reference plans in `config/`. All bars
land as Parquet under `data/raw/`, and `reports/` holds human‑readable summaries.

---

## Prerequisites

1. **An ICICI Direct account** with the **Breeze API** enabled, and a Breeze API
   *app* registered so you have an **API key** and **API secret**.
   Register/manage apps at <https://api.icicidirect.com/apiuser/home>.
2. **Python 3.10+** (developed on 3.12).
3. The Python packages listed below.

---

## Setup

### 1. Get the code and create a virtual environment

```bash
git clone <your-repo-url> quant-trading
cd quant-trading

python3 -m venv .venv
source .venv/bin/activate            # macOS/Linux  (Windows: .venv\Scripts\activate)
python -m pip install --upgrade pip
python -m pip install breeze-connect pandas pyarrow python-dotenv tqdm openpyxl
```

> **Tip (cloud‑synced folders):** if your project lives in a OneDrive/iCloud/
> Dropbox folder, put the virtual environment **outside** it (e.g. `~/quant_venv`)
> and call it with its full path, e.g. `~/quant_venv/bin/python src/...`.
> Cloud sync can evict the installed packages to "online‑only" and break imports.

### 2. Configure your credentials

Copy the template and fill in your own values:

```bash
cp .env.example .env
```

Then edit `.env`:

```bash
BREEZE_API_KEY=your_api_key_here
BREEZE_SECRET_KEY=your_api_secret_here
BREEZE_SESSION_TOKEN=            # filled in each day — see next step
```

> `.env` is **private**. It is listed in `.gitignore` and must never be
> committed or shared. Only `.env.example` (blank key names) is in the repo.

### 3. Generate your daily session token

The Breeze **session token expires every day**, so you refresh it before a
session:

```bash
python src/login.py
```

This prints a login URL. Open it in a browser, log in to ICICI Direct, and after
login the redirect URL contains an `apisession=...` value. Copy that value into
`.env` as `BREEZE_SESSION_TOKEN=...`. If downloads start failing with an
authentication error, your token has expired — just run `login.py` again and
paste the new value.

---

## Running the pipelines

Run these from the project root **with your virtual environment activated**.

**About `caffeinate -i`:** these downloads can run for hours (or days). On macOS,
prefixing a command with `caffeinate -i` keeps the Mac awake until the command
finishes, so it won't sleep mid‑download. (On Linux/Windows, omit it.)

**Everything is resume‑safe:** each pipeline checkpoints after every unit of work
and writes results to disk as it goes. If it stops for any reason — token
expiry, network drop, laptop sleep, crash — **just run the exact same command
again** and it continues, skipping whatever is already downloaded. Each pipeline
also has a `check` command that prints how much is done **without** making any
API calls.

### Spot (indices & stocks)

```bash
# Daily bars (fast)
caffeinate -i python src/downloader.py daily

# 1-minute bars (long)
caffeinate -i python src/downloader.py 1min

# Progress check (no API calls)
python src/downloader.py check
```

### Futures (Nifty & Bank Nifty monthly)

```bash
caffeinate -i python src/futures_downloader.py

# Progress check
python src/futures_downloader.py check
```

### Options (Nifty weekly)

```bash
caffeinate -i python src/options_weekly_downloader.py

# Progress check
python src/options_weekly_downloader.py check
```

> The futures and options downloaders are driven by the **reference plans** in
> `config/` (expiry calendars and strike‑band manifests), which are included in
> this repo. The helper scripts that build those plans (`src/futures_probe.py`,
> `src/options_manifest.py`, `src/options_weekly_manifest.py`,
> `config/instruments.py`, `src/depth_scan.py`) are also included if you want to
> regenerate or extend them.

---

## Data format and layout

- **Format:** Apache Parquet (columnar, compressed). Each file's `datetime`
  column is timezone‑aware (Asia/Kolkata). Rows are sorted by time with
  duplicate timestamps removed.
- **Base grain:** 1‑minute. Resample up to any coarser frequency as needed.
- **Folder layout** (created under `data/` when you run the scripts — not in the repo):

```text
data/raw/
  daily/    NIFTY.parquet, CNXBAN.parquet, ...            (spot, one per asset)
  1min/     NIFTY.parquet, ...                            (spot, one per asset)
  futures/
    NIFTY/   NIFTY_<expiry>.parquet
    CNXBAN/  CNXBAN_<expiry>.parquet
  options/
    NIFTY/<expiry>/NIFTY_<expiry>_<strike>_<CE|PE>.parquet
```

**Columns:** spot = `datetime, open, high, low, close, volume`; futures & options
add `open_interest`, an `expiry_date` column, and (options) `strike` and `right`
(CE/PE).

---

## Repository layout

```text
src/          all runnable scripts (login, downloaders, probes, shared utils)
config/       reference files — instrument codes, expiry calendars, download
              manifests (CSV/XLSX). Small, no secrets, safe to share.
reports/      summary spreadsheets/docs describing what the pipelines produce
.env.example  blank credential template (copy to .env and fill in)
.gitignore    keeps data/ and .env out of git
```

`data/` (downloaded market data) and `.env` (your credentials) are **git‑ignored
and never committed.**

---

## Notes and caveats

- **Not affiliated with ICICI Direct.** You need your own account and API app.
- **Respect the API limits.** The scripts are single‑threaded with a small pause
  between calls and pause cleanly near the daily request cap; re‑run the next day
  to continue.
- **This is research tooling, not investment advice.**
