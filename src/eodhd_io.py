""" eodhd_io.py ----------- Round-trip helpers for EODHD daily and intraday OHLCV data between:
CSV <-> pandas DataFrame <-> polars DataFrame <-> SQLite
Also provides:
- Network fetch functions that call EODHD's REST API directly
- Database class: a caching SQLite wrapper that fetches from EODHD on demand when
  requested data is not already stored locally
- tips(): populate a table with n1 days before / n2 days after each tip date, for
  backtesting a tipping newsletter

Column contract (daily)
-----------------------
code str
timestamp int64 UTC unix epoch of official market open for that session
datetime datetime64[us] tz-naive UTC (time part is meaningful)
date object Python datetime.date (local exchange date)
op hi lo cl ac float64
vo int64 (0 for padded rows)

Column contract (intraday)
--------------------------
code str
timestamp int64 UTC unix epoch (from EODHD Timestamp column)
datetime datetime64[us] tz-naive UTC
local_date object Python datetime.date (date in exchange local timezone)
local_time str "HH:MM:SS" in exchange local timezone (added by add_local_time())
op hi lo cl float64 (no ac for intraday)
vo int64 (0 for padded rows)

SQLite storage --------------
timestamp INTEGER
datetime TEXT "YYYY-MM-DD HH:MM:SS"
date TEXT "YYYY-MM-DD" (daily)
local_date TEXT "YYYY-MM-DD" (intraday)
local_time TEXT "HH:MM:SS" (intraday, optional — added by add_local_time())
Primary key: (code, timestamp)
INSERT OR REPLACE — re-importing is idempotent.
"""
from __future__ import annotations

import io
import logging
import math
import pathlib
import re
import shutil
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Optional, Union
from zoneinfo import ZoneInfo

import exchange_calendars as ec
import pandas as pd
import polars as pl
import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
    wait_fixed,
)

import eodhd_share

