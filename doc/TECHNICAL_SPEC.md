# Technical Specification — EODHD Data Pipeline

This document is a prompt for a new LLM instance to support continued
development of this codebase. It should be read alongside the actual source
files (eodhd_io.py, tips_io.py, test_eodhd.py).

---

## Project overview

A personal Python library for ingesting stock market data from the EODHD API
into a local SQLite database, with conversion helpers for pandas and polars
DataFrames, and a separate module for parsing stock tip emails from a tipping
newsletter into the same database.

The human (Ian, developer, Melbourne Australia) uses this for backtesting tips
from a stock tipping newsletter against actual EODHD price data.

**Where it runs (2026-12-08):** venus (Mac), account `eodhd`, work dbs in
`~/data`, nothing scheduled: extract builds, bulk fetches and alias
research, by hand. The scheduled capture jobs are on mars: the IG job is
copytrade's (`copytrade-ig-margins.timer`, from 2026-12-07); the
optionable capture still runs from mars's eodhd2 checkout until it's
handed over too. The tips pipeline is retired (2026-12-07). See
`doc/DESIGN_DECISIONS.md`, "eodhd2 moves to venus".

---

## File structure

```
eodhd_io.py   — core data pipeline: CSV parsing, format conversion, SQLite
                persistence, EODHD network fetch, Database class
tips_io.py    — email parsing: StockDataAnalytics .eml → pandas → SQLite
test_eodhd.py — pytest suite covering both modules
```

The split between eodhd_io.py and tips_io.py is deliberate. tips_io.py has
no import dependency on eodhd_io.py. The tips() function in eodhd_io.py
imports Database from eodhd_io and is the only coupling point.

---

## eodhd_io.py — full specification

### Column contracts

**Daily DataFrame:**
| Column    | pandas dtype     | polars dtype     | SQLite   |
|-----------|-----------------|-----------------|---------|
| code      | StringDtype      | pl.Utf8         | TEXT    |
| timestamp | int64            | pl.Int64        | INTEGER |
| datetime  | datetime64[us]   | pl.Datetime(us) | TEXT "YYYY-MM-DD HH:MM:SS" |
| date      | object (date)    | pl.Date         | TEXT "YYYY-MM-DD" |
| op hi lo cl ac | float64   | pl.Float64      | REAL    |
| vo        | int64            | pl.Int64        | INTEGER |

**Intraday DataFrame:**
| Column     | pandas dtype    | polars dtype     | SQLite  |
|------------|----------------|-----------------|---------|
| code       | StringDtype     | pl.Utf8         | TEXT    |
| timestamp  | int64           | pl.Int64        | INTEGER |
| datetime   | datetime64[us]  | pl.Datetime(us) | TEXT    |
| local_date | object (date)   | pl.Date         | TEXT "YYYY-MM-DD" |
| local_time | str (optional)  | pl.Time         | TEXT "HH:MM:SS" (optional col) |
| op hi lo cl | float64        | pl.Float64      | REAL    |
| vo         | int64           | pl.Int64        | INTEGER |

Note: intraday has no `ac` (adjusted close) column.
Note: `local_time` is added by `add_local_time()`, not by `csv2pandas_intraday()`.
Note: `datetime` is always UTC tz-naive. `local_date` and `local_time` are in
      exchange local timezone, derived from `timestamp` + the timezone in
      EXCHANGE_INFO for that exchange suffix.

### Primary keys
Both daily and intraday tables use `PRIMARY KEY (code, timestamp)`.
All writes use `INSERT OR REPLACE` — re-importing is idempotent.

### EXCHANGE_INFO dictionary
Module-level dict keyed by EODHD exchange suffix (without dot):
```python
EXCHANGE_INFO = {
    "LSE": {"calendar": "XLON", "tz": "Europe/London",
            "open": time(8,0), "close": time(16,30)},
    "US":  {"calendar": "XNYS", "tz": "America/New_York",
            "open": time(9,30), "close": time(16,0)},
    "AU":  {"calendar": "XASX", "tz": "Australia/Sydney",
            "open": time(10,0), "close": time(16,0)},
}
```
To add a new exchange: append one entry here. Everything else picks it up.

### Default policy dictionaries (module-level)
```python
DEFAULT_N_DAYS = {"1d": 60, "1m": 5, "5m": 10, "1h": 20}
DEFAULT_N1 = 20  # trading days before tip date for tips()
DEFAULT_N2 = 20  # trading days after tip date for tips()
```

### Public functions

**csv2pandas_daily(code: str, csv_path: Path) -> pd.DataFrame**
- Reads EODHD daily CSV (ISO date format YYYY-MM-DD, NOT D/M/YYYY — Typora
  reformats dates and earlier code assumed D/M/YYYY incorrectly)
- Derives `timestamp` and `datetime` from official UTC market open via
  exchange_calendars — NOT from the CSV (which has no time)
- Clips rows before cal.first_session; warns with count; raises if all clipped
- Pads missing trading sessions with zero volume, prices carried forward
  (ffill). Weekends and exchange holidays are excluded by exchange_calendars.
- exchange_calendars XNYS only goes back to 2006-06-30. Earlier data is
  clipped. This is intentional.

**csv2pandas_intraday(code: str, csv_path: Path, interval: str) -> pd.DataFrame**
- interval: "1m", "5m", "1h" etc.
- EODHD intraday CSV has columns: Timestamp, Gmtoffset, Datetime, OHLCV
  Datetime is ISO format "YYYY-MM-DD HH:MM:SS" (quoted in CSV)
  Gmtoffset is always 0 (EODHD normalises to UTC). Both Gmtoffset and
  Datetime are dropped; all time info comes from Timestamp (Unix epoch).