# Set up logging
logging.basicConfig(level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s")

# ---------------------------------------------------------------------------
# Exchange reference table
# ---------------------------------------------------------------------------
# Keys are the EODHD exchange suffixes (without the dot).
# calendar: exchange_calendars name
# tz: IANA timezone name (for local_date / local_time derivation)
# open/close: local exchange times — documentation only; authoritative UTC
# open/close times always come from exchange_calendars at runtime.
#
# To add a new exchange, append one entry here.
EXCHANGE_INFO: dict[str, dict] = {
    "LSE": {"calendar": "XLON", "tz": "Europe/London", "open": time(8, 0), "close": time(16, 30)},
    "US": {"calendar": "XNYS", "tz": "America/New_York", "open": time(9, 30), "close": time(16, 0)},
    "AU": {"calendar": "XASX", "tz": "Australia/Sydney", "open": time(10, 0), "close": time(16, 0)},
}

# Default number of trading days to fetch when no date range is supplied.
# Keys are EODHD interval strings; value is number of trading days.
DEFAULT_N_DAYS: dict[str, int] = {"1d": 60, "1m": 5, "5m": 10, "1h": 20}

# Default n1 / n2 for tips() (trading days before / after tip date).
DEFAULT_N1: int = 20
DEFAULT_N2: int = 20

# Flat slippage assumption for update_outcomes(), applied against the
# trader on both legs (buys cost more, sells receive less). Deliberately a
# parameter on _apply_slippage() rather than hardcoded inside it, so a
# future volume-conditioned model can be substituted per-call later --
# see doc/DESIGN_DECISIONS.md, "outcomes table schema".
DEFAULT_SLIPPAGE_BPS: float = 10

# CHANGED (2026-11-21): which outcomes trigger rules are in force, recorded in
# each analysis extract's extract_info (key outcomes_rules) so results can say
# which rules they were computed under. Add a dated clause when a rule changes.
OUTCOMES_RULES = (
    "2026-11-21 entry bar: an entry from above (bar opened above "
    "entry_zone_high) takes a target exit on the entry bar only if the bar "
    "closed at/above the target, filled at the target, never the open"
)

# Columns EODHD's CSV responses must contain. Shared between the network
# fetch path (_eodhd_fetch_csv, validated as soon as the HTTP response comes
# back) and the file-based path (csv2pandas_daily/csv2pandas_intraday).
DAILY_CSV_COLUMNS = {"Date", "Open", "High", "Low", "Close", "Adjusted_close", "Volume"}
INTRADAY_CSV_COLUMNS = {"Timestamp", "Open", "High", "Low", "Close", "Volume"}

# Cache open exchange_calendars objects (relatively expensive to construct)
_calendar_cache: dict[str, ec.ExchangeCalendar] = {}


def _get_calendar(suffix: str) -> ec.ExchangeCalendar:
    info = EXCHANGE_INFO[suffix]
    name = info["calendar"]
    if name not in _calendar_cache:
        _calendar_cache[name] = ec.get_calendar(name)
    return _calendar_cache[name]


def _suffix(code: str) -> str:
    """Extract exchange suffix from EODHD code, e.g. 'ANTO.LSE' -> 'LSE'."""
    parts = code.rsplit(".", 1)
    if len(parts) != 2 or parts[1] not in EXCHANGE_INFO:
        raise ValueError(
            f"Cannot determine exchange from code '{code}'. "
            f"Known suffixes: {list(EXCHANGE_INFO)}"
        )
    return parts[1]


def _session_open_ts(cal: ec.ExchangeCalendar, session: pd.Timestamp) -> int:
    """Return the UTC unix epoch of the market open for a given session."""
    return int(cal.schedule.loc[session, "open"].timestamp())


def _n_sessions_before(cal: ec.ExchangeCalendar, ref_date: date, n: int) -> date:
    """Return the session date that is n trading days before ref_date (inclusive).
    n=0 returns ref_date itself (start == end == today for n_days=1).
    """
    if n == 0:
        return ref_date
    ref_ts = pd.Timestamp(ref_date)
    lookback = cal.sessions_in_range(ref_ts - pd.Timedelta(days=n * 3), ref_ts)
    if len(lookback) < n + 1:
        return lookback[0].date()
    return lookback[-(n + 1)].date()


# ---------------------------------------------------------------------------
# SQLite DDL
# ---------------------------------------------------------------------------
_DDL_DAILY = """
CREATE TABLE IF NOT EXISTS {tablename} (
    code TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    datetime TEXT NOT NULL,
    date TEXT NOT NULL,
    op REAL,
    hi REAL,
    lo REAL,
    cl REAL,
    ac REAL,
    vo INTEGER,
    PRIMARY KEY (code, timestamp)
);
"""

_DDL_INTRADAY = """
CREATE TABLE IF NOT EXISTS {tablename} (
    code TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    datetime TEXT NOT NULL,
    local_date TEXT NOT NULL,
    local_time TEXT NOT NULL,
    op REAL,
    hi REAL,
    lo REAL,
    cl REAL,
    vo INTEGER,
    PRIMARY KEY (code, timestamp)
);
"""

_INSERT_DAILY = """
INSERT OR REPLACE INTO {tablename} (code, timestamp, datetime, date, op, hi, lo, cl, ac, vo)
VALUES (:code, :timestamp, :datetime, :date, :op, :hi, :lo, :cl, :ac, :vo);
"""

_INSERT_INTRADAY = """
INSERT OR REPLACE INTO {tablename} (
    code, timestamp, datetime, local_date, local_time, op, hi, lo, cl, vo
)
VALUES (:code, :timestamp, :datetime, :local_date, :op, :hi, :lo, :cl, :vo);
"""


# ---------------------------------------------------------------------------
# Shared private helpers
# ---------------------------------------------------------------------------

def _parse_ohlcv(df: pd.DataFrame, has_ac: bool) -> pd.DataFrame:
    """Rename and cast the common OHLCV columns."""
    rename = {"Open": "op", "High": "hi", "Low": "lo", "Close": "cl", "Volume": "vo"}
    if has_ac:
        rename["Adjusted_close"] = "ac"
    df = df.rename(columns=rename)
    for col in ["op", "hi", "lo", "cl"] + (["ac"] if has_ac else []):
        df[col] = df[col].astype("float64")
    df["vo"] = pd.to_numeric(df["vo"], errors="coerce").fillna(0).astype("int64")
    return df


def _interval_to_freq(interval: str) -> str:
    """Convert EODHD interval string to a pandas frequency alias."""
    interval = interval.strip().lower()
    if interval.endswith("m"):
        return f"{interval[:-1]}min"
    if interval.endswith("h"):
        return f"{interval[:-1]}h"
    raise ValueError(f"Unrecognised interval '{interval}'. Examples: '1m', '5m', '1h'")


def _is_intraday(interval: str) -> bool:
    return interval != "1d"


def _start_from_actual_dates(all_dates: list, end_date: date, n: int) -> date:
    """Given a sorted list of trading dates actually returned by EODHD, return the date
    that is n-1 positions before end_date (i.e. so that there are exactly n dates
    from start through end inclusive).
    Unlike _n_sessions_before(), this counts dates that EODHD actually provided —
    including half-days that exchange_calendars omits.
    If fewer than n dates are available, returns the earliest date.
    """
    trading_dates = sorted(d for d in set(all_dates) if d <= end_date)
    if not trading_dates:
        return end_date
    if len(trading_dates) <= n:
        return trading_dates[0]
    return trading_dates[-n]


# ---------------------------------------------------------------------------
# Retry logic for network requests
# ---------------------------------------------------------------------------

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
def _fetch_with_retry(url: str, **kwargs) -> requests.Response:
    """Fetch a URL with retry logic for transient failures. EODHD calls go
    through eodhd_share.get(), which keeps copytrade's share of the key free
    (eodhd_share.ReserveReached is a BaseException, so it isn't retried)."""
    return eodhd_share.get(url, **kwargs)


def _resource_snapshot() -> str:
    """Best-effort memory/disk snapshot for diagnostic logging on a failure
    path (never called on the successful path -- no per-call overhead).
    /proc/meminfo is Linux-only; falls back to disk-only elsewhere (e.g. a
    macOS test run) rather than raising.
    """
    parts = []
    try:
        meminfo = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, val = line.split(":", 1)
                meminfo[key] = val.strip()
        parts.append(
            f"mem_available={meminfo.get('MemAvailable', '?')} "
            f"swap_free={meminfo.get('SwapFree', '?')}"
        )
    except OSError:
        pass
    try:
        disk_free_gb = shutil.disk_usage("/").free / 1e9
        parts.append(f"disk_free={disk_free_gb:.2f}GB")
    except OSError:
        pass
    return " ".join(parts) if parts else "resource snapshot unavailable"


class _TransientEodhdResponse(ValueError):
    """Raised when EODHD returns 200 OK but the body isn't the CSV we asked
    for (e.g. a rate-limit/quota message returned without a 4xx/5xx status).
    Distinct from a plain ValueError so retry logic can target it precisely.
    """


class _NoIntradayData(ValueError):
    """Raised by csv2pandas_intraday() when EODHD returns a well-formed
    intraday response with zero data rows -- i.e. EODHD was actually asked
    and has nothing for this ticker/window. Distinct from a plain ValueError
    so tips() can record it as positive evidence in intraday_unavailable
    (see _load_bars_with_fallback()), rather than just logging and moving on.
    """


def _redact_token(url: str) -> str:
    return re.sub(r"api_token=[^&]+", "api_token=REDACTED", url)


# ---------------------------------------------------------------------------
# 1a. csv2pandas_daily
# ---------------------------------------------------------------------------

def csv2pandas_daily(code: str, csv_path: pathlib.Path) -> pd.DataFrame:
    """Read an EODHD daily CSV and return a tidy pandas DataFrame.
    - Derives timestamp from the official UTC market open for each session
      (via exchange_calendars).
    - Pads missing trading days with zero volume and prices carried forward
      from the most recent real bar.
    - Clips rows earlier than the calendar's coverage start and warns.
    Columns: code, timestamp, datetime, date, op, hi, lo, cl, ac, vo
    """
    suffix = _suffix(code)
    cal = _get_calendar(suffix)
    raw = pd.read_csv(csv_path)

    # Validate required columns
    if not DAILY_CSV_COLUMNS.issubset(raw.columns):
        missing = DAILY_CSV_COLUMNS - set(raw.columns)
        raise ValueError(f"Missing required columns in daily CSV: {missing}")

    raw = _parse_ohlcv(raw, has_ac=True)
    # EODHD daily CSV date column is ISO format YYYY-MM-DD
    raw["date"] = pd.to_datetime(raw["Date"], format="%Y-%m-%d").dt.date
    raw = raw.drop(columns=["Date"])

    # Clip rows earlier than calendar coverage and warn
    first_covered = cal.first_session.date()
    n_before = len(raw)
    raw = raw[raw["date"] >= first_covered].reset_index(drop=True)
    n_dropped = n_before - len(raw)
    if n_dropped > 0:
        logging.warning(
            f"{code}: dropped {n_dropped} row(s) dated before "
            f"{first_covered} (start of '{cal.name}' calendar coverage). "
            f"Earliest retained date: {raw['date'].min()}."
        )
    if raw.empty:
        raise ValueError(
            f"{code}: no rows remain after clipping to calendar coverage "
            f"starting {first_covered}."
        )

    # Build full set of trading sessions spanning the CSV date range
    first_date = pd.Timestamp(raw["date"].min())
    last_date = pd.Timestamp(raw["date"].max())
    sessions = cal.sessions_in_range(first_date, last_date)
    schedule = cal.schedule.loc[sessions]
    open_ts = [int(schedule.loc[s, "open"].timestamp()) for s in sessions]
    skeleton = pd.DataFrame({
        "date": [s.date() for s in sessions],
        "timestamp": open_ts,
        "datetime": pd.to_datetime(open_ts, unit="s", utc=True)
            .tz_localize(None).astype("datetime64[us]"),
    })
    merged = skeleton.merge(
        raw[["date", "op", "hi", "lo", "cl", "ac", "vo"]], on="date", how="left"
    )
    for col in ["op", "hi", "lo", "cl", "ac"]:
        merged[col] = merged[col].ffill()
    merged["vo"] = merged["vo"].fillna(0).astype("int64")
    merged["code"] = code
    merged["timestamp"] = merged["timestamp"].astype("int64")
    cols = ["code", "timestamp", "datetime", "date", "op", "hi", "lo", "cl", "ac", "vo"]
    rval = merged[cols].reset_index(drop=True)
    # code timestamp datetime date op hi lo cl ac vo
    # AAPL.US, <big int>, yyyy-mm-dd hh:mm:ss, yyyy-mm-dd, ...
    return rval


# ---------------------------------------------------------------------------
# 1b. csv2pandas_intraday
# ---------------------------------------------------------------------------

def csv2pandas_intraday(code: str, csv_path: pathlib.Path, interval: str) -> pd.DataFrame:
    """Read an EODHD intraday CSV and return a tidy pandas DataFrame.
    - Drops Gmtoffset column (always zero; UTC is authoritative).
    - Derives local_date from timestamp + exchange timezone.
    - Pads missing bars between first and last bar of each day with zero volume
      and prices carried forward from the most recent real bar.
    Columns: code, timestamp, datetime, local_date, op, hi, lo, cl, vo
    """
    suffix = _suffix(code)
    tz = ZoneInfo(EXCHANGE_INFO[suffix]["tz"])
    freq = _interval_to_freq(interval)
    raw = pd.read_csv(csv_path)

    # Validate required columns
    if not INTRADAY_CSV_COLUMNS.issubset(raw.columns):
        missing = INTRADAY_CSV_COLUMNS - set(raw.columns)
        raise ValueError(f"Missing required columns in intraday CSV: {missing}")

    # A response with the right header but zero data rows (e.g. EODHD has
    # no intraday history at all for this ticker/window -- a delisted
    # ticker with no ticker_aliases entry yet, or a too-new IPO) passed the
    # columns check above but would otherwise reach pd.concat([]) in the
    # padding loop below and fail with an opaque "No objects to
    # concatenate", several lines removed from the real cause.
    if raw.empty:
        raise _NoIntradayData(
            f"{code}: EODHD intraday response had the expected columns but "
            f"zero data rows (no intraday history for this ticker/window)."
        )

    # Check Gmtoffset
    if "Gmtoffset" in raw.columns and not (raw["Gmtoffset"] == 0).all():
        logging.warning(
            "Non-zero Gmtoffset detected in EODHD intraday data. Expected UTC (Gmtoffset=0)."
        )

    raw = _parse_ohlcv(raw, has_ac=False)
    raw["timestamp"] = raw["Timestamp"].astype("int64")
    raw["datetime"] = (
        pd.to_datetime(raw["timestamp"], unit="s", utc=True)
        .dt.tz_localize(None).astype("datetime64[us]")
    )
    raw["local_date"] = (
        pd.to_datetime(raw["timestamp"], unit="s", utc=True)
        .dt.tz_convert(str(tz)).dt.date
    )
    raw = raw.drop(columns=["Timestamp", "Gmtoffset", "Datetime"])

    freq_seconds = int(pd.tseries.frequencies.to_offset(freq).nanos // 10**9)
    days = sorted(raw["local_date"].unique())
    padded_frames = []
    for day in days:
        day_df = raw[raw["local_date"] == day].copy()
        first_ts = int(day_df["timestamp"].min())
        last_ts = int(day_df["timestamp"].max())
        slot_ts = list(range(first_ts, last_ts + 1, freq_seconds))
        grid = pd.DataFrame({
            "timestamp": slot_ts,
            "datetime": pd.to_datetime(slot_ts, unit="s", utc=True)
                .tz_localize(None).astype("datetime64[us]"),
            "local_date": day,
        })
        merged = grid.merge(
            day_df[["timestamp", "op", "hi", "lo", "cl", "vo"]], on="timestamp", how="left"
        )
        merged["vo"] = merged["vo"].fillna(0).astype("int64")
        padded_frames.append(merged)

    # ffill across the concatenated, chronologically-sorted result (not
    # per-day) so a day's leading gap (e.g. thin opening liquidity -- no
    # trade yet when the market opens) carries forward the previous
    # trading day's last real close, rather than staying NULL for having
    # nothing to fill from within that day alone. Only the very first bar
    # of a ticker's entire fetched history has nothing to carry from and
    # stays NaN -- see doc/DESIGN_DECISIONS.md, "outcomes only triggers on
    # real-volume bars" for why this is now a display/data-quality
    # concern, not a trigger-correctness one.
    result = pd.concat(padded_frames, ignore_index=True)
    for col in ["op", "hi", "lo", "cl"]:
        result[col] = result[col].ffill()
    result["code"] = code
    cols = ["code", "timestamp", "datetime", "local_date", "op", "hi", "lo", "cl", "vo"]
    rval = result[cols].reset_index(drop=True)
    # code timestamp datetime local_date op hi lo cl vo
    # AAPL.US, <big int>, yyyy-mm-dd hh:mm:ss, yyyy-mm-dd, ...
    return rval



# ---------------------------------------------------------------------------
# NEW: add_local_time()
# ---------------------------------------------------------------------------

def add_local_time(pdf: pd.DataFrame) -> pd.DataFrame:
    """Add a local_time column (str "HH:MM:SS") to an intraday pandas DataFrame.
    The timezone is derived from the exchange suffix found in the code column.
    All rows must share the same exchange suffix — raises ValueError otherwise.
    The column is inserted immediately after local_date.
    This function is intentionally separate from csv2pandas_intraday so that
    mixed-exchange DataFrames can be assembled by:
    1. Split by exchange suffix
    2. Call add_local_time() on each subset
    3. Concatenate the results
    Daily DataFrames are not supported (they have no meaningful intraday time).
    """
    if "local_date" not in pdf.columns:
        raise ValueError(
            "add_local_time() requires an intraday DataFrame "
            "(daily DataFrames have no local_time)."
        )
    suffixes = pdf["code"].apply(_suffix).unique()
    if len(suffixes) > 1:
        raise ValueError(
            f"add_local_time() found mixed exchange suffixes: {sorted(suffixes)}. "
            "Split by suffix, call add_local_time() on each subset, "
            "then concatenate."
        )
    tz_name = EXCHANGE_INFO[suffixes[0]]["tz"]
    tz = ZoneInfo(tz_name)
    local_dt = pd.to_datetime(pdf["timestamp"], unit="s", utc=True).dt.tz_convert(str(tz))
    pdf = pdf.copy()
    pdf["local_time"] = local_dt.dt.strftime("%H:%M:%S")
    # Insert local_time after local_date
    cols = list(pdf.columns)
    cols.remove("local_time")
    ld_pos = cols.index("local_date")
    cols.insert(ld_pos + 1, "local_time")
    return pdf[cols]


# ---------------------------------------------------------------------------
# 2. pandas2polars
# ---------------------------------------------------------------------------

def pandas2polars(pdf: pd.DataFrame) -> pl.DataFrame:
    """Convert a tidy pandas DataFrame (daily or intraday) to polars.
    datetime -> pl.Datetime("us")
    date/local_date -> pl.Date
    local_time -> pl.Time (if present), parsed from its "HH:MM:SS" string
    """
    if any(col in pdf.columns for col in ['date', 'local_date']):
        # "date" implies daily data,
        # "local_date" implies intraday data with datetime primary key and a local_date column
        # neither implies it's a tip with a tip_date column (string yyyy-mm-dd)
        # note: Polars' from_pandas() converts yyyy-mm-dd stirngs to type DATE automatically!
        date_col = "date" if "date" in pdf.columns else "local_date"
        pdf2 = pdf.copy()
        pdf2[date_col] = pdf2[date_col].apply(
            lambda d: datetime(d.year, d.month, d.day) if isinstance(d, date) else d
        )
        df = pl.from_pandas(pdf2)
        df = df.with_columns([
            pl.col("datetime").cast(pl.Datetime("us")),
            pl.col(date_col).cast(pl.Datetime("us")).cast(pl.Date),
            pl.col("timestamp").cast(pl.Int64),
            pl.col("vo").cast(pl.Int64),
        ])
        if "local_time" in df.columns:
            df = df.with_columns(pl.col("local_time").str.to_time("%H:%M:%S"))
    else:
        df = pl.from_pandas(pdf)
    return df


# ---------------------------------------------------------------------------
# 3. polars2pandas
# ---------------------------------------------------------------------------

def polars2pandas(df: pl.DataFrame) -> pd.DataFrame:
    """Convert a tidy polars DataFrame (daily or intraday) back to pandas.
    local_time (pl.Time, if present) needs no explicit handling here --
    to_pandas() already converts it to plain Python datetime.time objects,
    which pandas2sqlite() already knows how to write out.
    """
    pdf = df.to_pandas()
    date_col = "date" if "date" in pdf.columns else "local_date"
    pdf["datetime"] = pd.to_datetime(pdf["datetime"]).astype("datetime64[us]")
    pdf[date_col] = pd.to_datetime(pdf[date_col]).dt.date
    pdf["timestamp"] = pdf["timestamp"].astype("int64")
    pdf["vo"] = pdf["vo"].astype("int64")
    if "ac" in pdf.columns:
        base_cols = ["code", "timestamp", "datetime", "date", "op", "hi", "lo", "cl", "ac", "vo"]
    else:
        base_cols = ["code", "timestamp", "datetime", "local_date", "op", "hi", "lo", "cl", "vo"]
    # Preserve local_time if present
    if "local_time" in pdf.columns:
        ld_pos = base_cols.index("local_date")
        base_cols.insert(ld_pos + 1, "local_time")
    return pdf[base_cols].reset_index(drop=True)


# ---------------------------------------------------------------------------
# 4. pandas2sqlite
# ---------------------------------------------------------------------------

def pandas2sqlite(
    pdf: pd.DataFrame,
    db: Union[sqlite3.Connection, str, pathlib.Path],
    tablename: str,
) -> None:
    """Write a tidy pandas DataFrame (daily or intraday) to SQLite.
    Creates the table if it doesn't exist.
    Uses INSERT OR REPLACE so the operation is idempotent.
    local_time, if present, is a TEXT NOT NULL column (part of
    _DDL_INTRADAY). The ALTER TABLE ADD COLUMN below only fires for an
    intraday table created before local_time was part of that DDL --
    harmless/skipped for any table created fresh with the current schema.
    """
    is_daily = "date" in pdf.columns
    has_lt = "local_time" in pdf.columns
    ddl = _DDL_DAILY if is_daily else _DDL_INTRADAY
    _own = not isinstance(db, sqlite3.Connection)
    conn = sqlite3.connect(db) if _own else db
    try:
        conn.execute(ddl.format(tablename=tablename))

        if has_lt and not is_daily:
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({tablename})")}
            if "local_time" not in existing:
                conn.execute(f"ALTER TABLE {tablename} ADD COLUMN local_time TEXT")

        rows = []
        for row in pdf.itertuples(index=False):
            d = dict(row._asdict())
            d["datetime"] = row.datetime.strftime("%Y-%m-%d %H:%M:%S")
            if is_daily:
                d["date"] = (
                    row.date.strftime("%Y-%m-%d") if isinstance(row.date, date) else str(row.date)
                )
            else:
                d["local_date"] = (
                    row.local_date.strftime("%Y-%m-%d")
                    if isinstance(row.local_date, date)
                    else str(row.local_date)
                )
                if has_lt:
                    lt = row.local_time
                    # None (e.g. a null pl.Time round-tripped through
                    # polars2pandas) must stay SQL NULL, not become the
                    # literal string "None".
                    d["local_time"] = (
                        lt.strftime("%H:%M:%S") if isinstance(lt, time)
                        else None if lt is None
                        else str(lt)
                    )
            d["vo"] = int(row.vo)
            rows.append(d)

        # Build column list / placeholders from one source of truth,
        # so column count can never drift between the two halves.
        if is_daily:
            cols = ["code", "timestamp", "datetime", "date", "op", "hi", "lo", "cl", "ac", "vo"]
        elif has_lt:
            cols = [
                "code", "timestamp", "datetime", "local_date", "local_time",
                "op", "hi", "lo", "cl", "vo",
            ]
        else:
            cols = ["code", "timestamp", "datetime", "local_date", "op", "hi", "lo", "cl", "vo"]

        col_list = ", ".join(cols)
        placeholders = ", ".join(f":{c}" for c in cols)
        insert = f"INSERT OR REPLACE INTO {tablename} ({col_list}) VALUES ({placeholders});"

        conn.executemany(insert, rows)
        conn.commit()
    finally:
        if _own:
            conn.close()

# ---------------------------------------------------------------------------
# 5. sqlite2pandas
# ---------------------------------------------------------------------------

def sqlite2pandas(
    db: Union[sqlite3.Connection, str, pathlib.Path],
    tablename: str,
) -> pd.DataFrame:
    """Read a SQLite table back into a tidy pandas DataFrame."""
    _own = not isinstance(db, sqlite3.Connection)
    conn = sqlite3.connect(db) if _own else db
    try:
        pdf = pd.read_sql(f"SELECT * FROM {tablename}", conn)  # noqa: S608
    finally:
        if _own:
            conn.close()
    pdf["datetime"] = pd.to_datetime(pdf["datetime"]).astype("datetime64[us]")
    pdf["timestamp"] = pdf["timestamp"].astype("int64")
    pdf["vo"] = pdf["vo"].astype("int64")
    has_lt = "local_time" in pdf.columns
    if "date" in pdf.columns:
        pdf["date"] = pd.to_datetime(pdf["date"]).dt.date
        cols = ["code", "timestamp", "datetime", "date", "op", "hi", "lo", "cl", "ac", "vo"]
    else:
        pdf["local_date"] = pd.to_datetime(pdf["local_date"]).dt.date
        cols = ["code", "timestamp", "datetime", "local_date", "op", "hi", "lo", "cl", "vo"]
    if has_lt:
        cols.insert(cols.index("local_date") + 1, "local_time")
    return pdf[cols].reset_index(drop=True)


# ---------------------------------------------------------------------------
# 6. polars2sqlite
# ---------------------------------------------------------------------------

def polars2sqlite(
    df: pl.DataFrame,
    db: Union[sqlite3.Connection, str, pathlib.Path],
    tablename: str,
) -> None:
    """Write a tidy polars DataFrame to SQLite (via pandas)."""
    pandas2sqlite(polars2pandas(df), db, tablename)


# ---------------------------------------------------------------------------
# NEW: EODHD network fetch functions
# ---------------------------------------------------------------------------
EODHD_BASE = "https://eodhd.com/api"


@retry(
    stop=stop_after_attempt(2),
    wait=wait_fixed(3),
    retry=retry_if_exception_type(_TransientEodhdResponse),
    reraise=True,
)
def _eodhd_fetch_csv(url: str, required_columns: set) -> pd.DataFrame:
    """GET a URL that returns CSV and parse it into a DataFrame.
    Validates the response actually contains `required_columns` right here,
    with the real HTTP status/body still in hand -- EODHD has been observed
    returning 200 OK with a non-CSV body (e.g. under load) rather than a
    proper 4xx/5xx, which would otherwise only surface much later, several
    calls removed from the response, as a confusing "missing columns" error
    with no way to tell what actually went wrong. One retry (short, fixed
    backoff) in case it's transient; a real problem (bad ticker, bad token)
    fails within two attempts rather than looping indefinitely.
    """
    # raise_for_status() is deliberately outside _fetch_with_retry's @retry:
    # tenacity only retries the requests.get() call, so retries cover
    # transient transport failures (timeouts, connection resets), not HTTP
    # error responses (4xx/5xx) -- a 401/404 fails fast instead of retrying
    # 3 times against a request that will never succeed.
    resp = _fetch_with_retry(url, timeout=30)
    try:
        resp.raise_for_status()
    except requests.HTTPError as e:
        # requests puts the full URL, token included, in the message; `from
        # None` keeps the original out of logged tracebacks too.
        raise requests.HTTPError(_redact_token(str(e)), response=resp) from None
    try:
        raw = pd.read_csv(io.StringIO(resp.text))
    except pd.errors.ParserError as e:
        raise _TransientEodhdResponse(
            f"EODHD response for {_redact_token(url)} could not be parsed as "
            f"CSV ({e}). status={resp.status_code} body_snippet={resp.text[:200]!r}"
        ) from e
    if not required_columns.issubset(raw.columns):
        raise _TransientEodhdResponse(
            f"EODHD response for {_redact_token(url)} did not contain expected "
            f"columns {sorted(required_columns)} -- got {list(raw.columns)}. "
            f"status={resp.status_code} body_snippet={resp.text[:200]!r}"
        )
    return raw


def fetch_daily(
    code: str,
    api_token: str,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
) -> pd.DataFrame:
    """Fetch daily OHLCV data from EODHD and return a tidy pandas DataFrame.
    from_date / to_date are Python date objects (YYYY-MM-DD sent to API).
    If omitted, EODHD returns its full history for the ticker.
    The returned DataFrame is identical in schema to csv2pandas_daily().
    """
    params = f"api_token={api_token}&fmt=csv&period=d"
    if from_date:
        params += f"&from={from_date.isoformat()}"
    if to_date:
        params += f"&to={to_date.isoformat()}"
    url = f"{EODHD_BASE}/eod/{code}?{params}"
    raw_csv = _eodhd_fetch_csv(url, DAILY_CSV_COLUMNS)
    # Date Open High Low Close Adjusted_close Volume
    # yyyy-mm-dd ...
    # Write to a temp buffer so csv2pandas_daily can process it normally
    buf = io.StringIO()
    raw_csv.to_csv(buf, index=False)
    buf.seek(0)
    return csv2pandas_daily(code, buf)  # type: ignore[arg-type]


def fetch_intraday(
    code: str,
    api_token: str,
    interval: str,
    from_ts: Optional[int] = None,
    to_ts: Optional[int] = None,
) -> pd.DataFrame:
    """Fetch intraday OHLCV data from EODHD and return a tidy pandas DataFrame.
    from_ts / to_ts are Unix timestamps (EODHD intraday uses epoch, not dates).
    If omitted, EODHD returns the last 120 days.
    The returned DataFrame is identical in schema to csv2pandas_intraday().
    """
    params = f"api_token={api_token}&fmt=csv&interval={interval}"
    if from_ts:
        params += f"&from={from_ts}"
    if to_ts:
        params += f"&to={to_ts}"
    url = f"{EODHD_BASE}/intraday/{code}?{params}"
    raw_csv = _eodhd_fetch_csv(url, INTRADAY_CSV_COLUMNS)
    buf = io.StringIO()
    raw_csv.to_csv(buf, index=False)
    buf.seek(0)
    return csv2pandas_intraday(code, buf, interval)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ticker_aliases: smoothing renamed / split / merged / cashed-out tickers
# ---------------------------------------------------------------------------
# EODHD doesn't follow a ticker through a rename, reverse split, merger, or
# takeover -- its price series for the old symbol just stops. Investigating
# a batch of these (see doc/DELISTING_RESEARCH_2026-09-30.md) found every
# one was a rename/split/merger with full value continuity, not a loss --
# but each required its own research to establish. ticker_aliases records
# that research once per ticker so every future fetch resolves it
# automatically. See doc/DESIGN_DECISIONS.md ("ticker_aliases...") for the
# full design rationale.

_DDL_TICKER_ALIASES = """
CREATE TABLE IF NOT EXISTS ticker_aliases (
    old_code TEXT NOT NULL,
    new_code TEXT,
    effective_date TEXT NOT NULL,
    ratio REAL NOT NULL DEFAULT 1.0,
    cash_price REAL,
    reason TEXT,
    PRIMARY KEY (old_code, effective_date),
    CHECK ((new_code IS NOT NULL) OR (cash_price IS NOT NULL))
);
"""


def add_ticker_alias(
    db: "Database",
    old_code: str,
    effective_date: date,
    new_code: Optional[str] = None,
    ratio: float = 1.0,
    cash_price: Optional[float] = None,
    reason: Optional[str] = None,
) -> None:
    """Record that old_code's price series should, from effective_date
    onward, be resolved via new_code (a rename/split/merger -- price is
    ratio * new_code's price) or via a fixed cash_price (a cash-for-scrip
    takeover -- no successor security to splice against). Exactly one of
    new_code/cash_price must be given.

    effective_date is a practical cutover date -- the day fetching old_code
    directly from EODHD stops being useful -- which can lag the real-world
    corporate-action date if EODHD kept serving old_code for a while after
    the event (this happened with GMGI.US/MRDN.US: real rename 2026-03-03,
    but EODHD's GMGI.US series stayed valid through 2026-05-04). Record the
    real date/details in `reason` for human reference; only effective_date
    drives resolution.

    Takes effect on the next fetch through tips() / Database.fetch() /
    Database.to_pandas() -- no separate backfill step needed, since those
    already re-fetch idempotently.
    """
    if (new_code is None) == (cash_price is None):
        raise ValueError("Exactly one of new_code or cash_price must be given.")
    db.conn.execute(_DDL_TICKER_ALIASES)
    db.conn.execute(
        """
        INSERT OR REPLACE INTO ticker_aliases
            (old_code, new_code, effective_date, ratio, cash_price, reason)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (old_code, new_code, effective_date.isoformat(), ratio, cash_price, reason),
    )
    db.conn.commit()


def _lookup_alias(db: "Database", code: str) -> Optional[dict]:
    """The earliest alias row for `code`, or None if there isn't one / the
    table doesn't exist yet. (Only one alias per old_code is resolved --
    a ticker renamed twice is handled via chaining through new_code's own
    alias, not multiple rows for the same old_code.)"""
    try:
        row = db.conn.execute(
            """
            SELECT new_code, effective_date, ratio, cash_price, reason
            FROM ticker_aliases WHERE old_code = ?
            ORDER BY effective_date ASC LIMIT 1
            """,
            (code,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None  # table doesn't exist yet
    if row is None:
        return None
    new_code, effective_date, ratio, cash_price, reason = row
    return {
        "new_code": new_code,
        "effective_date": date.fromisoformat(effective_date),
        "ratio": ratio,
        "cash_price": cash_price,
        "reason": reason,
    }


def _generate_cashout_rows(
    code: str, from_date: date, to_date: date, cash_price: float
) -> pd.DataFrame:
    """Flat, zero-volume rows at `cash_price` for every real trading session
    in [from_date, to_date] -- a position closed out for cash, using the
    same "padded rows, zero volume, price carried forward" convention as
    ordinary missing-session padding (see doc/DESIGN_DECISIONS.md, "Padded
    rows use zero volume"). Volume is 0 throughout: there's no real trading
    volume to report for a position that no longer exists.
    """
    suffix = _suffix(code)
    cal = _get_calendar(suffix)
    sessions = (
        cal.sessions_in_range(pd.Timestamp(from_date), pd.Timestamp(to_date))
        if from_date <= to_date
        else []
    )
    if len(sessions) == 0:
        return pd.DataFrame(
            columns=["code", "timestamp", "datetime", "date", "op", "hi", "lo", "cl", "ac", "vo"]
        )
    schedule = cal.schedule.loc[sessions]
    open_ts = [int(schedule.loc[s, "open"].timestamp()) for s in sessions]
    return pd.DataFrame({
        "code": code,
        "timestamp": pd.array(open_ts, dtype="int64"),
        "datetime": pd.to_datetime(open_ts, unit="s", utc=True)
            .tz_localize(None).astype("datetime64[us]"),
        "date": [s.date() for s in sessions],
        "op": cash_price, "hi": cash_price, "lo": cash_price, "cl": cash_price, "ac": cash_price,
        "vo": 0,
    })


def _generate_intraday_cashout_rows(
    code: str, from_date: date, to_date: date, cash_price: float, interval: str
) -> pd.DataFrame:
    """Intraday counterpart of _generate_cashout_rows(): flat, zero-volume
    bars at `cash_price` for every bar slot (open up to the last bar before
    close) of every real trading session in [from_date, to_date].
    Columns as csv2pandas_intraday() (no local_time; tips() adds it).
    """
    cols = ["code", "timestamp", "datetime", "local_date", "op", "hi", "lo", "cl", "vo"]
    cal = _get_calendar(_suffix(code))
    sessions = (
        cal.sessions_in_range(pd.Timestamp(from_date), pd.Timestamp(to_date))
        if from_date <= to_date
        else []
    )
    if len(sessions) == 0:
        return pd.DataFrame(columns=cols)
    step = int(pd.tseries.frequencies.to_offset(_interval_to_freq(interval)).nanos // 10**9)
    schedule = cal.schedule.loc[sessions]
    ts, days = [], []
    for s in sessions:
        open_ts = int(schedule.loc[s, "open"].timestamp())
        close_ts = int(schedule.loc[s, "close"].timestamp())
        slots = range(open_ts, close_ts, step)
        ts.extend(slots)
        days.extend([s.date()] * len(slots))
    return pd.DataFrame({
        "code": code,
        "timestamp": pd.array(ts, dtype="int64"),
        "datetime": pd.to_datetime(ts, unit="s", utc=True)
            .tz_localize(None).astype("datetime64[us]"),
        "local_date": days,
        "op": cash_price, "hi": cash_price, "lo": cash_price, "cl": cash_price,
        "vo": 0,
    })[cols]


def _fetch_daily_resolved(
    db: "Database",
    code: str,
    api_token: str,
    from_date: date,
    to_date: date,
    _depth: int = 0,
) -> pd.DataFrame:
    """fetch_daily(), but transparently follows ticker_aliases so the
    returned DataFrame is one continuous series under `code`, even if the
    underlying security was renamed, split, merged, or cashed out partway
    through [from_date, to_date]. Callers (tips(), Database.fetch(),
    Database.to_pandas()) don't need to know any of this happened -- the
    result is schema-identical to fetch_daily()'s and always labelled
    `code` throughout, ready for pandas2sqlite() as usual.

    Note: volume is NOT rescaled across an alias boundary (a split/merger's
    share-count change doesn't translate meaningfully into "old ticker's
    volume"), only price columns (op/hi/lo/cl/ac) are.
    _fetch_intraday_resolved() is the intraday equivalent.
    """
    if _depth > 10:
        raise ValueError(f"ticker_aliases chain too deep resolving {code} -- possible cycle?")

    alias = _lookup_alias(db, code)
    if alias is None or to_date < alias["effective_date"]:
        return fetch_daily(code, api_token, from_date=from_date, to_date=to_date)

    segments = []
    if from_date < alias["effective_date"]:
        pre_to = alias["effective_date"] - timedelta(days=1)
        segments.append(fetch_daily(code, api_token, from_date=from_date, to_date=pre_to))

    post_from = max(from_date, alias["effective_date"])
    if alias["new_code"] is not None:
        post = _fetch_daily_resolved(
            db, alias["new_code"], api_token, post_from, to_date, _depth=_depth + 1
        ).copy()
        for col in ("op", "hi", "lo", "cl", "ac"):
            post[col] = post[col] * alias["ratio"]
        post["code"] = code
    else:
        post = _generate_cashout_rows(code, post_from, to_date, alias["cash_price"])
    segments.append(post)

    return pd.concat(segments, ignore_index=True).sort_values("date").reset_index(drop=True)


def _fetch_intraday_resolved(
    db: "Database",
    code: str,
    api_token: str,
    interval: str,
    from_ts: int,
    to_ts: int,
    _depth: int = 0,
) -> pd.DataFrame:
    """fetch_intraday(), but transparently follows ticker_aliases -- the
    intraday equivalent of _fetch_daily_resolved(), see that function's
    docstring for the full behavior. Mirrors it exactly, just working in
    Unix timestamps instead of dates (the alias boundary, from_ts/to_ts
    are all compared as timestamps computed the same naive/local way as
    everywhere else in this module, so the comparisons stay internally
    consistent even though that's not literally UTC midnight).

    Cash-for-scrip aliases (new_code is None): the post-boundary segment is
    flat, zero-volume bars at cash_price for every bar slot of every session
    (_generate_intraday_cashout_rows()), the 5-minute counterpart of
    _generate_cashout_rows(). Zero volume means they never trigger an
    outcome; they only complete the window, so a tip tipped during a cash
    tender (NUVL) isn't flagged as short by unresolved_tips() forever.
    """
    if _depth > 10:
        raise ValueError(f"ticker_aliases chain too deep resolving {code} -- possible cycle?")

    alias = _lookup_alias(db, code)
    boundary_ts = (
        int(datetime(
            alias["effective_date"].year, alias["effective_date"].month,
            alias["effective_date"].day,
        ).timestamp())
        if alias else None
    )
    if alias is None or to_ts < boundary_ts:
        return fetch_intraday(code, api_token, interval, from_ts=from_ts, to_ts=to_ts)

    segments = []
    if from_ts < boundary_ts:
        segments.append(
            fetch_intraday(code, api_token, interval, from_ts=from_ts, to_ts=boundary_ts - 1)
        )

    post_from = max(from_ts, boundary_ts)
    if alias["new_code"] is None:
        post = _generate_intraday_cashout_rows(
            code, datetime.fromtimestamp(post_from).date(),
            datetime.fromtimestamp(to_ts).date(), alias["cash_price"], interval,
        )
    else:
        post = _fetch_intraday_resolved(
            db, alias["new_code"], api_token, interval, post_from, to_ts, _depth=_depth + 1
        ).copy()
        for col in ("op", "hi", "lo", "cl"):
            post[col] = post[col] * alias["ratio"]
        post["code"] = code
    segments.append(post)

    return pd.concat(segments, ignore_index=True).sort_values("timestamp").reset_index(drop=True)


# ---------------------------------------------------------------------------
# intraday_unavailable: EODHD-confirmed "no intraday data for this tip"
# ---------------------------------------------------------------------------

# One row per (code, tip_date, tablename) whose intraday fetch in tips() came
# back as a well-formed but empty response (_NoIntradayData). This is the
# positive evidence _load_bars_with_fallback() needs before substituting
# daily bars -- "zero intraday rows in the table" alone can't tell "EODHD
# has none" apart from "never fetched" (see doc/DESIGN_DECISIONS.md, "daily
# fallback needs EODHD's confirmation, not an empty table"). Cleared again
# if a later fetch for the same tip does return data.
_DDL_INTRADAY_UNAVAILABLE = """
CREATE TABLE IF NOT EXISTS intraday_unavailable (
    code TEXT NOT NULL,
    tip_date TEXT NOT NULL,
    tablename TEXT NOT NULL,
    checked_on TEXT NOT NULL,
    PRIMARY KEY (code, tip_date, tablename)
);
"""


def _set_intraday_unavailable(
    db: "Database", code: str, tip_date: date, tablename: str, unavailable: bool
) -> None:
    """Record (unavailable=True) or clear (False) EODHD's confirmation that
    it has no intraday data for this tip's fetch window."""
    db.conn.execute(_DDL_INTRADAY_UNAVAILABLE)
    if unavailable:
        db.conn.execute(
            "INSERT OR REPLACE INTO intraday_unavailable VALUES (?, ?, ?, ?)",
            (code, tip_date.isoformat(), tablename, date.today().isoformat()),
        )
    else:
        db.conn.execute(
            "DELETE FROM intraday_unavailable WHERE code = ? AND tip_date = ? AND tablename = ?",
            (code, tip_date.isoformat(), tablename),
        )
    db.conn.commit()


def _intraday_confirmed_unavailable(
    db: "Database", code: str, tip_date: date, tablename: str = "intraday_5m"
) -> bool:
    if not db._table_exists("intraday_unavailable"):
        return False
    return db.conn.execute(
        "SELECT 1 FROM intraday_unavailable WHERE code = ? AND tip_date = ? AND tablename = ?",
        (code, tip_date.isoformat(), tablename),
    ).fetchone() is not None


# ---------------------------------------------------------------------------
# NEW: tips()
# ---------------------------------------------------------------------------

def _log_short_window(code: str, tip_date: date, n2: int, actual_after: list,
                      cal_end: date) -> None:
    """Log a tip whose fetched data has fewer than n2 trading days after
    tip_date. actual_after holds tip_date itself when it was a session, so
    it isn't counted. While the window is still open (cal_end not yet past)
    a short window is expected -- every still-open tip is short on every
    run -- so that's INFO; a closed one is a WARNING, as for
    unresolved_tips().
    """
    days_after = sum(1 for d in actual_after if d > tip_date)
    if days_after >= n2:
        return
    level = logging.INFO if cal_end >= date.today() else logging.WARNING
    logging.log(level, f"Fetched data for {code} covers {days_after} of {n2} trading "
                       f"days after {tip_date}.")


def tips(
    db: "Database",
    tip_list: list[tuple[str, date]],
    tablename: str,
    interval: str,
    n1: Optional[int] = None,
    n2: Optional[int] = None,
) -> None:
    """Populate a database table with data around each tip date.
    For each (code, tip_date) in tip_list, fetches n1 trading days before tip_date
    through n2 trading days after tip_date and stores the data in tablename.
    Uses INSERT OR REPLACE so repeated calls are idempotent and safe to run
    as a daily scheduled job. A failure fetching/storing any single tip is
    logged (with a resource snapshot) and skipped rather than aborting the
    whole call -- the skipped tip is simply retried on a later run.

    Parameters
    ----------
    db : Database instance (must have api_token set)
    tip_list : list of (code, tip_date) tuples
    tablename : SQLite table to write into
    interval : "1d", "5m", etc.
    n1 : trading days before tip_date (default: DEFAULT_N1)
    n2 : trading days after tip_date (default: DEFAULT_N2)
    """
    if db.api_token is None:
        raise ValueError(
            "Database.api_token must be set to fetch from EODHD. "
            "Pass api_token= to Database.__init__()."
        )
    n1 = n1 if n1 is not None else DEFAULT_N1
    n2 = n2 if n2 is not None else DEFAULT_N2

    fetched_ranges = set()

    for code, tip_date in tip_list:
        if (code, tip_date) in fetched_ranges:
            logging.warning(
                f"Overlapping ranges detected for {code} on {tip_date}. Last fetch wins."
            )
        else:
            fetched_ranges.add((code, tip_date))

        # The whole per-tip fetch/trim/write is wrapped broadly: this is an
        # unattended nightly job over potentially hundreds of tips, already
        # designed to tolerate partial progress (idempotent, re-requested via
        # _still_open_tips() on later runs). One bad ticker or a single bad
        # EODHD response should never abort every other tip still queued --
        # log full context (including a resource snapshot, in case it's this
        # VM that's the problem, not EODHD) and move on.
        try:
            suffix = _suffix(code)
            cal = _get_calendar(suffix)
            # CHANGED: use calendar-day buffers for the fetch window instead of
            # session counts. exchange_calendars omits half-days (e.g. July 3rd
            # before Independence Day), so session-based end_date would miss them.
            # We fetch a wide calendar-day window and trim after using actual dates.
            cal_start = _n_sessions_before(cal, tip_date, n1)
            # Go wide on the end: n2 sessions * 2 calendar days is always enough
            # to cover any half-days or long weekends.
            cal_end = tip_date + timedelta(days=n2 * 2 + 5)

            if _is_intraday(interval):
                from_ts = int(
                    datetime(cal_start.year, cal_start.month, cal_start.day).timestamp()
                ) - 86400
                to_ts = int(
                    datetime(cal_end.year, cal_end.month, cal_end.day, 23, 59, 59).timestamp()
                ) + 86400
                try:
                    pdf = _fetch_intraday_resolved(db, code, db.api_token, interval, from_ts, to_ts)
                except _NoIntradayData:
                    # EODHD was asked and has nothing -- record that, so
                    # update_outcomes()' daily fallback can tell this apart
                    # from "never fetched". Still re-raised: logged/skipped
                    # below exactly as before.
                    _set_intraday_unavailable(db, code, tip_date, tablename, True)
                    raise
                _set_intraday_unavailable(db, code, tip_date, tablename, False)
                # Intentionally added here (not by fetch_intraday()/
                # csv2pandas_intraday(), which deliberately omit it -- see
                # doc/DESIGN_DECISIONS.md, "local_time is optional"): this is
                # the one place intraday data actually gets written to the
                # db, and local_time is a worthwhile DB Browser convenience
                # there. Single code per call, so the single-exchange-suffix
                # requirement is trivially satisfied.
                pdf = add_local_time(pdf)
                # Trim: keep cal_start through the nth actual trading date after tip
                actual_after = sorted(d for d in pdf["local_date"].unique() if d >= tip_date)
                end_date = actual_after[n2] if len(actual_after) > n2 else (
                    actual_after[-1] if actual_after else cal_end
                )
                pdf = pdf[
                    (pdf["local_date"] >= cal_start) & (pdf["local_date"] <= end_date)
                ].reset_index(drop=True)
                _log_short_window(code, tip_date, n2, actual_after, cal_end)

            else:
                pdf = _fetch_daily_resolved(db, code, db.api_token, cal_start, cal_end)
                # Trim daily: keep cal_start through nth actual date after tip
                actual_after = sorted(d for d in pdf["date"].unique() if d >= tip_date)
                end_date = actual_after[n2] if len(actual_after) > n2 else (
                    actual_after[-1] if actual_after else cal_end
                )
                pdf = pdf[
                    (pdf["date"] >= cal_start) & (pdf["date"] <= end_date)
                ].reset_index(drop=True)
                _log_short_window(code, tip_date, n2, actual_after, cal_end)

            if not pdf.empty:
                pandas2sqlite(pdf, db.conn, tablename)
        except Exception as e:
            logging.error(
                f"Skipping {code} tip on {tip_date}: failed to fetch/store price "
                f"data ({type(e).__name__}: {e}). {_resource_snapshot()}"
            )
            continue


def unresolved_tips(
    db: "Database",
    tip_list: list[tuple[str, date]],
    tablename: str,
    interval: str = "1d",
    n1: Optional[int] = None,
    n2: Optional[int] = None,
) -> pd.DataFrame:
    """Tips whose backfill window has fully elapsed but whose post-tip-date
    price coverage in `tablename` -- distinct dates within tip_date ..
    tip_date + n2*2+5 calendar days -- is still short of n2 days.

    This is the closed counterpart to daily_update.py's _still_open_tips():
    that one re-requests tips that haven't had enough calendar time to
    accumulate n2 days yet (normal, not an error). This one looks at tips
    whose window closed (tip_date + n2*2+5 calendar days is in the past --
    the same buffer tips()/_still_open_tips() already use) and are STILL
    short. In practice this has turned out to usually mean the ticker was
    renamed, split, or merged -- EODHD doesn't follow a ticker through those
    events, it just stops serving the old symbol -- not that the position
    was actually lost (see doc/DELISTING_RESEARCH_2026-09-30.md). Once
    researched, the fix is a ticker_aliases entry (add_ticker_alias()),
    which resolves the gap automatically on the next fetch; a tip that
    stays in this list after that either hasn't been researched yet or is a
    genuine unrecoverable loss.

    Returned, not dropped: analysis code has to look at this and decide
    what to do with these tips, rather than them silently vanishing from
    the dataset (survivorship bias -- see doc/DESIGN_DECISIONS.md).

    Parameters
    ----------
    db : Database instance
    tip_list : list of (code, tip_date) tuples -- e.g. from
        list(zip(tips_df["code"], tips_df["tip_date"])) after
        tips_sqlite2pandas()
    tablename : price table to check coverage against (e.g. "daily")
    interval : "1d", "5m", etc. -- selects date vs local_date
    n1 : unused directly (accepted for symmetry with tips()); reserved
    n2 : trading days after tip_date required for a "resolved" tip
        (default: DEFAULT_N2)

    Returns
    -------
    DataFrame: code, tip_date, actual_days, last_available_date (None if
    zero rows were ever fetched for this tip's window).
    """
    n2 = n2 if n2 is not None else DEFAULT_N2
    today = date.today()
    date_col = "local_date" if _is_intraday(interval) else "date"

    rows = []
    for code, tip_date in tip_list:
        window_end = tip_date + timedelta(days=n2 * 2 + 5)
        if window_end >= today:
            continue  # window still open -- _still_open_tips()'s job, not this one

        # Distinct dates, bounded to this tip's own window: an unbounded
        # count let a later tip's rows for the same ticker stand in for a
        # window that was never fetched, and counting rows rather than dates
        # let a single day of intraday bars pass (2026-10-15).
        found = sorted(
            date.fromisoformat(r[0])
            for r in db.conn.execute(
                f"SELECT DISTINCT {date_col} FROM {tablename} "  # noqa: S608
                f"WHERE code = ? AND {date_col} BETWEEN ? AND ?",
                (code, tip_date.isoformat(), window_end.isoformat()),
            )
        )
        if len(found) < n2 + 1:  # same threshold tips() itself warns on
            rows.append({
                "code": code,
                "tip_date": tip_date,
                "actual_days": len(found),
                "last_available_date": found[-1] if found else None,
            })

    return pd.DataFrame(
        rows, columns=["code", "tip_date", "actual_days", "last_available_date"]
    )


# ---------------------------------------------------------------------------
# outcomes: simulated trade outcomes for each tip
# ---------------------------------------------------------------------------
# See doc/DESIGN_DECISIONS.md, "outcomes table schema", for the full
# rationale -- status values, column-by-column reasoning, and what was
# deliberately left out (tip_details' own inputs: holding_period_*, stop,
# target, entry_zone_* -- joined via (exchange, tip_date, tip_n) instead of
# duplicated here).
_DDL_OUTCOMES = """
CREATE TABLE IF NOT EXISTS {tablename} (
    code TEXT NOT NULL,
    tip_date TEXT NOT NULL,
    exchange TEXT NOT NULL,
    tip_n INTEGER NOT NULL,

    status TEXT NOT NULL CHECK (status IN (
        'pending', 'aborted', 'expired_unfilled', 'open',
        'closed_target', 'closed_stop', 'closed_time'
    )),

    buy_date TEXT,
    buy_timestamp INTEGER,
    buy_local_time TEXT,
    buy_trigger_price REAL,
    buy_price REAL,
    buy_bar_volume INTEGER,
    risk_per_share REAL,

    sell_date TEXT,
    sell_timestamp INTEGER,
    sell_local_time TEXT,
    sell_trigger_price REAL,
    sell_price REAL,
    sell_bar_volume INTEGER,

    profit_per_share REAL,
    r_multiple REAL,

    -- '5m' (resolved against intraday_5m, the normal/precise path) or '1d'
    -- (resolved against daily -- a fallback for tickers EODHD has never
    -- supplied any intraday history for at all, e.g. thinly-traded closed-
    -- end funds; see doc/DESIGN_DECISIONS.md, "daily-bar outcomes
    -- fallback"). NULL until a position has actually been checked against
    -- some bar source. No CHECK constraint -- this column is added via
    -- ALTER TABLE to existing tables, which SQLite can't retroactively
    -- constrain; the two values above are the only ones ever written.
    fill_granularity TEXT,

    -- Which trigger levels the exit bar touched, when one 5-minute (or
    -- daily) bar covered more than one and the order within the bar is
    -- unknowable: 'entry_target', 'entry_stop', 'entry_target_stop' (exit
    -- on the entry bar) or 'target_stop' (a later bar). Wherever the stop
    -- is involved the stop is assumed to have hit. NULL otherwise, and on
    -- every non-closed row. Added via ALTER TABLE, so no CHECK either.
    same_bar TEXT,

    PRIMARY KEY (code, tip_date)
);
"""


def _level_crossed(bar: dict, level: float, direction: str) -> tuple[bool, Optional[float]]:
    """Did this bar cross `level`? direction="up" (e.g. a target, approached
    from below) or "down" (e.g. a stop, approached from above).

    Fill price: the level itself if crossed mid-bar, or the bar's open if
    it gapped past the level entirely. Deliberately asymmetric: gapping
    past a sell-side target fills *better* than the level (open beyond
    target, in the trader's favour); gapping past a stop fills *worse*
    (open beyond stop, against the trader). This is where gap risk shows
    up in the numbers for free, without a separate gap-slippage model.
    """
    if direction == "up":
        if bar["hi"] < level:
            return False, None
        return True, bar["op"] if bar["op"] >= level else level
    else:
        if bar["lo"] > level:
            return False, None
        return True, bar["op"] if bar["op"] <= level else level


def _zone_touched(
    bar: dict, zone_low: float, zone_high: float
) -> tuple[bool, Optional[float]]:
    """Did this bar's range overlap the entry zone [zone_low, zone_high]?

    Fill price: the bar's open if it opened inside the zone already,
    otherwise whichever boundary was approached first (zone_high if
    falling from above, zone_low if rising from below).
    """
    if bar["hi"] < zone_low or bar["lo"] > zone_high:
        return False, None
    if zone_low <= bar["op"] <= zone_high:
        return True, bar["op"]
    return True, (zone_high if bar["op"] > zone_high else zone_low)


def _apply_slippage(price: float, side: str, bps: float = DEFAULT_SLIPPAGE_BPS) -> float:
    """Slippage always works against the trader: buys cost slightly more,
    sells receive slightly less than the trigger price."""
    adj = price * (bps / 10_000)
    return price + adj if side == "buy" else price - adj


def _trading_days_seen(bars: pl.DataFrame, on_or_after: date) -> set:
    """Distinct local_date values in `bars` on/after `on_or_after`. Counts
    dates actually present in the data, not exchange_calendars sessions --
    same half-day-correctness reasoning as _start_from_actual_dates(): a
    half-day exchange_calendars doesn't recognize as a session still shows
    up here if EODHD has real bars for it, and still correctly counts.
    """
    return {d for d in bars["local_date"].unique().to_list() if d >= on_or_after}


def _entry_window_closed(tip: dict, bars: pl.DataFrame) -> bool:
    """True once holding_period_low trading days have passed without an
    entry trigger. tip_date itself counts as day 0 -- a tip with
    holding_period_low=N can still be bought through day N inclusive
    (N+1 distinct trading days total, days 0..N); the window closes only
    once day N+1 (an (N+2)th distinct day) has been seen with still no
    entry."""
    return len(_trading_days_seen(bars, tip["tip_date"])) > tip["holding_period_low"] + 1


def _time_exit_due(pos: dict, tip: dict, bars: pl.DataFrame) -> bool:
    """Same day-0/day-N boundary as _entry_window_closed(), anchored at
    buy_date instead of tip_date and holding_period_high instead of
    holding_period_low."""
    return len(_trading_days_seen(bars, pos["buy_date"])) > tip["holding_period_high"] + 1


def _window_bars(bars: pl.DataFrame, start: date, n_days: int) -> pl.DataFrame:
    """The real-volume bars on the first n_days distinct dates present in
    `bars` on/after `start` (day 0 = `start`). Triggers may only fire
    inside this window: the table can hold bars for the same ticker from
    other tips' fetches far beyond it, and an unbounded scan let those
    decide entries and exits (2026-10-16 -- see doc/DESIGN_DECISIONS.md,
    "outcomes triggers are bounded to the tip's own windows")."""
    days = sorted(_trading_days_seen(bars, start))[:n_days]
    return bars.filter(pl.col("local_date").is_in(days) & (pl.col("vo") > 0))


def _completed_sessions_only(
    bars: pl.DataFrame, code: str, today: Optional[date] = None
) -> pl.DataFrame:
    """Drops bars dated on/after today in the exchange's own timezone, so
    a session still trading (or whose bars EODHD hasn't finished
    publishing) never decides a trigger. A terminal outcomes row is never
    revisited, so a time exit or window close decided on a partial day
    would stay wrong (CBZ/CRSR/LB, 2026-10-23, were terminal rows decided
    before their windows were complete). Matters once price runs are
    daily (--mode all-price, 2026-10-29): the scheduled 04:00 run only
    ever has completed sessions, but a manual run during the day would
    not. `today` is for tests."""
    if bars.is_empty():
        return bars
    if today is None:
        today = datetime.now(ZoneInfo(EXCHANGE_INFO[_suffix(code)]["tz"])).date()
    return bars.filter(pl.col("local_date") < today)


def _sell_fields(bar: dict, trigger_price: float, pos: dict) -> dict:
    """Common fields for any exit (target/stop/time) -- same slippage
    treatment regardless of why the exit happened."""
    sell_price = _apply_slippage(trigger_price, "sell")
    return {
        "sell_date": bar["local_date"],
        "sell_timestamp": bar["timestamp"],
        "sell_local_time": bar["local_time"],
        "sell_trigger_price": trigger_price,
        "sell_price": sell_price,
        "sell_bar_volume": bar["vo"],
        "profit_per_share": sell_price - pos["buy_price"],
        "r_multiple": (sell_price - pos["buy_price"]) / pos["risk_per_share"],
    }


def _check_pending(pos: dict, bars: pl.DataFrame, tip: dict) -> dict:
    """pos currently 'pending'. `bars` is every intraday_5m row for this
    code from tip_date onward. Checks, in order: a stop breach before ever
    entering -> aborted; the entry zone touched -> open (buy_* fields
    populated); the entry window closing with neither -> expired_unfilled.

    Trigger checks only ever consider vo > 0 bars -- a zero-volume bar (no
    real trade happened: EODHD either returned nothing for that slot, or
    returned blank OHLC fields, both normalized to vo=0 in
    csv2pandas_intraday()) has no real price to trigger against, only a
    padded/forward-filled or NULL one. "Delay all trades until a bar with
    volume" -- see doc/DESIGN_DECISIONS.md, "outcomes only trigger on
    real-volume bars". Window-closing (_entry_window_closed below) still
    counts every calendar day present, real-volume or not -- that's a time
    question, not an execution one.
    """
    # Days 0..holding_period_low only -- see _entry_window_closed().
    window = _window_bars(bars, tip["tip_date"], tip["holding_period_low"] + 1)
    for bar in window.iter_rows(named=True):
        breached, _ = _level_crossed(bar, tip["stop"], direction="down")
        touched, fill = _zone_touched(bar, tip["entry_zone_low"], tip["entry_zone_high"])
        # A bar that reaches both the zone and the stop is an entry unless it
        # opened at/below the stop (setup broken before any trade): opening
        # inside the zone is a certain entry, and otherwise worst case is
        # assumed -- price fell through the zone into the stop. _check_open()
        # then stops it out on this same bar (same_bar='entry_stop').
        if breached and (not touched or bar["op"] <= tip["stop"]):
            return {**pos, "status": "aborted"}
        if touched:
            buy_price = _apply_slippage(fill, "buy")
            return {
                **pos, "status": "open",
                "buy_date": bar["local_date"],
                "buy_timestamp": bar["timestamp"],
                "buy_local_time": bar["local_time"],
                "buy_trigger_price": fill,
                "buy_price": buy_price,
                "buy_bar_volume": bar["vo"],
                "risk_per_share": buy_price - tip["stop"],
            }
    if _entry_window_closed(tip, bars):
        return {**pos, "status": "expired_unfilled"}
    return pos


def _check_open(pos: dict, bars: pl.DataFrame, tip: dict) -> dict:
    """pos currently 'open'. `bars` is every intraday_5m row for this code
    from buy_timestamp onward (inclusive) -- so same-bar entry+exit is
    possible; allowed, logged, and recorded in same_bar (along with a
    target+stop collision on a later bar) so analysis can segment on it.

    On the entry bar, an entry from above (opened above entry_zone_high)
    takes a target exit only if the bar closed at/above the target, and
    then fills at the target, never the open (worst case: the high may
    have come before the entry). Entries from below or at an open inside
    the zone are unaffected.

    Trigger checks and the time-exit fill only ever consider vo > 0 bars --
    same "delay all trades until a bar with volume" reasoning as
    _check_pending() above. If the window has closed but no real-volume bar
    has arrived since buy (an extended halt/illiquid stretch), the time exit
    is deferred rather than forced onto a padded/NULL close -- stays 'open'
    and is reconsidered next call.
    """
    # Days 0..holding_period_high from buy_date only -- see _time_exit_due().
    # The time exit sells at the last real bar inside that window, i.e. the
    # deadline day's close, not the latest bar the table happens to hold.
    real_bars = _window_bars(bars, pos["buy_date"], tip["holding_period_high"] + 1)
    for bar in real_bars.iter_rows(named=True):
        entry_bar = bar["timestamp"] == pos["buy_timestamp"]
        hit_target, fill_t = _level_crossed(bar, tip["target"], direction="up")
        hit_stop, fill_s = _level_crossed(bar, tip["stop"], direction="down")
        # CHANGED (2026-11-21): an entry bar that opened above the zone and
        # fell into it may have made its high before the entry, so its high
        # (and its open, which certainly came first) can't count as a target
        # exit. Only a close at/above the target proves the price crossed the
        # target after entering; then the fill is the target, not the open.
        # See doc/DESIGN_DECISIONS.md, "Entry bar: no target exit from
        # before the entry".
        if entry_bar and hit_target and bar["op"] > tip["entry_zone_high"]:
            if bar["cl"] >= tip["target"]:
                fill_t = tip["target"]
            else:
                hit_target, fill_t = False, None
        if hit_target or hit_stop:
            touched = (["entry"] if entry_bar else []) + \
                (["target"] if hit_target else []) + (["stop"] if hit_stop else [])
            same_bar = "_".join(touched) if len(touched) > 1 else None
            if hit_target and hit_stop:
                logging.warning(
                    f"{pos['code']} {pos['tip_date']}: bar {bar['timestamp']} hit "
                    f"both target and stop -- assuming stop (worst case)."
                )
                hit_target = False
            if entry_bar:
                logging.warning(
                    f"{pos['code']} {pos['tip_date']}: exit triggered on the "
                    f"same bar as entry (timestamp {bar['timestamp']})."
                )
            sell_type = "closed_target" if hit_target else "closed_stop"
            fill = fill_t if hit_target else fill_s
            return {**pos, "status": sell_type, "same_bar": same_bar,
                    **_sell_fields(bar, fill, pos)}
    if _time_exit_due(pos, tip, bars) and not real_bars.is_empty():
        last_bar = real_bars.row(-1, named=True)
        return {
            **pos, "status": "closed_time", "same_bar": None,
            **_sell_fields(last_bar, last_bar["cl"], pos),
        }
    return pos


_CHECKERS = {"pending": _check_pending, "open": _check_open}


def _advance_position(pos: dict, bars: pl.DataFrame, tip: dict) -> dict:
    """Apply the checker for pos's current status; if that changes its
    status to another checkable one, immediately re-apply (chaining) so a
    position that both enters and exits within the same batch of bars
    resolves fully in one pass rather than lagging a cycle. `bars` must
    span from tip_date onward -- narrowed to >= buy_timestamp automatically
    before being handed to the 'open' checker.
    """
    while pos["status"] in _CHECKERS:
        checker = _CHECKERS[pos["status"]]
        relevant_bars = (
            bars if pos["status"] == "pending"
            else bars.filter(pl.col("timestamp") >= pos["buy_timestamp"])
        )
        new_pos = checker(pos, relevant_bars, tip)
        if new_pos["status"] == pos["status"]:
            return new_pos
        pos = new_pos
    return pos


def _seed_new_outcomes(
    db: "Database", tablename: str = "outcomes", tips_tablename: str = "tip_details"
) -> None:
    """Insert a 'pending' row for every tip not yet in `tablename`. If a
    (code, tip_date) pair appears under more than one tip_n (e.g. tipped in
    both a NASDAQ and NYSE email the same day), keeps the lowest tip_n (the
    newsletter's own best-ranked slot) and logs a warning about the
    discarded duplicate(s).
    """
    tips_pdf = pd.read_sql(
        f"SELECT exchange, tip_date, tip_n, code FROM {tips_tablename} "  # noqa: S608
        f"WHERE code IS NOT NULL ORDER BY tip_n",
        db.conn,
    )
    if tips_pdf.empty:
        return

    for (code, tip_date), group in tips_pdf.groupby(["code", "tip_date"]):
        if len(group) > 1:
            kept, dropped = group.iloc[0], group.iloc[1:]
            logging.warning(
                f"{code} tipped more than once on {tip_date} -- keeping "
                f"tip_n {kept['tip_n']} ({kept['exchange']}), discarding "
                f"{[(r.exchange, r.tip_n) for r in dropped.itertuples()]}."
            )
    deduped = tips_pdf.groupby(["code", "tip_date"], as_index=False).first()

    existing = {
        (r[0], r[1])
        for r in db.conn.execute(f"SELECT code, tip_date FROM {tablename}")  # noqa: S608
    }
    for row in deduped.itertuples():
        if (row.code, row.tip_date) in existing:
            continue
        db.conn.execute(
            f"INSERT INTO {tablename} (code, tip_date, exchange, tip_n, status) "  # noqa: S608
            f"VALUES (?, ?, ?, ?, 'pending')",
            (row.code, row.tip_date, row.exchange, int(row.tip_n)),
        )
    db.conn.commit()


def _load_bars(
    db: "Database", code: str, from_date: date, tablename: str = "intraday_5m"
) -> pl.DataFrame:
    """Every intraday_5m bar for `code` on/after `from_date`, sorted by
    timestamp. Deliberately read-only -- interval/api_token omitted so this
    never triggers an auto-fetch; update_outcomes() only ever uses whatever
    the Sunday intraday-price run has already fetched. Empty (not an
    error) if `tablename` doesn't exist yet -- real before the first
    intraday-price run ever happens.
    """
    if not db._table_exists(tablename):
        return pl.DataFrame()
    pdf = db.to_pandas(tablename, code=code, start=from_date)
    if pdf.empty:
        return pandas2polars(pdf)
    return pandas2polars(pdf).sort("timestamp")


def _load_bars_with_fallback(
    db: "Database", code: str, from_date: date, tip_date: date, n2: Optional[int] = None
) -> tuple[pl.DataFrame, Optional[str]]:
    """_load_bars() against intraday_5m, as update_outcomes() always used
    to. If that's empty, falls back to daily bars -- but only once we can
    be confident this ticker will never get intraday data, not just that
    it hasn't arrived yet:
    - the tip's window has permanently closed (tip_date + n2*2+5 calendar
      days in the past -- the same buffer unresolved_tips() uses to call a
      coverage gap "permanent" rather than "still filling in"), and
    - EODHD itself has confirmed it has no intraday data for this tip's
      window: tips() recorded an empty response in intraday_unavailable.
      An empty intraday_5m alone is NOT enough -- it can equally mean the
      data was simply never fetched (e.g. tips 2026-08-05..19, which aged
      out of the Sunday job's still-open window before its first run and
      got wrongly resolved here from daily bars, despite EODHD having full
      5m data for them -- see doc/DESIGN_DECISIONS.md, "daily fallback
      needs EODHD's confirmation, not an empty table"), and
    - intraday_5m has zero rows for this code at all (not just from
      from_date onward) -- a ticker with intraday elsewhere in time but
      not from this anchor is a real coverage gap; don't paper over it.

    Discovered via a real case: several thinly-traded closed-end funds
    (EMF.US, AWP.US, CHY.US, JRS.US) have complete daily coverage but
    EODHD returns zero rows for every intraday interval tried (5m, 1h) --
    not a corporate-action gap (ticker_aliases' territory), just an
    instrument EODHD never ticks intraday. Without this fallback those
    tips' outcomes rows stay 'pending' forever, which silently drops them
    from (or embuggers) any later statistical pass over the whole table.

    The daily bars are normalized into the exact column shape intraday
    bars already have (date -> local_date; a null local_time column
    added) so _check_pending()/_check_open()/_sell_fields() etc. need no
    changes at all to work against either source -- they just see `bars`.
    vo > 0 filtering already in those functions carries over unchanged:
    a zero-volume daily row is padding, same convention as intraday.

    Returns (bars, granularity) where granularity is "5m", "1d", or None
    (bars empty either way -- nothing to do this round, exactly the
    behavior before this fallback existed).
    """
    bars = _load_bars(db, code, from_date)
    if not bars.is_empty():
        return bars, "5m"

    n2 = n2 if n2 is not None else DEFAULT_N2
    if tip_date + timedelta(days=n2 * 2 + 5) >= date.today():
        return bars, None  # window still open -- real intraday might still arrive

    if not _intraday_confirmed_unavailable(db, code, tip_date):
        return bars, None  # possibly just never fetched -- don't guess

    if db._table_exists("intraday_5m"):
        ever_count = db.conn.execute(
            "SELECT COUNT(*) FROM intraday_5m WHERE code = ?", (code,)
        ).fetchone()[0]
        if ever_count > 0:
            # Has intraday somewhere in time, just not from_date onward --
            # a real coverage gap, not "never had any". Don't paper over
            # that with daily data; let it keep surfacing as-is.
            return bars, None

    daily_bars = _load_bars(db, code, from_date, tablename="daily")
    if daily_bars.is_empty():
        return daily_bars, None
    daily_bars = daily_bars.rename({"date": "local_date"}).with_columns(
        pl.lit(None, dtype=pl.Time).alias("local_time")
    )
    return daily_bars, "1d"


def _load_tip(db: "Database", exchange: str, tip_date: str, tip_n: int) -> dict:
    """Raises ValueError with the exact missing field(s) named if any
    required tip_details column is NULL -- e.g. a tips_io.py parsing gap
    (holding_period_low/high have been observed NULL for some full-detail
    cards, tip_n<=3, see doc/DESIGN_DECISIONS.md) -- rather than letting a
    None silently reach _level_crossed()'s price comparison several calls
    later as an opaque TypeError.
    """
    cols = ["entry_zone_low", "entry_zone_high", "target", "stop",
            "holding_period_low", "holding_period_high"]
    row = db.conn.execute(
        f"SELECT {', '.join(cols)} FROM tip_details "  # noqa: S608
        f"WHERE exchange = ? AND tip_date = ? AND tip_n = ?",
        (exchange, tip_date, tip_n),
    ).fetchone()
    if row is None:
        raise ValueError(f"No tip_details row for ({exchange}, {tip_date}, tip_n={tip_n}).")
    tip = dict(zip(cols, row))
    missing = [c for c in cols if tip[c] is None]
    if missing:
        raise ValueError(
            f"tip_details row for ({exchange}, {tip_date}, tip_n={tip_n}) has "
            f"NULL {missing} -- likely a tips_io.py parsing gap for this tip; "
            f"outcomes can't be computed without these."
        )
    tip["tip_date"] = date.fromisoformat(tip_date)
    return tip


def _load_positions(db: "Database", tablename: str, statuses: list[str]) -> list[dict]:
    """Load outcomes rows with any of `statuses`, with date-string columns
    restored to Python date objects. None stays None (not NaT): a still-
    pending row's buy_date is NULL, and pd.to_datetime() would otherwise
    turn that into NaT rather than a clean None.
    """
    placeholders = ",".join("?" * len(statuses))
    pdf = pd.read_sql(
        f"SELECT * FROM {tablename} WHERE status IN ({placeholders})",  # noqa: S608
        db.conn, params=statuses,
    )
    for col in ("tip_date", "buy_date", "sell_date"):
        pdf[col] = pdf[col].apply(lambda v: date.fromisoformat(v) if isinstance(v, str) else None)
    return pdf.to_dict("records")


def _write_position(db: "Database", tablename: str, pos: dict) -> None:
    """INSERT OR REPLACE on the same (code, tip_date) PK -- terminal
    statuses are filtered out of _load_positions() before reaching here, so
    this never re-processes an already-resolved row."""
    row = dict(pos)
    for key in ("tip_date", "buy_date", "sell_date"):
        if isinstance(row.get(key), date):
            row[key] = row[key].isoformat()
    for key in ("buy_local_time", "sell_local_time"):
        if isinstance(row.get(key), time):
            row[key] = row[key].strftime("%H:%M:%S")
    cols = list(row.keys())
    db.conn.execute(
        f"INSERT OR REPLACE INTO {tablename} ({', '.join(cols)}) "  # noqa: S608
        f"VALUES ({', '.join(f':{c}' for c in cols)})",
        row,
    )
    db.conn.commit()


def _reopen_daily_resolved_with_intraday(db: "Database", tablename: str) -> None:
    """Delete any fill_granularity='1d' row whose ticker now has intraday_5m
    bars on/after its tip_date, so _seed_new_outcomes() re-adds it as
    'pending' and it's recomputed at 5m fidelity. Terminal rows are
    otherwise never revisited, so without this a daily-bar result would
    stick even after the better data arrives.
    """
    if not db._table_exists("intraday_5m"):
        return
    stale = db.conn.execute(
        f"SELECT code, tip_date FROM {tablename} o WHERE fill_granularity = '1d' "  # noqa: S608
        f"AND EXISTS (SELECT 1 FROM intraday_5m i "
        f"WHERE i.code = o.code AND i.local_date >= o.tip_date)"
    ).fetchall()
    if not stale:
        return
    logging.info(
        f"Reopening {len(stale)} daily-bar-resolved outcome(s) now that intraday_5m "
        f"data exists for them: {', '.join(f'{c} {d}' for c, d in stale)}"
    )
    db.conn.executemany(
        f"DELETE FROM {tablename} WHERE code = ? AND tip_date = ?", stale  # noqa: S608
    )
    db.conn.commit()


SPLIT_MIN_JUMP = 1.25  # ac/cl ratio change (either way) that counts as a split


def _splits_after(db: "Database", code: str, tip_date: date) -> list[tuple[date, float]]:
    """Splits in `code`'s daily bars after tip_date, as (first post-split
    date, factor), where factor converts a post-split price into the
    pre-split terms the tip's levels are quoted in (5.0 for CVNA's 5-for-1
    on 2026-05-08, 1/18 for NVVE's 1-for-18 on 2026-07-06).

    Read from the jump in ac/cl between consecutive daily rows: EODHD's
    op/hi/lo/cl (and intraday) are unadjusted, ac is split-adjusted, so
    ac/cl is flat except across a split or dividend. A jump counts only if
    the unadjusted close moved more than the adjusted one: ac values
    fetched at different times (before and after a later split) can also
    jump, but there cl is continuous. Dividends move ac/cl by far less than
    SPLIT_MIN_JUMP and are ignored. No API calls; nothing found if `daily`
    has no rows for the window.
    """
    if not db._table_exists("daily"):
        return []
    rows = db.conn.execute(
        "SELECT date, cl, ac FROM daily WHERE code = ? AND date >= ? "
        "AND cl > 0 AND ac > 0 ORDER BY date",
        (code, (tip_date - timedelta(days=10)).isoformat()),
    ).fetchall()
    splits = []
    for (_, pcl, pac), (d, cl, ac) in zip(rows, rows[1:]):
        factor = (ac / cl) / (pac / pcl)
        if not (1 / SPLIT_MIN_JUMP < factor < SPLIT_MIN_JUMP) \
                and abs(math.log(cl / pcl)) > abs(math.log(ac / pac)):
            d = date.fromisoformat(d)
            if d > tip_date:
                splits.append((d, factor))
            elif d == tip_date:
                logging.warning(
                    f"{code} {tip_date}: split effective on the tip date itself "
                    f"(factor {factor:.4g}); not adjusting, check the tip's levels."
                )
    return splits


def _split_adjust(bars: pl.DataFrame, splits: list[tuple[date, float]]) -> pl.DataFrame:
    """Bars with prices on/after each split converted into pre-split terms,
    so a split inside a tip's window can't read as a target or stop (CVNA
    2026-04-28 was stopped out at -8.43R by its 5-for-1). Volume is left
    alone. In memory only: stored bars stay unadjusted."""
    for split_date, factor in splits:
        on_after = pl.col("local_date") >= split_date
        bars = bars.with_columns(
            [pl.when(on_after).then(pl.col(c) * factor).otherwise(pl.col(c)).alias(c)
             for c in ("op", "hi", "lo", "cl")]
        )
    return bars


def update_outcomes(db: "Database", tablename: str = "outcomes") -> None:
    """Recompute every non-terminal outcomes row against whatever price
    data is currently available. Seeds a new 'pending' row for every tip
    not yet represented (see _seed_new_outcomes()). Safe to call repeatedly
    -- fully recomputes each non-terminal position from scratch each time
    rather than tracking incremental state, consistent with
    _still_open_tips()/unresolved_tips()'s existing wide-recompute-over-
    incremental-state approach.
    """
    db.conn.execute(_DDL_OUTCOMES.format(tablename=tablename))
    existing_cols = {row[1] for row in db.conn.execute(f"PRAGMA table_info({tablename})")}
    if "fill_granularity" not in existing_cols:
        # Migration for a table created before this column existed --
        # harmless/skipped for one created fresh with the current DDL.
        db.conn.execute(f"ALTER TABLE {tablename} ADD COLUMN fill_granularity TEXT")
        # Every row resolved before this column existed was necessarily
        # resolved against intraday_5m -- the daily fallback below is the
        # only other path, and it didn't exist yet. Tag them retroactively
        # so a query filtering on fill_granularity doesn't silently lose
        # this table's entire pre-existing history. Still-open positions
        # need no backfill here -- they get tagged the next time they're
        # actually (re)checked, below.
        db.conn.execute(
            f"UPDATE {tablename} SET fill_granularity = '5m' "  # noqa: S608
            f"WHERE fill_granularity IS NULL AND status NOT IN ('pending', 'open')"
        )
        db.conn.commit()
    if "same_bar" not in existing_cols:
        # Rows closed before this column existed stay NULL here; they can't
        # be told apart from "no same-bar event" without replaying their
        # bars (done once for production by hand, 2026-10-16).
        db.conn.execute(f"ALTER TABLE {tablename} ADD COLUMN same_bar TEXT")
        db.conn.commit()
    _reopen_daily_resolved_with_intraday(db, tablename)
    _seed_new_outcomes(db, tablename)

    for pos in _load_positions(db, tablename, statuses=["pending", "open"]):
        # Same resilience philosophy as tips()'s per-tip try/except: an
        # unattended run over hundreds of positions should never let one
        # bad row (e.g. a tip_details row with a NULL field -- a
        # tips_io.py parsing gap) abort every other position still queued.
        try:
            tip = _load_tip(db, pos["exchange"], pos["tip_date"].isoformat(), pos["tip_n"])
            anchor = tip["tip_date"] if pos["status"] == "pending" else pos["buy_date"]
            bars, granularity = _load_bars_with_fallback(
                db, pos["code"], from_date=anchor, tip_date=tip["tip_date"]
            )
            bars = _completed_sessions_only(bars, pos["code"])
            if bars.is_empty():
                continue
            splits = _splits_after(db, pos["code"], tip["tip_date"])
            if splits:
                logging.info(f"{pos['code']} {pos['tip_date']}: split-adjusting bars {splits}")
                bars = _split_adjust(bars, splits)
            new_pos = _advance_position({**pos, "fill_granularity": granularity}, bars, tip)
            if new_pos != pos:
                _write_position(db, tablename, new_pos)
        except Exception as e:
            logging.error(
                f"Skipping outcomes update for {pos['code']} tip {pos['tip_date']}: "
                f"{type(e).__name__}: {e}. {_resource_snapshot()}"
            )


# ---------------------------------------------------------------------------
# Database class
# ---------------------------------------------------------------------------

def is_connection_closed(conn):
    """Return True if an sqlite3.Connection is closed. Used in
    Database.__enter__() to reopen a connection if needed at the start of
    a with-block."""
    try:
        conn.execute("SELECT 1")
        return False  # Connection is open
    except sqlite3.ProgrammingError as e:
        if "closed" in str(e).lower():
            return True  # Connection is closed
        raise  # Re-raise if it's a different error


class Database:
    """SQLite-backed local cache for EODHD OHLCV data.
    Fetches from EODHD on demand when requested data is not already stored.

    Usage (context manager — recommended):
    with Database("market.db", api_token=os.getenv("EODHD_API_TOKEN")) as db:
        # Seed from a CSV file already on disk
        db.from_csv("ANTO.LSE", Path("anto.csv"), interval="1d", tablename="daily_lse")
        # Fetch directly from EODHD into the cache
        db.fetch("AAPL.US", interval="5m", tablename="intraday_5m")
        # Retrieve (fetches from EODHD if not cached)
        pdf = db.to_pandas("AAPL.US", interval="5m", tablename="intraday_5m", n_days=10)

    Default n_days per interval can be overridden by editing DEFAULT_N_DAYS.
    api_token is optional if you only use from_csv / from_pandas / from_polars
    and never need to hit the EODHD API.

    If `end` is not specified, it defaults to `cached_max` (the latest date in the table),
    not date.today(). This avoids empty results when today's data is not yet available.
    """

    def __init__(
            self,
            db_path: Union[str, pathlib.Path],
            api_token: Optional[str] = None,
            delete_db = False
    ) -> None:
        self.db_path = pathlib.Path(db_path)
        if delete_db and self.db_path.exists():
            print("deleting db at:", self.db_path)
            self.db_path.unlink()
        if not self.db_path.parent.is_dir():
            print("creating dir for db at:", self.db_path.parent)
            self.db_path.parent.mkdir()
        if self.db_path.is_file():
            print("using existing db file at:", self.db_path)
        else:
            print("creating db file at:", self.db_path)

        self.api_token = api_token
        self.conn = sqlite3.connect(self.db_path)

    def __repr__(self):
        return f"eodhd_io.Database object at {self.db_path}, db.conn = {self.conn}"


    # --- context manager ---------------------------------------------------

    def __enter__(self) -> "Database":
        if is_connection_closed(self.conn):
            self.conn = sqlite3.connect(self.db_path)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
        return False
        # the return False tells the interpreter to re-raise whatever exception got raised
        # in the context block (the with clause in the calling code)

    def close(self) -> None:
        self.conn.close()

    # --- private helpers ---------------------------------------------------

    def _require_token(self) -> str:
        if not self.api_token:
            raise ValueError(
                "api_token is required for EODHD network operations. "
                "Pass api_token= to Database.__init__()."
            )
        return self.api_token

    def _table_exists(self, tablename: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tablename,)
        )
        return cur.fetchone() is not None

    def _date_range_in_table(
        self, tablename: str, code: str, is_daily: bool
    ) -> tuple[Optional[date], Optional[date]]:
        """Return (min_date, max_date) for code in tablename, or (None, None)."""
        if not self._table_exists(tablename):
            return None, None
        date_col = "date" if is_daily else "local_date"
        cur = self.conn.execute(
            f"SELECT MIN({date_col}), MAX({date_col}) "  # noqa: S608
            f"FROM {tablename} WHERE code = ?",
            (code,),
        )
        row = cur.fetchone()
        if not row or row[0] is None:
            return None, None
        return (
            date.fromisoformat(row[0]),
            date.fromisoformat(row[1]),
        )

    # --- CSV / DataFrame ingestion (unchanged from v1) ---------------------

    def from_csv(
        self, code: str, csv_path: pathlib.Path, interval: str, tablename: str
    ) -> None:
        """Ingest an EODHD CSV file into the database."""
        if _is_intraday(interval):
            pdf = csv2pandas_intraday(code, csv_path, interval)
        else:
            pdf = csv2pandas_daily(code, csv_path)
        pandas2sqlite(pdf, self.conn, tablename)

    def from_pandas(self, pdf: pd.DataFrame, tablename: str) -> None:
        pandas2sqlite(pdf, self.conn, tablename)

    def from_polars(self, df: pl.DataFrame, tablename: str) -> None:
        polars2sqlite(df, self.conn, tablename)

    # --- EODHD fetch (new in v2) ------------------------------------------

    def fetch(
        self,
        code: str,
        interval: str,
        tablename: str,
        from_date: Optional[date] = None,
        to_date: Optional[date] = None,
    ) -> None:
        """Fetch data from EODHD and store it in the database.
        from_date / to_date are Python date objects.
        If omitted, EODHD returns its full default window (last 120 days for intraday).
        """
        token = self._require_token()
        if _is_intraday(interval):
            from_ts = (
                int(datetime(from_date.year, from_date.month, from_date.day).timestamp())
                if from_date
                else None
            )
            to_ts = (
                int(
                    datetime(
                        to_date.year, to_date.month, to_date.day, 23, 59, 59
                    ).timestamp()
                )
                if to_date
                else None
            )
            if from_ts is not None and to_ts is not None:
                pdf = _fetch_intraday_resolved(self, code, token, interval, from_ts, to_ts)
            else:
                # Same reasoning as the daily else-branch below: alias
                # resolution needs concrete bounds to split at the
                # boundary -- an open-ended fetch can't be resolved.
                pdf = fetch_intraday(code, token, interval, from_ts=from_ts, to_ts=to_ts)
        elif from_date and to_date:
            pdf = _fetch_daily_resolved(self, code, token, from_date, to_date)
        else:
            # ticker_aliases resolution needs concrete dates to split the
            # fetch at the alias boundary -- an open-ended fetch (EODHD's
            # own default window) can't be resolved, so falls back to a
            # plain fetch under `code` as before.
            pdf = fetch_daily(code, token, from_date=from_date, to_date=to_date)
        pandas2sqlite(pdf, self.conn, tablename)

    # --- Retrieval with optional auto-fetch (new in v2) -------------------

    def to_pandas(
        self,
        tablename: str,
        code: Optional[str] = None,
        interval: Optional[str] = None,
        start: Optional[date] = None,
        end: Optional[date] = None,
        n_days: Optional[int] = None,
    ) -> pd.DataFrame:
        """Return table contents as a pandas DataFrame.
        If code and interval are supplied, the method checks whether the requested
        date range is present in the database and fetches from EODHD if not.

        Parameters
        ----------
        tablename : SQLite table name
        code : EODHD ticker (required for auto-fetch)
        interval : "1d", "5m", etc. (required for auto-fetch)
        start : first date to return (Python date)
        end : last date to return (Python date); defaults to cached_max (not date.today())
        n_days : number of trading days to return when start is omitted.
                 Falls back to DEFAULT_N_DAYS[interval] if also omitted.
        """
        is_daily = interval == "1d" if interval else None
        date_col = "date" if is_daily else "local_date"
        # If enough info is given, check cache and fetch if needed
        if code and interval and self.api_token:
            is_daily = not _is_intraday(interval)
            # CHANGED: do not default end to date.today().
            # Today's data may not yet exist (market not yet open, holiday,
            # weekend), which caused n_days=1 to return an empty DataFrame.
            # Instead, fetch up to today so the cache is current, then
            # resolve end to the latest date actually in the table.
            fetch_end = end or date.today()
            if start is None:
                n = n_days or DEFAULT_N_DAYS.get(interval, 30)
                suffix = _suffix(code)
                cal = _get_calendar(suffix)
                # Temporarily set start wide enough to cover n days before
                # fetch_end; we'll re-derive start after the cache is warm.
                start = _n_sessions_before(cal, fetch_end, n - 1)

            cached_min, cached_max = self._date_range_in_table(
                tablename, code, is_daily
            )
            needs_fetch = (
                cached_min is None  # nothing cached yet
                or start < cached_min  # need earlier data
                or fetch_end > cached_max  # need later data
            )
            if needs_fetch:
                # Wide fetch: request a generous window around start/fetch_end
                # to avoid multiple small fetches; INSERT OR REPLACE handles
                # overlap with existing rows.
                if _is_intraday(interval):
                    from_ts = int(
                        datetime(start.year, start.month, start.day).timestamp()
                    ) - 86400
                    to_ts = int(
                        datetime(
                            fetch_end.year, fetch_end.month, fetch_end.day, 23, 59, 59
                        ).timestamp()
                    ) + 86400
                    pdf = _fetch_intraday_resolved(
                        self, code, self.api_token, interval, from_ts, to_ts
                    )
                else:
                    pdf = _fetch_daily_resolved(self, code, self.api_token, start, fetch_end)
                pandas2sqlite(pdf, self.conn, tablename)

            # Re-derive end and start from dates actually in the table.
            # CHANGED: use _start_from_actual_dates() instead of
            # _n_sessions_before() so half-days are counted correctly.
            _, cached_max = self._date_range_in_table(tablename, code, is_daily)
            end = cached_max
            start = _start_from_actual_dates(
                [
                    row[0] for row in self.conn.execute(
                        f"SELECT {date_col} FROM {tablename} WHERE code = ?", (code,)
                    )
                ],
                end,
                n,
            )

        # Now fetch the requested range from the database. date_col is
        # derived from the table's actual schema, not `interval` (which may
        # be None here -- `code`/`interval` are only required for the
        # auto-fetch branch above, not for a plain read), so e.g. a bare
        # to_pandas("daily") works correctly instead of silently defaulting
        # to the intraday column name. Likewise, the `code` filter is only
        # applied when `code` is actually given -- `WHERE code = ?` bound to
        # None matches nothing in SQL, which previously made any code-less
        # call (reading a whole table, as when diffing two db snapshots)
        # silently return zero rows.
        table_cols = {row[1] for row in self.conn.execute(f"PRAGMA table_info({tablename})")}
        date_col = "date" if "date" in table_cols else "local_date"
        query = f"SELECT * FROM {tablename}"
        params = []
        conditions = []
        if code:
            conditions.append("code = ?")
            params.append(code)
        if start:
            conditions.append(f"{date_col} >= ?")
            params.append(start.isoformat())
        if end:
            conditions.append(f"{date_col} <= ?")
            params.append(end.isoformat())
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        pdf = pd.read_sql(query, self.conn, params=params)

        # Restore types
        pdf["datetime"] = pd.to_datetime(pdf["datetime"]).astype("datetime64[us]")
        pdf["timestamp"] = pdf["timestamp"].astype("int64")
        pdf["vo"] = pdf["vo"].astype("int64")
        if "date" in pdf.columns:
            pdf["date"] = pd.to_datetime(pdf["date"]).dt.date
        if "local_date" in pdf.columns:
            pdf["local_date"] = pd.to_datetime(pdf["local_date"]).dt.date

        return pdf

    def to_polars(self, tablename: str, **kwargs) -> pl.DataFrame:
        """Return table contents as a polars DataFrame. Thin wrapper:
        delegates to to_pandas() and converts via pandas2polars()."""
        return pandas2polars(self.to_pandas(tablename, **kwargs))

    def to_csv(self, tablename: str, csv_path: Union[str, pathlib.Path], **kwargs) -> None:
        """Write table contents to a CSV file. Thin wrapper: delegates to
        to_pandas() and writes the result with pandas' own to_csv()."""
        self.to_pandas(tablename, **kwargs).to_csv(csv_path, index=False)