- Derives local_date from timestamp + exchange tz (ZoneInfo)
- Pads missing bars (between first and last bar of each day) with zero
  volume. Padding timestamps themselves are generated per local trading
  day (does NOT invent timestamps between days), but price forward-fill
  runs once across the full, chronologically-sorted result, not per day
  — so a day's leading bar(s) (e.g. a blank-OHLC row from EODHD itself:
  no real trade yet at market open) carry forward the previous trading
  day's last real close, rather than being left NULL for having nothing
  to fill from within that day alone (see doc/DESIGN_DECISIONS.md, "the
  look-ahead-bias question, resolved 2026-10-08"). Only the very first
  bar of a ticker's entire fetched history (no earlier day at all) can
  still come out NULL.
- Raises ValueError with a clear message if the response has the right
  columns but zero data rows (e.g. no intraday history at all for this
  ticker/window), rather than reaching `pd.concat([])` in the padding loop
  below and failing with an opaque "No objects to concatenate".

**add_local_time(pdf: pd.DataFrame) -> pd.DataFrame**
- Intraday only. Raises ValueError on daily DataFrames.
- Requires all rows to share the same exchange suffix in `code`. Raises
  ValueError on mixed suffixes with a message explaining split-add-rejoin.
- Adds local_time as "HH:MM:SS" string, inserted immediately after local_date.
- Does not mutate input — returns a new DataFrame.
- For mixed-exchange data: split by suffix, add_local_time each, concatenate.

**pandas2polars(pdf) -> pl.DataFrame**
- Converts date/local_date (Python datetime.date) to pl.Date
- datetime -> pl.Datetime("us")
- timestamp -> pl.Int64, vo -> pl.Int64
- local_time, if present, parsed from its "HH:MM:SS" string into pl.Time
  (a genuine time type, not text -- see doc/DESIGN_DECISIONS.md, "local_time
  gets a real Time type")

**polars2pandas(df) -> pd.DataFrame**
- Inverse of pandas2polars. datetime restored to datetime64[us] (not ns).
- date/local_date restored to Python datetime.date (object dtype)
- local_time, if present, comes back as Python datetime.time objects
  (object dtype) -- polars' own to_pandas() does this automatically for a
  pl.Time column, no explicit handling needed

**pandas2sqlite(pdf, db, tablename)**
- db: sqlite3.Connection OR str/Path (auto-opened and closed if Path/str)
- Creates table with correct DDL if not exists
- local_time (TEXT NOT NULL) is part of the intraday DDL itself; ALTER
  TABLE ADD COLUMN only fires as a migration path for a table created
  before local_time was part of that DDL
- Accepts local_time as either a Python datetime.time object or a string;
  a None local_time raises sqlite3.IntegrityError (NOT NULL) rather than
  being silently written as the literal string "None"
- INSERT OR REPLACE for idempotency

**sqlite2pandas(db, tablename) -> pd.DataFrame**
- Detects daily vs intraday from column names (date vs local_date)
- Restores date types from TEXT
- Detects local_time column presence and includes it if present

**polars2sqlite(df, db, tablename)**
- Thin wrapper: polars2pandas → pandas2sqlite

**fetch_daily(code, api_token, from_date=None, to_date=None) -> pd.DataFrame**
- Calls EODHD /api/eod/{code} with from/to as YYYY-MM-DD strings
- Returns same schema as csv2pandas_daily
- Uses io.StringIO to pipe response through csv2pandas_daily

**fetch_intraday(code, api_token, interval, from_ts=None, to_ts=None) -> pd.DataFrame**
- EODHD intraday uses Unix timestamps for from/to, NOT ISO dates
- Max window: 120 days for 1m, 600 days for 5m, 7200 days for 1h
- Intraday data available from October 2020 only
- Returns same schema as csv2pandas_intraday

**tips(db: Database, tip_list: list[tuple[str, date]], tablename: str,
       interval: str, n1=None, n2=None)**
- Standalone function (not a Database method)
- For each (code, tip_date): fetches n1 days before through n2 days after
- Uses calendar-day window for fetch (NOT session count) to capture half-days
  that exchange_calendars omits (e.g. July 3rd before Independence Day)
- Trims using actual dates in returned data, not session counts
- INSERT OR REPLACE: safe to run as daily scheduled job
- Requires db.api_token to be set
- A per-tip fetch/store failure is logged (with a memory/disk snapshot via
  `_resource_snapshot()`) and skipped rather than aborting the whole call
- For intraday fetches, an empty-but-valid EODHD response
  (`_NoIntradayData`) is recorded in `intraday_unavailable` (PK `(code,
  tip_date, tablename)`, plus `checked_on`) before being logged/skipped
  like any other failure; a later successful fetch for the same tip
  deletes the row. This is the confirmation the outcomes daily-bar
  fallback requires.
- For intraday fetches, calls `add_local_time()` on the result before
  trimming/storing -- `fetch_intraday()`/`csv2pandas_intraday()`
  deliberately don't include `local_time` themselves (see
  `doc/DESIGN_DECISIONS.md`, "local_time is optional"), so `tips()` is
  where it's added deliberately, since it's the one place intraday data
  actually gets written to the db

**unresolved_tips(db, tip_list, tablename, interval="1d", n1=None, n2=None)
-> pd.DataFrame**
- Tips whose backfill window has fully elapsed (`tip_date + n2*2+5` calendar
  days is in the past) but whose price coverage in `tablename` is still
  short of n2 days. Coverage is distinct dates within the tip's own
  window (`tip_date` .. `tip_date + n2*2+5`), so another tip's later rows
  for the same ticker don't count, and a day of intraday bars counts once
  (both fixed 2026-10-15). The closed counterpart to daily_update.py's
  `_still_open_tips()`. Usually means the ticker was renamed, split, or
  merged (EODHD doesn't follow a ticker through those events) rather than
  an actual loss -- see `ticker_aliases` below and
  doc/DELISTING_RESEARCH_2026-09-30.md.
- Returns (not drops) these tips: `code, tip_date, actual_days,
  last_available_date` -- see doc/DESIGN_DECISIONS.md on why this is
  surfaced rather than silently filtered (survivorship bias).

### outcomes: simulated trade outcomes

**Table** `outcomes`: PK `(code, tip_date)`. Columns: `exchange`, `tip_n`
(back-reference to the source `tip_details` row), `status` (`CHECK`-
constrained: `pending`, `aborted`, `expired_unfilled`, `open`,
`closed_target`, `closed_stop`, `closed_time`), `buy_date`,
`buy_timestamp`, `buy_local_time`, `buy_trigger_price`, `buy_price`,
`buy_bar_volume`, `risk_per_share`, the `sell_*`/`profit_per_share`/
`r_multiple` equivalents, and `fill_granularity` (`'5m'` or `'1d'`, no
DB-level CHECK -- see below). See `doc/DESIGN_DECISIONS.md` ("outcomes
design") for the full rationale behind every column and the status enum.

**update_outcomes(db, tablename="outcomes") -> None**
- Seeds a `pending` row (via `_seed_new_outcomes()`) for every tip not yet
  present, deduping same-day duplicate tickers to the lowest `tip_n`
  (logged).
- Recomputes every `pending`/`open` row against currently-available
  `intraday_5m` data, from scratch each call (not incremental). Bars dated
  on/after today in the exchange's timezone are ignored
  (`_completed_sessions_only()`), so a session not yet closed never
  decides a trigger.
- Falls back to `daily` bars (`_load_bars_with_fallback()`) when a ticker
  has zero `intraday_5m` rows at all, its window has permanently
  closed, **and** EODHD itself confirmed it has no intraday data for that
  tip (a row in `intraday_unavailable`, written by `tips()`) -- e.g.
  thinly-traded closed-end funds EODHD never ticks intraday for at any
  granularity. An empty table alone isn't enough: it can just mean
  "never fetched". The resolved row is tagged
  `fill_granularity='1d'` (vs `'5m'` for the normal path) since daily
  bars are lower-fidelity (same-bar target/stop collisions are far more
  common with no intrabar ordering) -- see `doc/DESIGN_DECISIONS.md`,
  "Daily-bar outcomes fallback".
- Before recomputing, `_reopen_daily_resolved_with_intraday()` deletes any
  `fill_granularity='1d'` row whose ticker now has `intraday_5m` bars
  on/after its tip_date, so it's reseeded `pending` and redone at 5m --
  terminal rows are otherwise never revisited.
- Triggers only fire inside the tip's own windows (`_window_bars()`):
  entry/abort on days 0..`holding_period_low` from tip_date, target/stop on
  days 0..`holding_period_high` from buy_date. The price table holds bars
  for the same ticker well beyond these (other tips' fetches), and before
  2026-10-16 the scans were unbounded -- see `doc/DESIGN_DECISIONS.md`,
  "outcomes triggers are bounded to the tip's own windows".
- `pending` -> `aborted` (stop breached before ever entering, by a bar
  that didn't also reach the zone or that opened at/below the stop) /
  `open` (entry zone touched -- including a bar that also reached the
  stop, which then stops out on that bar) / `expired_unfilled` (window
  closed, neither happened) / stays `pending` (window still open).
- `open` -> `closed_target` / `closed_stop` (same-bar collision: assumes
  `closed_stop`, logs a warning) / `closed_time` (the deadline day's last
  *real* bar's close) / stays `open`.
- `same_bar` records which levels the exit bar touched when one bar
  covered more than one (`entry_target`, `entry_stop`, `entry_target_stop`,
  `target_stop`), else NULL. Full column-by-column semantics for analysis
  are in `doc/OUTCOMES_SCHEMA.md`.
- Fill prices: `_level_crossed()`/`_zone_touched()` fill at the crossed
  level/boundary, or the bar's open if the bar gapped past it (gap
  direction is realistic, not symmetric -- see `doc/DESIGN_DECISIONS.md`).
  `_apply_slippage()` (flat `DEFAULT_SLIPPAGE_BPS`, a parameter so a
  volume-conditioned model can replace it later) is applied on top of
  every fill.
- Every trigger check (`_check_pending()`/`_check_open()`, including the
  time-exit fill) only considers `vo > 0` bars -- a zero-volume bar has no
  real executable price to trigger against, whether EODHD never returned
  a row for that slot or returned one with blank OHLC fields (both
  normalize to `vo == 0` in `csv2pandas_intraday()`). "Delay all trades
  until a bar with volume" -- see `doc/DESIGN_DECISIONS.md`, "outcomes
  only triggers on real-volume bars".
- Trading-day window boundaries (`_entry_window_closed()`/
  `_time_exit_due()`) count actual dates present in `intraday_5m`, not
  `exchange_calendars` sessions -- same half-day correctness as
  `_start_from_actual_dates()`. `tip_date`/`buy_date` count as day 0. This
  still counts every calendar day present regardless of real volume --
  window-closing is a question of elapsed time, not of execution.
- Bars on/after a split inside the tip's window are converted into the
  tip date's price terms first (`_splits_after()` reads the split from the
  jump in daily `ac`/`cl`; `_split_adjust()` scales op/hi/lo/cl in memory;
  stored bars stay unadjusted).
- `_advance_position()` chains a position through multiple status
  transitions within one call (e.g. enter and exit within the same batch
  of new bars) via a `{status: checker}` dispatch table, so it never lags
  a cycle waiting for the next scheduled run.

### ticker_aliases: smoothing renamed / split / merged / cashed-out tickers

**Table** `ticker_aliases`: `old_code TEXT, new_code TEXT, effective_date
TEXT, ratio REAL DEFAULT 1.0, cash_price REAL, reason TEXT, PRIMARY KEY
(old_code, effective_date)`. Exactly one of `new_code`/`cash_price` must be
set (enforced by a CHECK constraint and in `add_ticker_alias()`).

**add_ticker_alias(db, old_code, effective_date, new_code=None, ratio=1.0,
cash_price=None, reason=None)**
- Records that `old_code`'s series should, from `effective_date` onward,
  resolve via `new_code` (price = `ratio * new_code`'s price) or a fixed
  `cash_price` (cash-for-scrip takeover, no successor security).
- `effective_date` is a practical cutover date (when fetching `old_code`
  directly stops being useful), which can lag the real corporate-action
  date if EODHD kept serving `old_code` for a while afterward -- record the
  real date/details in `reason`.
- Takes effect on the next fetch through `tips()`/`Database.fetch()`/
  `Database.to_pandas()` -- no separate backfill step.
- Seeded 2026-09-30 with 5 rows: GMGI.US->MRDN.US, FDP.US->DMC.US,
  VSCO.US->VSXY.US, FLGC.US->ZSTK.US (all ratio 1.0), LBRDA.US->CHTR.US
  (ratio 0.236). 27 rows as of 2026-10-22 -- see `doc/TICKER_ALIASES.md`
  for the full list with reasons, plus tips investigated where no alias
  applies. Add a line there whenever an alias is added.

### Database class

```python
Database(db_path: str|Path, api_token: str = None)
```

Context manager (`with Database(...) as db:`). Holds one open SQLite
connection for its lifetime.

**Methods:**
- `from_csv(code, csv_path, interval, tablename)` — "1d" routes to daily
- `from_pandas(pdf, tablename)`
- `from_polars(df, tablename)`
- `to_pandas(tablename, code=None, interval=None, start=None, end=None, n_days=None)`
  When code+interval+api_token all present: auto-fetches from EODHD if the
  requested range is not cached. Uses wide fetch + INSERT OR REPLACE.
  end defaults to cached_max (not date.today()) — avoids empty results when
  today's data hasn't been published yet.
  n_days uses _start_from_actual_dates (not _n_sessions_before) so half-days
  are counted correctly.
  Daily auto-fetches route through `_fetch_daily_resolved()` (ticker_aliases
  resolution) rather than calling `fetch_daily()` directly; intraday
  auto-fetches route through `_fetch_intraday_resolved()` the same way.
  code/start/end are all independently optional for a plain (non-fetching)
  read: `to_pandas(tablename)` with no other args returns the whole table.
  date_col (`date` vs `local_date`, needed when start/end are given) is
  detected from the table's actual schema via `PRAGMA table_info`, not from
  `interval` — correct even when `interval` itself wasn't passed.
- `to_polars(tablename, **kwargs)` — delegates to to_pandas
- `to_csv(tablename, csv_path, **kwargs)`
- `fetch(code, interval, tablename, from_date=None, to_date=None)`
  Daily fetches route through `_fetch_daily_resolved()` and intraday
  fetches through `_fetch_intraday_resolved()`, but only when both
  from_date/to_date (daily) or both from_ts/to_ts (intraday) are given —
  ticker_aliases resolution needs concrete bounds to split at the alias
  boundary, so an open-ended fetch (dates omitted, EODHD's own default
  window) falls back to a plain `fetch_daily()`/`fetch_intraday()` call
  instead.
- `_table_exists(tablename) -> bool`
- `_date_range_in_table(tablename, code, is_daily) -> (date|None, date|None)`

### Private helpers

**_suffix(code) -> str**: extracts exchange suffix, raises ValueError if unknown
**_get_calendar(suffix) -> ExchangeCalendar**: cached via _calendar_cache dict
**_session_open_ts(cal, session) -> int**: UTC epoch of market open
**_n_sessions_before(cal, ref_date, n) -> date**: n=0 returns ref_date
**_start_from_actual_dates(all_dates, end_date, n) -> date**:
  Counts back through dates actually returned by EODHD (not calendar sessions).
  This is the correct way to compute start for n_days — it counts half-days
  that exchange_calendars omits. Used in to_pandas() after fetch.
**_interval_to_freq(interval) -> str**: "5m" → "5min", "1h" → "1h"
**_is_intraday(interval) -> bool**: interval != "1d"
**_lookup_alias(db, code) -> dict | None**: earliest `ticker_aliases` row
  for `code`, or None. Returns None (not an error) if the table doesn't
  exist yet.
**_generate_cashout_rows(code, from_date, to_date, cash_price) -> pd.DataFrame**:
  flat, zero-volume rows at `cash_price` for every real trading session in
  range — the cash-for-scrip branch of alias resolution.
**_fetch_daily_resolved(db, code, api_token, from_date, to_date) -> pd.DataFrame**:
  `fetch_daily()`, but splits the requested range at any applicable
  `ticker_aliases` boundary and resolves the post-boundary segment via
  `new_code` (price-scaled by `ratio`, recursing for chained renames) or
  `_generate_cashout_rows()`. Always returns a DataFrame labelled `code`
  throughout, schema-identical to `fetch_daily()`'s own output. Volume is
  not rescaled across an alias boundary.
**_fetch_intraday_resolved(db, code, api_token, interval, from_ts, to_ts) -> pd.DataFrame**:
  intraday equivalent of `_fetch_daily_resolved()` — same behavior, Unix
  timestamps instead of dates. A cash-for-scrip alias resolves to
  `_generate_intraday_cashout_rows()`: flat, zero-volume bars at
  `cash_price` for every bar slot of every session from `effective_date`
  (see `doc/DESIGN_DECISIONS.md`, "Intraday cash-out bars").

### Known limitations / gaps

1. **exchange_calendars half-days**: The library does not model half-day
   sessions (e.g. July 3rd before Independence Day). The fetch window uses
   calendar-day buffers to work around this, but padding logic still skips
   half-days (no padded rows are added for them). The data IS stored if
   EODHD returns it; it just won't be padded if missing.

2. **exchange_calendars coverage start**: XNYS starts 2006-06-30. Pre-2006
   daily data is clipped and warned about. This is by design — timestamps
   before that date cannot be reliably derived. EODHD from/to parameters
   should be used to avoid downloading pre-2006 data in the first place.

3. **v2.0 lazy fetch not complete**: tips() and Database.to_pandas() will
   auto-fetch from EODHD when data is missing, but there is no URL
   construction for arbitrary historical gaps. The plan is to use the
   timestamp column (which holds UTC market open epoch) to construct EODHD
   download URLs for missing date ranges. This is explicitly deferred.

4. **Only .US suffix tips**: tips_io.py appends ".US" to all tickers. The
   tipping service (StockDataAnalytics) only covers US stocks.

---

## tips_io.py — full specification

### Purpose
Parses StockDataAnalytics daily tip emails (.eml format) into two DataFrames
and SQLite tables. No dependency on eodhd_io.py.

### Card format
Every captured email (April 2026 through the current archive — no exceptions
found across 166 emails) uses the same layout: tips 1-3 use the "full-detail"
card format (printed number + score bar), tips 4-20 use the "compact" format
(bar only, no printed number). `_parse_tip_card()` selects the branch purely
positionally, via `if tip_n <= 3:` — there is no HTML-based format
discriminator (e.g. checking for a specific font-size or element type). If a
future email ever puts a different number of tips in the full-detail format,
this positional check would need to change.

### Card anchor
Each tip card is a `<td>` with `border-bottom: 1px solid` in its style,
containing exactly one unique stockdataanalytics.com/news/ link.
`_find_card_td(a_tag)` walks up from the link's `<a>` tag to find this td.
Unique links are deduplicated by URL path (stripping query string).

### Full card fields extracted
code (ticker + ".US"), url, name, sector, win_probability (int),
entry_zone_low, entry_zone_high, target, stop (all float),
expected_reward (float, positive), expected_risk (float, positive),
expected_return (float, signed), holding_period_low, holding_period_high
(int), pattern_quality_score, setup_score, risk_reward_score,
context_score (float), pattern_quality_colour, setup_colour,
risk_reward_colour, context_colour (int 1-4)

Since the newsletter's 2026-08-31 template change (see
`doc/DESIGN_DECISIONS.md`, "newsletter template change 2026-08-31"),
`expected_reward`/`expected_risk` come from an `18px` 4-column strip
(Exp. Reward / Exp. Risk / Exp. Return / Trade R:R; `Trade R:R` not
captured) rather than their original `20px` labeled pair -- both sizes
are checked so pre-2026-08-31 archived emails still parse the same way.
`holding_period_low`/`high` similarly try the original labeled pair
first, falling back to a text-scan for "N-Md hold" folded into the Win
Probability caption on/after that date.

### Compact card fields extracted
Same fields EXCEPT: name is None, and (since 2026-08-31) expected_reward/
expected_risk are always NULL -- the newsletter dropped that breakdown
for compact cards entirely, replacing it with expected_return alone (see
below). Order: PQ, Setup, R:R, Context. Pre-2026-08-31, reward/risk/hold
came from a single metrics paragraph; the newsletter's own reward/risk
figures are not recoverable by recomputing from entry/target/stop -- they
were a probability-weighted model output, not simple arithmetic (verified
against a worked pre-change example).

### expected_return (added 2026-10-09)
The newsletter's net expected-value figure, shown on both card formats
since the 2026-08-31 template change (e.g. "Exp. Return" on full cards,
"+$X.XX exp. return" on compact cards). Unlike `expected_risk`, the sign
is kept (a net expectancy can legitimately be negative) -- except the
newsletter itself omits the sign when the figure rounds to exactly $0.00
("$0.00 exp. return", no leading `+`), so the parser's regex treats the
sign as optional. NULL for every tip before 2026-08-31 (the newsletter
didn't show it yet).

The four `..._score` fields ARE populated for compact cards too (as of the
2026-09-12 unification, see `doc/DESIGN_DECISIONS.md`) — but as an *estimate*
reconstructed from the score bar's filled pixel height, not a printed number
(the compact HTML never shows one). Precision is roughly +/-0.75-1.7 points
depending on category — see `doc/LIMITATIONS.md`. Bar colours are read from
the bar's fill background colour directly (not from a number's text colour,
since there is no number to read the colour off of).

### Score scale and colour scheme
Each of the four qualities has its own maximum, confirmed against every
captured email's own "Total Score: X / 98" (`CATEGORY_MAX` in tips_io.py):
- pattern_quality: 40
- setup: 20
- risk_reward: 18
- context: 20  (sums to 98)

Colour is an integer traffic-light scale (stored in _COLOUR_INT):
- 1 = green   (#22c55e)
- 2 = yellow  (#eab308, #ca8a04)
- 3 = orange  (#f97316)
- 4 = red     (#ef4444)

The colour bucket is a fixed function of `score / category_max`, identical
across all four qualities and both card formats (verified against all
13,040 score bars in the captured corpus, zero exceptions):
- >= 0.75  -> green
- 0.50-0.74 -> yellow
- < 0.50   -> orange (red never observed on a per-tip quality score)

The parser cross-checks the colour it read from the HTML against the colour
this rule implies from the score, and logs a warning (does not raise) on any
mismatch — see `_check_colour_consistency()`.

### expected_risk sign convention
expected_risk is always stored as a POSITIVE number (the absolute value of
the loss). The full card HTML shows "-$0.52" and the code stores 0.52.
The compact card HTML shows "-$0.18" and the code stores 0.18.
This applies to both full and compact card formats.

### tip_n
1-based position within the email (order of first appearance in HTML,
after deduplication). Not explicitly in the HTML.

### SQLite tables
**tip_exchange**: PRIMARY KEY (exchange, tip_date)
**tip_details**: PRIMARY KEY (exchange, tip_date, tip_n)
Both use INSERT OR REPLACE. Colour columns are INTEGER (nullable Int64 in pandas).

### Public functions
- `parse_tip_email(eml_path) -> (exchange_df, tips_df)`
- `parse_tip_emails([paths]) -> (exchange_df, tips_df)` — concatenated
- `tips_exchange2sqlite(exchange_df, tips_df, db, exchange_tablename, tips_tablename)`
- `tips_sqlite2pandas(db, exchange_tablename, tips_tablename, start, end)`

---

## scripts/daily_update.py — nightly automation

**Retired 2026-12-07** with the tips pipeline (the sda project was
discontinued): its timers are removed, and `refdata.db` (formerly
`sda.db`) no longer holds `tip_details`, `outcomes` or the price tables.
The code is kept, and this section describes it as it ran. See
`doc/DESIGN_DECISIONS.md`, "Tips pipeline retired; sda.db becomes
refdata.db".

Run by three separate systemd timer/service pairs in `ops/`
(`eodhd-daily-update.timer`, `-1d.timer`, `-5m.timer`) via
`ops/run_daily_update.sh`, which pulls the canonical db from remote storage
(rclone), runs this script, and pushes it back. The script itself is
storage-agnostic — it just reads/writes whatever `--db-path` points at.

`--mode {tips-only,daily-price,intraday-price,all-price,backfill}`
(required) selects what a run actually fetches -- see
`doc/DESIGN_DECISIONS.md` ("Price fetch every day: --mode all-price"):
- **all-price** (the scheduled run: Saturdays 04:00 New York via
  `eodhd-daily-update-1d.timer`; weekdays too via `eodhd-daily-update.timer`
  from 2026-10-29 to 2026-11-20, disabled since -- see
  `doc/DESIGN_DECISIONS.md`, "Weekly runs again"):
  fetches daily OHLCV into `PRICE_TABLENAME` ("daily"), then 5-minute
  OHLCV into `INTRADAY_TABLENAME` ("intraday_5m"), then updates outcomes.
  Saturday's run also takes the weekly snapshot.
- **tips-only**: parses emails only, no price fetch.
- **daily-price** / **intraday-price**: one price table only (manual runs;
  `intraday-price` was the Sunday run before 2026-10-29).

Each run:
1. Downloads unseen tip emails (`email_downloader.download_emails`,
   `unseen_only=True`) — every mode does this, since it's cheap and the
   whole point of the weekday runs.
2. If any arrived, parses them and writes `tip_exchange` / `tip_details`
   (`parse_tip_emails`, `tips_exchange2sqlite`).
3. If `--mode` is `tips-only`, stops here (after step 5 below) — no price
   fetch. Otherwise, builds `tip_list` for `tips()` from **two** sources,
   unioned: tips parsed just now, plus every `(code, tip_date)` already in
   `tip_details` with `tip_date >= date.today() - (n2*2+5)` calendar days
   (`_still_open_tips()`). The cutoff mirrors the calendar-day buffer
   `tips()` uses internally, so it's exactly as generous as the window
   `tips()` will actually try to fill. The union is sorted by
   `(tip_date, code)` before use -- a plain `set`'s iteration order is
   hash-based and scrambles from run to run, which makes the log (and
   diagnosing a failure from it) much harder to follow.
4. Calls `tips()` with the sorted list once per tablename/interval for
   the current `--mode` (`MODE_PRICE_CONFIG`; daily then 5m for
   `all-price`), if the list is non-empty (logs and skips otherwise). If
   `--mode` is `intraday-price` or `all-price`, also calls
   `eodhd_io.update_outcomes(db)` right after -- the `outcomes` table's
   trigger logic is entirely 5-minute-bar based, so it has nothing new to
   work with until `intraday_5m` does (see `doc/DESIGN_DECISIONS.md`,
   "outcomes design"). Not run for `daily-price`/`tips-only`.
5. Calls `_log_unresolved_tips(db)`: builds the *full* tip history via
   `_all_tips()` (unlike `_still_open_tips()`, this is not cutoff-filtered
   -- `unresolved_tips()` specifically needs tips whose window has already
   closed) and calls `eodhd_io.unresolved_tips()` against it. Logs a
   `WARNING` listing every flagged tip (code, tip_date, actual_days,
   last_available_date) if any, else an `INFO` "no unresolved tips" line.
   Runs every time regardless of `--mode` (including `tips-only`, and
   regardless of whether step 4 had anything to do), so this surfaces on its
   own rather than needing someone to remember to run `unresolved_tips()`
   manually. See `doc/DESIGN_DECISIONS.md` ("ticker_aliases...") for what to
   do with a flagged tip. Checks both `PRICE_TABLENAME` ("daily") and
   `INTRADAY_TABLENAME` ("intraday_5m", since 2026-10-14), one log line
   each; in the intraday check, tips whose outcome has
   `fill_granularity='1d'` (EODHD has no intraday for them) are counted
   rather than listed. A missing price table is skipped with an `INFO`
   line. Takes ~10s against the full production history.
6. Calls `_log_stale_tickers(db)`: warns about any tip at least
   `STALE_TICKER_MIN_AGE_DAYS` (7) old whose symbol has no `daily` bars in
   the `STALE_TICKER_LOOKBACK_DAYS` (14) up to tip_date, skipping tickers
   that already have an alias effective by tip_date. The newsletter charts
   a stock before tipping it, so this means it tipped under an old ticker
   (BLBX, ELWS) -- caught a week after the tip rather than once the window
   closes. The entry zone is logged to compare against candidate
   successors' closes. Runs every mode, like step 5.
7. Calls `_log_dead_intraday(db)`: warns about any ticker with days inside
   a tip's window (`tip_date` .. `+n2*2+5`) where `intraday_5m` has bars but
   none with volume while the `daily` bar traded at least
   `DEAD_INTRADAY_MIN_DAILY_VO` (5000) shares. After a rename EODHD keeps
   serving the old symbol's daily bars for weeks while its 5m bars go empty
   (SBLX, RVYL), which steps 5 and 6 can't see. One line per ticker: day
   count, first..last day, tip dates. Runs every mode; ~9s on production.

This backfill step exists because the newsletter arrives before US market
open: the first time a brand-new tip is seen, `tips()` can only fetch the n1
days *before* tip_date — the n2 days *after* don't exist in EODHD yet.
Without re-requesting a tip on later runs, that post-tip-date window (the
part needed to score the tip's outcome) would never get filled in. See
`doc/DESIGN_DECISIONS.md` ("daily_update.py re-requests still-open tips") for
the full rationale, including why this uses a calendar-day cutoff rather than
checking actual row coverage in the price table.

### Weekly db snapshots and the disk-space alert (added 2026-10-11)
On Saturdays, `run_ig_margins.sh` (copytrade's copy since 2026-12-07) takes a dated snapshot of the db
directly on the remote (server-side `rclone copyto`, e.g. `refdata.db` →
`refdata.2026-12-12.db`), whether or not that day's IG file was new, and
prunes snapshots older than `SNAPSHOT_RETENTION_DAYS` (default 28).
`snapshot_and_prune()` is in `ops/lib_rclone_sync.sh`; until 2026-12-07
the Saturday tips run called it. See
`doc/DESIGN_DECISIONS.md` ("Weekly db snapshots + retention") for the exact
matching/pruning rules and why this is safe to automate.

Disk-space monitoring (of mars) is a separate concern, on its own hourly systemd timer
(`eodhd-disk-space-alert.timer` → `ops/check_disk_space.sh`), not tied to
this script's schedule — see `doc/DESIGN_DECISIONS.md` ("disk-space alert").
It alerts via `~/repos/alerts`' existing email/SMS notifier when free space
on `/` drops below 1 GiB.

Every service also has `OnFailure=eodhd-failure-alert@%n.service`, which
runs `ops/notify_failure.sh` to send the same SMS/email alert, with the
failed run's last log lines. `ops/lib_rclone_sync.sh` refuses to keep a
pulled db, or push one, unless it's the expected size and a SQLite file.
See `doc/DESIGN_DECISIONS.md` ("sda.db replaced by an error page").

### Historical tip backfill (added 2026-10-12)
`--mode backfill` (with required `--start-date`/`--end-date`, inclusive)
parses and fetches tips for a historical date range the normal runs never
covered — production's automation only ran reliably from 2026-08-05
onward. It downloads only the emails in that window (`download_emails()`'s
new `since_date`/`before_date` IMAP filter, built by
`_build_search_criteria()`), with `mark_seen=False` so it never disturbs
the normal weekday run's unseen-mail state, then fetches **both**
`daily`/`1d` and `intraday_5m`/`5m` price windows for exactly the tips
parsed and calls `update_outcomes()` — unlike the other price-fetching
modes there's no `_still_open_tips()` cutoff union, since a tip from
months ago is long past its window being "still open".

`ops/run_daily_update.sh` drives the actual date range, batching it via
`BACKFILL_BATCH_DAYS` (default 14 calendar days) and tracking progress in
`ops/backfill_state`, on its own temporary `eodhd-tip-backfill.timer`
(weekdays only). See `doc/DESIGN_DECISIONS.md` ("Historical tip backfill")
for the full batching/state-advance design and why the ticker-alias
research this surfaces stays a manual step.

## scripts/get_ig_margins.py — daily IG tiered-margin load (added 2026-10-12)

**Run by copytrade since 2026-12-07**, from its own copy of this script
and wrapper (`copytrade-ig-margins.timer` on mars; first run 2026-12-07
21:04 EST, checked). eodhd2's copy and `eodhd-ig-margins.*` templates are
kept for reference but no longer scheduled. The interface is unchanged
and any change to it is agreed between the two projects: the path
`mars/refdata.db`, `ig_margins`' schema, `ig_margins_resolved`, the
`tiered/` archive and the weekly snapshots. See
`doc/HANDOVER_IG_TO_COPYTRADE.md`. What follows describes the job as
written here.

Downloads IG's tiered-margin spreadsheet and loads a cleaned, AU/US-only
subset into `refdata.db`'s `ig_margins` table (PK `(code, download_date)` --
this table keeps history, unlike most of this project's other tables).
`code` is EODHD-form (`BHP.AU`, `AAPL.US`); `reuters` is kept alongside it
as the original identifier. Two cleaning steps that aren't visible from
the old script this was adapted from:
- **Caret-suffixed Reuters codes** (e.g. `APT.AX^B22`) mark a RIC Reuters
  has retired -- dropped entirely, not just stripped, since a reused
  ticker otherwise collides with the live RIC under the same `code`.
- **A known sentinel `tier1_range` value** (identical across unrelated
  tickers, not a genuine per-security data point) -- `tier1_limit`/
  `tier1_rate` are set `NULL` for these rows rather than "corrected".

`ops/run_ig_margins.sh` (its own daily `eodhd-ig-margins.timer`, 21:00 New York,
pulls/pushes `refdata.db` (`RCLONE_REMOTE` in `ops/daily-update.env`)
through `ops/lib_rclone_sync.sh`; alias research writes the same file
the same way, by hand, outside the 21:00 window. It also archives the raw downloaded
spreadsheet (every country, not just AU/US) to `IG_ARCHIVE_RCLONE_REMOTE`,
for continuity with this script's predecessor's monthly archive on the
old "nebula" machine. See `doc/DESIGN_DECISIONS.md` ("IG tiered margins")
for the full investigation behind both cleaning steps and the rest of the
design.

**`source_modified`** is when IG generated the file (the workbook's own
created time). Snapshots: 2022-01-17 and 2025-10-07 (Wayback captures),
daily 2023-03-06 to 2024-04-10 (Ian's old-mars copies plus nebula's
monthly ones; the old copy then froze at 2024-04-10), and from 2026-10-23
IG's own, current copy (`TIERED_URL`), daily since 2026-10-29. A run that
finds a version already loaded writes nothing, and the wrapper then skips
the push.
`ig_margins_resolved` is the table to join on: per snapshot, a symbol
finds IG's row under that symbol, or via `ticker_aliases` the row under
an older symbol (file predates the rename) or a newer one (file postdates
it; IG's row under the old symbol is then dropped as a reused listing).
`ig_code` = IG's symbol, `renamed_on` = the alias date -- see
`doc/DESIGN_DECISIONS.md`, "IG's old file was frozen at 2024-04-10".

## scripts/get_optionable.py — daily optionable-stock capture (added 2026-11-26)

Weekdays at 18:30 New York (`eodhd-optionable.timer` →
`ops/run_optionable.sh`): downloads OCC's option underlyings, Cboe's
symbol directory, the weekly-options lists of Cboe, OCC and NYSE
Arca/American (US; the last three from 2026-11-30), ASX's derivatives
master list (AU), and EODHD's US/AU symbol lists, into `~/data/optionable.db`
(copied to `onedrive:.../mars/optionable.db` after each run; raw files
to `mars/optionable_raw/<date>/`). Tables: `captures` (one row per
source per day: bytes, sha1, rows, `as_of`, archive path, error),
`us_symbols`, `au_underlyings`, and the view `optionable` (eligible rows
of both markets in Alphanume's shape: `capture_date, market, ticker,
code, has_weeklies, avg_days_between`). The eligibility rules and their
match to Alphanume are in `doc/DESIGN_DECISIONS.md`, "Optionable stocks,
captured daily".

Runs on mars, from mars's eodhd2 checkout (`/home/ian/repos/eodhd2`), not
venus: it's due to move to copytrade like the IG job (`doc/HANDOVER_OPTIONABLE_TO_COPYTRADE.md`,
switch planned by 2026-12-18). Extract builders on venus read its OneDrive
copy, `mars/optionable.db`.

## scripts/build_qgmi_otreplica.py — weeklys replica for qgmi's in-sample months (added 2026-11-29)

Point-in-time weekly-options universe for qgmi's 70 rebalance dates, from
Wayback captures of the weeklys lists of Cboe, OCC and NYSE Arca/American
(lists at most 120 days old, plus OCC effective dates). Steps:
- `lists`: captures (raw bodies in `wb_captures`, parsed rows in
  `wb_rows`) and EODHD's current and delisted US symbol lists
  (`eodhd_lists`), into `~/data/otreplica.db`.
- `bars`: daily bars for member codes missing from qgmi's in-sample
  extract, to 2024-11-04.
- `build`: the extract: `ot_replica`, `replica_lists`, `daily`,
  `fetch_status`, `bar_gaps`, `ig_margins` and `overlap` (the request's
  acceptance check against OT).

Rule and caveats are in `doc/QGMI_OTREPLICA.md` and
`doc/DESIGN_DECISIONS.md`, "Optionable history from archived Cboe lists".

## scripts/build_qgmi_reuse.py — reused-symbol fix for qgmi (added 2026-12-01)

An add-on to qgmi's in-sample and replica extracts. EODHD keeps an
earlier holder's history under `<symbol>_old*`, so `universe.db`'s bars
for a since-reused symbol are another company's, or missing. Steps,
into a local work db (`~/data/qgmi_reuse.db`):
- `fetch`: the raw daily CSV of every `_old` variant of a universe or
  replica symbol (EODHD's symbol lists, from `otreplica.db`), to
  2024-11-04. One call each.
- `build`: `daily` (the replacement bars, under the extract's code),
  `reuse_span`, `reuse_rebalance` (with Alphanume implied-price checks),
  `ambiguous`, `jumps`.

Rule and use are in `doc/QGMI_REUSE.md` and `doc/DESIGN_DECISIONS.md`,
"Reused symbols: EODHD's `_old` series".

## scripts/build_qgmi_holdout.py — qgmi's hold-out extract (added 2026-12-03)

The in-sample contract, the replica and the reused-symbol fix, over the
hold-out: rebalances from 2024-11-01 to the last month in `alphanume.db`,
replica dates to 2026-12-01, bars to 2026-12-02. Steps, into a local work
db (`~/data/qgmi_holdout.db`, hold-out material):
- `lists`: Wayback captures from 2024-05 on, and the daily capture's raw
  lists.
- `names`: the in-sample archive's list names (`otreplica.db`) into
  `prior_names`.
- `bars`: daily bars through `ticker_aliases` (`refdata.db`'s, plus the
  hold-out CSV given by `--holdout-aliases`).
- `old`: `_old` variants' raw CSVs.
- `build`: the extract, with `reuse_fix`/`daily_replaced`, and the
  request's acceptance checks (hard).

See `doc/QGMI_HOLDOUT.md` and `doc/DESIGN_DECISIONS.md`, "qgmi's hold-out
extract".

## scripts/build_orb_extract.py: orb's 5m extract (added 2026-12-09)

5m and daily bars for orb's ticker lists (qgmi's ranks 1-40 and two
matched baskets, 48 rebalances 2020-11..2024-10), following ndm's
extract (`build_ndm_extract.py`, whose EDGAR code it reuses). Steps
`setup`, `bars`, `earnings`, `build`, into a work db (`~/data/orb.db`).
5m requests cover each code's needed sessions in spans under 600 days,
keeping only the needed sessions. `SYMBOL_OVERRIDE` fetches renamed or
reused symbols under the symbol EODHD keeps the period under. The checks
are 5m against daily, daily against the qgmi extract orb selected on, and
coverage. See `doc/ORB_EXTRACT.md`.

## ops/run_ibkr_shortstock.sh: daily IBKR shortstock capture (added 2026-12-28)

Every day at 09:00 New York (`eodhd-ibkr-shortstock.timer`, on mars, from
mars's eodhd2 checkout): downloads every `<country>.txt` from IBKR's public
shortstock FTP (shares available to borrow, borrow fee and rebate rates)
and IBKR Australia's stock margin file, checks each against IBKR's `.md5`
and its own `#EOF` row count, and keeps them gzipped in
`~/data/ibkr_shortstock/<date>/` with a `manifest.tsv`, copied to
`onedrive:.../mars/ibkr_shortstock/`. Weekly (Mondays, or when none was taken
in the last 7 days) it also saves IBKR Australia's full CFD list
(`scripts/get_ibkr_cfd_list.py`, `cfd_list_au.json.gz`). No parsing yet. See
`doc/DESIGN_DECISIONS.md`, "IBKR shortstock files, captured daily".

## scripts/build_index_membership.py: S&P 500 and Nasdaq-100 history (added 2026-12-28)

Point-in-time index membership for sf1, from Wikipedia: today's member lists
replayed backwards through the dated change tables, members matched by
Wikipedia article so renames are followed. Steps `fetch` (pages and their
revision ids, redirects resolved, into `~/data/index_membership.db`) and
`build` (`spans`, `events`, `problems`, `counts`, `snapshot_check`,
`coverage`). S&P 500 reliable from 2011, checked against old revisions of the
list page; Nasdaq-100 from 2007, unchecked. See `doc/INDEX_MEMBERSHIP.md`.

## scripts/build_sf1_extract.py: sf1's in-sample extract (added 2026-12-30)

Daily bars, 2006-01-01 to 2025-06-30 (requested with exactly that range, so no
hold-out bar is downloaded), into a work db (`~/data/sf1.db`). Steps `lists`
(EODHD's US symbol lists), `bars [--universe]` and `splits [--universe]` (one
call per code; `--universe` is every Common Stock, current and delisted, 51,225
codes on 2026-12-30), `build-start` (part 1: Farmer's 20, SPY/QQQ/RSP,
`securities`, with the request's acceptance checks), `rank` (per code and
month end, the 60-session median real dollar volume, `cl` x `vo` / the later
split ratios EODHD's `vo` is adjusted for, judged per split in `split_volume`
(forward splits always; large reverse splits only if the volume steps across
them; none that lifts a non-member above the largest S&P 500 member), into
`dv_month`; then the top 1,000 per month end, with not-a-stock codes, identical
series and code-months above that ceiling (`pool_implausible`) set aside),
`pool` (the top 1,000 again, after a rule change), `map` (each Wikipedia
membership span's sessions to EODHD codes: the span's own tickers first, other
codes only for runs of more than 10 sessions, names checked, `MAP_OVERRIDE` for
35 hand-checked spans) and `build` (part 2: bars for every pool and member code,
`pool`, `membership`, `bar_gaps`, `ig`, `securities`, checks). See
`doc/SF1_EXTRACT.md`.

## scripts/cboe_relay.py: Cboe's files for copytrade, from venus (added 2026-12-31)

Cboe refuses mars (HTTP 403 since 2026-12-29), so venus fetches the two Cboe
files of copytrade's optionable capture (the symbol directory and the weeklys
list) on New York weekdays from 18:15, checks them as copytrade does (header,
row count), and uploads each gzipped unchanged to
`<cboe_relay>/<New York date>/<name>.csv.gz` (`onedrive_paths`:
`mars/cboe_relay`, then `capture/cboe_relay` after the cutover), keeping 14
days. Run by the LaunchAgent `eodhd.cboe-relay` (`ops/eodhd.cboe-relay.plist`,
every 5 minutes; `--scheduled` acts 18:15-18:34 New York only, so daylight
saving needs no handling), log in `~/data/cboe_relay.log`. mars falls back to
these copies if Cboe still refuses it at 18:30. See copytrade's
`proposals/cboe-relay-for-eodhd2.md`.

## src/eodhd_share.py: sharing the EODHD key with copytrade (added 2026-12-09)

`get(url, **kwargs)` is `requests.get()`, but for eodhd.com it first obeys
copytrade's contract (`onedrive:.../mars/copytrade/eodhd_usage.json`):
waits out copytrade's fetch windows (and the 15 minutes before each),
raises `ReserveReached` (a `BaseException`) before the day's calls left
fall below copytrade's reserve (checked through `/api/user` every
`CHECK_EVERY` = 200 calls), and paces itself below 1,200 minus
copytrade's per-minute cap. Defaults apply when the file is missing or
more than 2 days old. `eodhd_io._fetch_with_retry()` and every script's
EODHD fetcher go through it. See `doc/DESIGN_DECISIONS.md`, "Sharing the
EODHD key with copytrade".

## Dependencies

```
pandas
polars
pyarrow          # required for polars<->pandas bridge
openpyxl         # reads the .xlsx IG tiered-margin spreadsheet
exchange_calendars
requests
beautifulsoup4
lxml             # HTML parser for bs4 (or substitute "html.parser")
```

Python 3.9+ required (uses zoneinfo stdlib). Tested on Python 3.14.2.

---

## Test suite (test_eodhd.py)

pytest with custom `--eml` option for email tests.
Markers: `eml` (requires --eml path), `network` (requires EODHD_API_TOKEN).

Run offline tests only:
```
pytest test_eodhd.py -v -m "not network and not eml"
```

Run with April email:
```
pytest test_eodhd.py -v --eml path/to/2026-04-08_Daily_Stock_Pick.eml
```

The June 2026 email tests (TestTipsIoJune) require the June email specifically.
April and June test classes skip themselves if the wrong email is supplied.
To run both, you would need to run pytest twice with different --eml arguments,
or extend the fixture to accept multiple email paths.

### Key test assertions to know
- expected_risk is always <= 0
- STRO (April tip 1): entry_zone_low=25.58, target=27.00, stop=22.62,
  expected_reward=0.78, expected_risk=-0.52
- BNAI (June tip 4, compact): entry_zone_low=21.02, target=22.08, stop=20.19,
  expected_reward=0.51, expected_risk=-0.18
- datetime dtype is datetime64[us] (not ns) throughout
- date/local_date is Python datetime.date (object dtype in pandas)
