# Design Decisions Record

This document records the significant design choices made during development,
the reasoning behind them, and known open questions. It is intended to help
a new LLM instance avoid re-litigating settled decisions and understand
which areas are genuinely open.

---

## Architecture

### Single SQLite file, caller-specified table names
**Decision:** All price data (daily, intraday of any interval, multiple
instruments) goes into one SQLite file. Table names are a business decision
passed by the caller — not encoded in the library.

**Reasoning:** Keeps the library policy-free. The caller decides whether to
segregate by interval, by exchange, or by use case. The library just writes
to whatever table name it receives.

**Example caller convention (not enforced by library):**
`daily`, `intraday_5m`, `intraday_1m`, `tip_test_1d`

### Free functions + thin Database class
**Decision:** Core logic lives in standalone free functions
(csv2pandas_daily, pandas2sqlite, etc.). The Database class is a thin wrapper
that holds a connection and tablename and delegates to the free functions.

**Reasoning:** Free functions are independently testable and composable.
The Database class provides convenience without locking logic inside it.
The free functions accept either an open sqlite3.Connection or a file path —
this gives maximum flexibility while the Database class handles the common case.

### tips_io.py is a separate file
**Decision:** Email parsing code lives in tips_io.py, not eodhd_io.py.

**Reasoning:** Different concern (HTML parsing vs data I/O), different
dependencies (beautifulsoup4, email), different data model. The only coupling
is that the tips() function in eodhd_io.py takes a Database instance.
tips_io.py has zero imports from eodhd_io.py.

---

## Data model

### datetime is always UTC tz-naive
**Decision:** The `datetime` column stores UTC time as a tz-naive
datetime64[us]. `date` (daily) and `local_date` + `local_time` (intraday)
carry the local exchange representation separately.

**Reasoning:** Mixing tz-aware and tz-naive datetimes in pandas/polars/SQLite
causes constant friction. UTC tz-naive is unambiguous if documented. The
local columns give the human-readable view without muddying the authoritative
timestamp.

**Consequence:** You cannot use `datetime` directly for display — always use
`local_date`/`local_time` for intraday and `date` for daily.

### datetime64[us] not [ns]
**Decision:** All datetime columns use microsecond precision (us), not the
pandas default nanoseconds (ns).

**Reasoning:** Polars uses us internally. The round-trip pandas→polars→pandas
previously broke because pandas used ns and polars used us, producing unequal
DataFrames. Standardising on us makes round-trips lossless.

### Primary key is (code, timestamp)
**Decision:** Both daily and intraday tables use (code, timestamp) as primary
key, not (code, date) or (code, local_date).

**Reasoning:** timestamp is an integer epoch and is unambiguous for any
timezone. date/local_date are derived. For intraday data there is no date-only
primary key that works across timezones. For daily data, timestamp is derived
from the market open, which is also unique per (code, session).

### Padded rows use zero volume
**Decision:** Missing trading sessions (daily) and missing bars (intraday)
are padded with vo=0 and prices carried forward from the most recent real bar.

**Reasoning:** Zero volume is an unambiguous marker for synthetic rows.
Forward-fill of prices is the standard convention for gap-filling in
backtesting — the last traded price is the best estimate of "fair value"
during a no-trade period.

**Gap for consideration:** There is no flag column marking padded vs real rows.
If the calling code needs to distinguish them, it must check vo == 0 and
reason about whether that's a genuine zero-volume session or a padded one.
A boolean `is_padded` column was considered and not implemented.

### No adjusted close for intraday
**Decision:** The `ac` (adjusted close) column only appears in daily DataFrames.

**Reasoning:** EODHD does not provide adjusted prices at intraday frequency.
The adjustment factors are only meaningful at the daily level.

### local_time is optional
**Decision:** `local_time` is not added by csv2pandas_intraday. It requires
an explicit call to add_local_time().

**Reasoning:** local_time is a display convenience (for DBBrowser). It is
redundant — derivable from timestamp + exchange timezone. Not everyone wants
the extra column. The function is separate so it can be applied selectively.

**Constraint:** add_local_time() requires all rows to share the same exchange
suffix. Mixed-exchange DataFrames must be split, processed, and recombined.
This is documented as the intended workflow, not a bug.

### local_time only ever added deliberately (2026-10-06)
**Problem:** despite the decision above, `csv2pandas_intraday()` had
accidentally grown its own `local_time` computation (in both the raw-data
step and the per-day padding grid) -- one of the two was entirely dead code
(computed, never read), but the other *was* selected into the function's
returned columns, contradicting its own docstring and
`doc/TECHNICAL_SPEC.md`. In practice every real intraday write went through
`tips()` -> `fetch_intraday()` -> this function, so the production
`intraday_5m` table (populated starting 2026-10-04, the first Sunday
`intraday-price` run) ended up with `local_time` anyway -- as an accidental
side effect, not the deliberate `add_local_time()` call the design above
describes.

Found via a dtype/schema discussion with Ian about how `tip_details`,
`daily`, and `intraday_5m`'s date/time columns map into polars.

**Decision:** removed both computations from `csv2pandas_intraday()` --
it now matches its own docstring exactly (no `local_time`). Added an
explicit `add_local_time()` call inside `tips()`'s intraday branch, right
after `fetch_intraday()`, so `intraday_5m` keeps getting `local_time`
going forward, deliberately rather than accidentally.

**Why this matters more than it looks:** simply deleting the accidental
computation without re-adding it elsewhere would NOT just stop future rows
from getting `local_time` -- `pandas2sqlite()`'s `INSERT OR REPLACE`
replaces the *entire* row, built from whatever columns the incoming
DataFrame currently has. Any later idempotent re-fetch of an
already-stored row (routine in this backfill-heavy pipeline) would have
silently nulled out that row's existing `local_time`, not merely left new
rows without it. Re-adding it explicitly in `tips()` avoids this.

**Why in `tips()`, not in `fetch_intraday()`:** keeps `fetch_intraday()`'s
documented contract ("same schema as csv2pandas_intraday()") exactly true,
and keeps the "local_time is optional, added deliberately" design intact
for any other/future caller of `fetch_intraday()` that might not want it.
`tips()` is the one place intraday data is actually written to the db, so
it's the right place to opt in.

### local_time gets a real Time type (2026-10-06)
**Problem:** `local_time` was `pl.Utf8` (plain text) in Polars, despite
representing a time value -- `pandas2polars()` never converted it, just
passed the "HH:MM:SS" string through unchanged. Found during the same
dtype/schema discussion that surfaced the previous decision above. Anyone
doing real time comparisons/arithmetic against it (not just display) would
need to parse it themselves every time, with no guarantee of doing so
consistently.

**Decision:** `pandas2polars()` now parses `local_time` into `pl.Time` via
`.str.to_time("%H:%M:%S")`. `polars2pandas()` needed no corresponding
change -- Polars' own `to_pandas()` already converts a `pl.Time` column to
plain Python `datetime.time` objects automatically, which
`pandas2sqlite()` already knew how to write (its `isinstance(lt, time)`
check predates this fix).

**A related bug surfaced while verifying the round-trip:** `pandas2sqlite()`
converted anything that wasn't a `datetime.time` via `str(lt)` -- which
turned a `None` value into the literal string `"None"` rather than SQL
`NULL`. Fixed to map `None` to `None` explicitly. In practice this is now a
loud `sqlite3.IntegrityError` (`local_time` is `TEXT NOT NULL` in the
intraday DDL) instead of silent data corruption -- a real improvement,
even though it means a genuinely-null `local_time` can no longer be
written at all. `add_local_time()` (the only thing that populates it in
the real pipeline) always produces a value for every row, so this isn't
expected to come up in practice; it's defense against a value constructed
some other way.

**Reasoning:** `local_time` is documented as "a display convenience" (see
"local_time is optional" above), but a convenience column with the wrong
Polars type is still a footgun for any caller who assumes it behaves like
the time value it represents. Fixing the type costs nothing downstream --
`add_local_time()`, `pandas2sqlite()`, and SQLite's own TEXT storage are
all unaffected -- so there was no reason to leave it as text once noticed.

---

## Exchange and timezone handling

### Timezone implicit in exchange suffix
**Decision:** The exchange suffix (e.g. ".LSE", ".US") carries the timezone
implicitly. There is no separate timezone column.

**Reasoning:** The suffix is already stored in the `code` column. Adding a
`timezone` column would be redundant. The EXCHANGE_INFO dict maps suffix to
IANA timezone. The caller is expected to have homogeneous tables (one exchange
per table) or to handle the split-recombine pattern explicitly.

### exchange_calendars for timestamps, not for raw market hours
**Decision:** Market open timestamps come from exchange_calendars schedule
(which gives actual UTC open per session), not from manually configured
open/close times.

**Reasoning:** exchange_calendars correctly handles DST transitions and
variations. Manual open times are stored in EXCHANGE_INFO for documentation
only — they are not used in any calculation.

**Exception:** exchange_calendars does not model half-day sessions (e.g.
July 3rd before Independence Day). These are treated as non-sessions by the
library even though NYSE trades on them. The workaround is to use
calendar-day windows for EODHD fetches and trim using actual returned dates.

### Pre-2006 data is clipped
**Decision:** Daily rows before the calendar's first_session are clipped with
a warning, not errored or silently dropped.

**Reasoning:** exchange_calendars XNYS only goes back to 2006-06-30. Without
a session schedule, we cannot derive a reliable UTC market open timestamp for
earlier dates, and the timestamp column is important for future v2.0 URL
construction. Silently storing pre-2006 rows with midnight UTC timestamps
would be misleading. The warning informs the user that data was dropped.

**Practical mitigation:** EODHD's from_date parameter can limit downloads to
post-2006 data, making the clip rarely necessary once v2.0 lazy fetch is built.

---

## Caching / fetch strategy

### Wide fetch, trim after
**Decision:** When fetching from EODHD to populate the cache, use a generous
calendar-day window and let INSERT OR REPLACE handle any overlap.

**Reasoning:** Calculating the exact EODHD from/to parameters to fetch
precisely the missing rows is complex (requires knowing which days the
exchange was open, accounting for half-days, etc.). Over-fetching is cheap;
duplicates are handled by the database. This approach is robust and simple.

### end defaults to cached_max, not today
**Decision:** When n_days is specified in to_pandas() without an explicit end
date, end resolves to the latest date already in the table (cached_max), not
date.today().

**Reasoning:** Today's data may not have been published yet (market not open,
holiday, EODHD processing lag). Defaulting to today causes n_days=1 to return
zero rows when today's data is absent. Defaulting to cached_max means n_days
always returns the last n days of data that actually exists.

### _start_from_actual_dates for n_days computation
**Decision:** After fetching, the start date for the n_days window is computed
by counting back through dates actually present in the table, not through
exchange_calendars sessions.

**Reasoning:** exchange_calendars skips half-days. If we use session counts to
compute start, half-days are not counted and the user gets fewer rows than
requested. Counting actual table dates means half-days count naturally.

### to_pandas() without code silently returned zero rows (2026-10-05)
**Problem:** `to_pandas()`/`to_polars()` always built `WHERE code = ?` with
`params=[code]`, even when `code` wasn't passed (it's documented as only
required for the auto-fetch branch, not for a plain read). SQL's `x = NULL`
never matches, so any code-less call -- e.g. `to_polars(tablename)` to read
or diff a whole table, exactly what `scripts/compare_db.py` needed to do --
silently returned an empty DataFrame. No error, just nothing, which is a
much worse failure mode than a loud one: it looks like "no data" rather
than "wrong query." Found via Ian's own db-comparison script reporting zero
rows against tables that genuinely had 30k+ rows each.

A second, dormant bug lived in the same block: `date_col` defaulted to
`"local_date"` (the intraday column) whenever `interval` wasn't passed --
untriggered only because the code-less calls that hit this also happened
to omit `start`/`end`. `doc/TECHNICAL_SPEC.md`'s "Known limitations" used
to claim this was already handled via `PRAGMA table_info` -- it wasn't;
that described `sqlite2pandas()`'s behavior, a different function, not
`to_pandas()`'s.

**Decision:** the `code` filter is now applied only when `code` is given,
and `date_col` is derived from the table's actual schema (`PRAGMA
table_info`) instead of trusted from `interval` -- matching the detection
`sqlite2pandas()` already did correctly. Both now behave correctly
independent of which of `code`/`interval`/`start`/`end` are supplied.

**Reasoning:** `to_pandas(tablename)` with no other args is a reasonable,
already-documented call shape (reading/diffing a whole table), and should
not require a dummy `code` just to avoid a silent empty result.

---

## tips() design

### tips() is a free function, not a Database method
**Decision:** tips() takes a Database instance as a parameter rather than
being a method on Database.

**Reasoning:** tips() has a distinct purpose (populating event-anchored data)
versus the general caching purpose of Database. Making it a free function
keeps Database simpler and makes tips() independently importable.

### tip_date is the entry date
**Decision:** tip_date is the date the newsletter email arrives, which is also
the recommended entry date (Ian receives the email a few hours before US
markets open).

**Reasoning:** The newsletter delivers tips pre-market on the entry day.
n1 days before = context leading up to the tip. n2 days after = measuring
outcomes. Day 0 is tip_date itself.

**Implication:** n1=20, n2=20 gives 41 trading days of data total (20 before,
tip day, 20 after). This is the intended use for backtesting.

### daily_update.py re-requests still-open tips (2026-09-26)
**Problem:** `tips()` is idempotent and safe to call repeatedly, but
`scripts/daily_update.py` only ever called it with tips parsed from *that
run's newly-downloaded* emails (`unseen_only=True` means each email is "new"
exactly once). Combined with the fact that the newsletter arrives before
market open, the very first (and, under the old code, only) call for a given
tip happens before that tip's own trading day exists in EODHD -- so
`actual_after` inside `tips()` is empty and zero post-tip-date rows are ever
fetched, for every tip, indefinitely. The n1-before context was fine; the
n2-after data -- the part actually needed to score a tip's outcome -- was
never backfilled by any later run.

**Decision:** every run of `daily_update.py` now builds its `tip_list` from
two sources: tips parsed from today's new emails, plus any tip already in
`tip_details` whose `tip_date` is within the last `n2 * 2 + 5` calendar days
(the same buffer `tips()` itself uses internally for its fetch window --
see `_still_open_tips()` in `scripts/daily_update.py`). `tips()`'s existing
idempotent re-fetch + `INSERT OR REPLACE` then naturally fills in one more
real trading day per run until the window is complete.

**Alternative considered:** instead of a calendar-day cutoff on `tip_date`,
check actual row coverage in the price table (`COUNT(*) WHERE date >
tip_date`) and only re-include a tip while that count is `< n2`. This is more
precise (stops re-fetching the instant a tip's window is genuinely resolved)
but was rejected for now: the price table can contain padded rows (vo=0,
forward-filled -- see "Padded rows use zero volume" above), so a naive row
count doesn't necessarily match what `tips()` itself considers "done" (which
counts dates actually returned by EODHD, pre-padding). Correctly reproducing
that logic outside `tips()` is nontrivial, whereas the calendar-day cutoff
matches the "wide fetch, trim after" philosophy already used everywhere else
in this codebase (see below) and only costs a handful of harmless, idempotent
re-fetches for tips whose window finished early within the buffer period. If
EODHD call volume ever becomes a real constraint, the row-coverage check
could be layered on top as an optimization rather than replacing this.

### tips() per-tip failure handling (2026-09-29)
**Problem:** The first real production run of `daily_update.py` (a ~1550-tip
backlog) crashed partway through: one `fetch_daily` call got back a `200 OK`
whose body wasn't the expected CSV, which surfaced several function calls
and a re-serialization later as a confusing "missing columns" `ValueError`
with no context left about the actual HTTP response -- and, because
`tips()`'s loop had no error handling, that one bad response aborted the
entire run, losing progress on every other tip still queued.

**Decision:** three changes to `tips()`/`_eodhd_fetch_csv()` in
`src/eodhd_io.py`:
1. `tips()`'s per-tip loop wraps the fetch/trim/write in `try/except
   Exception`: a failure is logged (code, tip_date, exception, and a
   memory/disk snapshot from `_resource_snapshot()`) and skipped, not
   raised. The design already tolerates partial progress (idempotent,
   re-requested via `_still_open_tips()`), so this just extends that
   tolerance to unexpected failures, not only "not enough days yet."
2. `_eodhd_fetch_csv()` validates the response has the expected columns
   right where the HTTP status/body are still available, raising a new
   `_TransientEodhdResponse` (a `ValueError` subclass) with the redacted
   URL, status, and a body snippet -- instead of the generic check deep
   inside `csv2pandas_daily`, several calls removed from the response.
3. `_eodhd_fetch_csv()` retries once (short fixed backoff) specifically on
   `_TransientEodhdResponse`, in case the bad response was transient. A
   permanently bad request (bad ticker, bad token) still fails within two
   attempts rather than looping.

**Reasoning:** An unattended nightly job over hundreds of tips should never
let one bad response abort everything else -- the cost of over-tolerance
(a skipped tip, retried next run) is far lower than the cost of
under-tolerance (the whole night's progress lost). Root-causing the actual
crash afterwards (see "unresolved_tips() surfaces permanently-short tips
instead of dropping them" below) showed the bad responses were delisted
tickers, not a rate limit as originally suspected -- exactly the kind of
thing `_resource_snapshot()` and the redacted-URL/status/body diagnostics
were meant to make traceable rather than requiring after-the-fact log
archaeology.

### Calendar-day buffer for end_date in tips()
**Decision:** The fetch window end is tip_date + n2*2 + 5 calendar days, not
the nth session after tip_date.

**Reasoning:** Same half-day issue as above. The buffer is always larger than
needed; the actual n2 days are determined by counting real dates returned.

### unresolved_tips() surfaces permanently-short tips instead of dropping them (2026-09-30)
**Problem:** Once tips() and daily_update.py's per-tip resilience (see
"tips() per-tip failure handling" above) were in place, a real production
run surfaced several tips (GMGI.US, FDP.US, VSCO.US, FLGC.US, LBRDA.US)
whose post-tip-date price window wasn't filling in -- EODHD had stopped
returning data for these tickers shortly after their tip date. Any future
analysis/backtesting code written against `n1=n2=20` assuming every tip has
a full window would break on these, or silently need to filter them out
somehow. (Researching these afterwards showed the data stopping is usually
*not* a delisting/loss -- see "ticker_aliases" below, added the same day --
but `unresolved_tips()` itself doesn't assume either way; it just measures
coverage.)

**Decision:** `unresolved_tips(db, tip_list, tablename, interval, n1, n2)`
identifies tips whose backfill window has fully closed (same
`tip_date + n2*2+5` calendar-day buffer as `_still_open_tips()`/`tips()`
use) but still have fewer than `n2` days of price coverage, and returns
them (code, tip_date, actual_days, last_available_date) rather than
dropping them from any table.

**Reasoning:** Silently dropping or moving these tips to a separate,
rarely-consulted table would be survivorship bias -- the industry-standard
pitfall in backtesting, where systematically excluding delisted/failed
securities makes results look better than reality, precisely because the
excluded securities are disproportionately the failures. Professional
databases (e.g. CRSP) handle this by keeping delisted securities with a
delisting code/return rather than removing them. Given this project doesn't
have delisting-reason data from EODHD, `unresolved_tips()` takes the
lighter-weight equivalent: keep everything in one table, and give analysis
code a function it must explicitly call to find (and consciously decide how
to handle) the unresolved set, rather than a default that silently filters
them out.

**Why not a persisted status column:** Considered (Ian's original proposal:
an integer error column, 0=good/1=delisted-empty/2=delisted-short) but
rejected in favour of computing this on demand, consistent with this
codebase's existing free-functions-over-stored-state philosophy
(`_still_open_tips()` also computes on demand rather than caching). A
persisted column needs a write path to stay correct and would need to
classify *which* EODHD failure shape occurred (empty `Value` response vs.
a short-but-valid CSV, as GMGI/FDP/VSCO/FLGC vs. LBRDA respectively) --
`unresolved_tips()` avoids that classification entirely by checking the
same underlying fact (is there still less than n2 days of coverage once
the window has closed) that both failure shapes have in common, and will
handle any other future failure shape the same way without changes.

### ticker_aliases: smoothing renamed / split / merged / cashed-out tickers (2026-09-30)
**Problem:** Researching the five tips `unresolved_tips()` surfaced (see
`doc/DELISTING_RESEARCH_2026-09-30.md`) found that EODHD doesn't follow a
ticker through a rename, reverse split, or merger -- its price series for
the old symbol just stops, with no pointer to the successor symbol. None of
the five was actually a loss: four were pure renames/splits with full value
continuity (GMGI/FDP/VSCO/FLGC), one was a completed stock-for-stock merger
paid at fair value (LBRDA -> 0.236 CHTR shares/share). Ian also raised a
third case worth planning for even though none of the five needed it: a
pure cash-for-scrip takeover, where the position is closed for a fixed cash
amount with no successor security at all.

**Decision:** a `ticker_aliases` table (`old_code, new_code, effective_date,
ratio, cash_price, reason`, added/edited via `add_ticker_alias()`) plus
`_fetch_daily_resolved()`, which `tips()`, `Database.fetch()`, and
`Database.to_pandas()` now call instead of `fetch_daily()` directly for
daily data (`_fetch_intraday_resolved()` is the intraday equivalent, added
2026-10-08 -- see below). It resolves in one of two ways from
`effective_date` onward:
- **`new_code` set** (rename/split/merger): fetch `new_code`'s price
  series, multiply price columns (op/hi/lo/cl/ac -- not volume, see below)
  by `ratio`, and label the result `old_code`. Chains automatically (a
  ticker renamed twice resolves through `new_code`'s own alias).
- **`new_code` NULL, `cash_price` set** (cash-for-scrip): no successor
  security to splice against, so generate flat rows at `cash_price` with
  `vo=0` for every real trading session from `effective_date` onward --
  reusing the existing "padded rows use zero volume" convention (see
  above) for a closed-out position instead of a missing trading session.

Either way the result is schema-identical to `fetch_daily()`'s own output
and materialized into the *original* ticker's rows via the normal
`pandas2sqlite()` write path -- no downstream code (`to_pandas`,
`sqlite2pandas`, raw SQL, DB Browser) needs to know an alias was involved,
which was the explicit goal ("calling code doesn't need to know all the
hairy detail, it just needs to see appropriate prices").

**Reasoning for resolving at fetch time, not query time:** the alternative
(a SQL view or read-time union) would need every existing read path taught
about aliasing. Resolving once, at the point new data enters the system,
and writing it under the original ticker keeps every other function
(most of them written before aliasing existed) completely unchanged.

**Reasoning for `effective_date` being a practical cutover, not necessarily
the real corporate-action date:** GMGI.US is the case that needed this --
the real rename was 2026-03-03, but EODHD kept serving (already
split-adjusted) GMGI.US data through 2026-05-04, so `effective_date` is set
to 2026-05-05 to use the real data as long as it's actually being served.
The true event date/details belong in `reason` for human reference; only
`effective_date` drives resolution.

**Why volume isn't rescaled:** a split/merger's share-count change doesn't
translate meaningfully into "old ticker's volume" (concretely: LBRDA's
"volume" after the merger would require rescaling CHTR's real trading
volume by `1/ratio`, which is meaningless -- CHTR's volume reflects CHTR's
own much larger float, not a hypothetical LBRDA-equivalent one). Only price
continuity was the stated goal, so only price columns are scaled.

**How aliases get added:** manually, via `add_ticker_alias()`, the same way
the five above were researched and added -- this isn't the kind of thing to
auto-detect (no delisting-reason data from EODHD). Once added, resolution
is automatic and retroactive-feeling without any backfill script: the next
normal fetch through `tips()`/`to_pandas()` for that ticker just picks up
the gap, since the fetch boundary itself is now alias-aware.

**Discovery is automatic even though fixing isn't (2026-09-30):**
`daily_update.py` calls `_log_unresolved_tips()` at the end of every run
(against the *full* tip history via `_all_tips()`, not just recent tips --
`unresolved_tips()` needs tips whose window has already closed, which
`_still_open_tips()` deliberately excludes), logging a `WARNING` listing
anything still flagged. Before this, the five tickers above were only
found because Ian happened to notice something odd in the log and asked
about it -- there was no mechanism that would have surfaced them on its
own. A genuine, confirmed total loss (real bankruptcy, no successor, no
payout) can also be recorded via `add_ticker_alias(..., cash_price=0.0,
reason="confirmed bankruptcy")` so it stops being re-flagged every run
once it's been researched and decided, the same as any other alias.

**Effect on `unresolved_tips()`:** not superseded -- its role narrows. A
tip it flags is now either a candidate needing alias research, or (once
researched and no alias applies) a genuine unrecoverable loss. Once an
alias is added and the next fetch runs, a previously-flagged tip's coverage
completes and it stops appearing on its own -- no code change needed in
`unresolved_tips()` itself, since it only ever measured coverage.

Seeded 2026-09-30 with the five researched cases: GMGI.US->MRDN.US (1.0),
FDP.US->DMC.US (1.0), VSCO.US->VSXY.US (1.0), FLGC.US->ZSTK.US (1.0),
LBRDA.US->CHTR.US (0.236) -- see doc/DELISTING_RESEARCH_2026-09-30.md for
the full research and the price-continuity verification for each.

### Extending ticker_aliases resolution to intraday (2026-10-08)
**Problem:** alias resolution was daily-only by original design ("not
needed by any current caller" -- true until `update_outcomes()` existed).
The first real `intraday-price` run after `update_outcomes()` was wired in
showed exactly why that stopped being true: the four aliased, delisted
tickers (GMGI/FDP/VSCO/FLGC) still hit EODHD's "no data after delisting"
response directly for *intraday* fetches, logged and skipped correctly by
`tips()`'s per-tip resilience -- but with no alias resolution on this
path, these tickers' `intraday_5m` coverage can never be filled in by any
future run either. Since `outcomes`'s entry/exit trigger logic is entirely
`intraday_5m`-based, that means their `outcomes` rows would stay `pending`
*forever* -- not a cosmetic gap, a permanent dead end for those four tips
specifically.

**Decision:** `_fetch_intraday_resolved()`, the direct intraday mirror of
`_fetch_daily_resolved()` -- same alias-chasing/splicing logic, Unix
timestamps instead of dates for the boundary split. Wired into the same
three places the daily version is: `tips()`'s intraday branch,
`Database.fetch()` (only when both `from_ts`/`to_ts` are concrete, same
reasoning as the daily `elif from_date and to_date` branch), and
`Database.to_pandas()`'s intraday auto-fetch (always concrete there, no
conditional needed).

**Cash-for-scrip has no intraday equivalent, deliberately:**
`_generate_cashout_rows()` produces one flat row per trading *session* --
meaningless at 5-minute granularity, since a cashed-out position has no
further price path to simulate at all, and `outcomes` has nothing left to
detect for it once it's closed out. `_fetch_intraday_resolved()` raises
`NotImplementedError` if this combination is ever actually hit, rather
than silently returning wrong or no data. None of the five currently
seeded aliases are cash-for-scrip, so this is unexercised in practice
today, but kept as a loud guard rather than an assumption. (Superseded
2026-10-21: see "Intraday cash-out bars".)

**Also fixed in the same pass:** `csv2pandas_intraday()` now raises a
clear `ValueError` naming the ticker when EODHD returns the right columns
but zero data rows, instead of reaching `pd.concat([])` in the padding
loop and failing with an opaque "No objects to concatenate". Kept as
defense-in-depth alongside the alias fix -- a genuinely empty intraday
response can still happen for reasons other than delisting (e.g. a too-new
IPO with no intraday history yet), and this makes any future occurrence
immediately diagnosable rather than another round of log archaeology.

### weekday/Saturday/Sunday split (2026-09-30)
(Superseded 2026-10-29 by "Price fetch every day: --mode all-price".)
**Decision:** `daily_update.py` takes a required `--mode
{tips-only,daily-price,intraday-price}` flag instead of always fetching
daily price data. Three separate systemd timer/service pairs in `ops/`
(`eodhd-daily-update.timer`, `-1d.timer`, `-5m.timer`) each fire with a
native systemd day-of-week filter (`OnCalendar=Mon,Tue,Wed,Thu,Fri ...`,
`OnCalendar=Sat ...`, `OnCalendar=Sun ...`) and pass a fixed `--mode`
through `ops/run_daily_update.sh`:
- Weekdays: `tips-only` -- parse new tip emails, no price fetch at all.
- Saturday: `daily-price` -- also fetch daily OHLCV into `PRICE_TABLENAME`.
- Sunday: `intraday-price` -- also fetch 5-minute OHLCV into
  `INTRADAY_TABLENAME` ("intraday_5m").

**Reasoning:** price fetching is the EODHD-call-expensive, error-prone part
of the pipeline (see "tips() per-tip failure handling" above); tip-email
capture is cheap and needs to happen daily regardless, since a missed day's
email is gone. Splitting them means weekdays stay fast and low-risk, and the
two price-fetch modes -- which are the more expensive and more failure-prone
operations -- each get a dedicated day rather than competing for the same
run's EODHD quota. Saturday for daily bars (markets closed, the whole
week's bars are published and settled) and Sunday for 5-minute intraday
(kept on a separate day from Saturday's fetch, and 5-minute bars generate
far more rows per ticker than daily bars, so it's also the more disk-hungry
of the two) were chosen over, e.g., both running the same day, purely to
spread load.

**Why systemd day-of-week filtering instead of in-script branching:** the
alternative (one timer firing daily, `daily_update.py` itself checking
`date.today().weekday()`) would push scheduling policy into application
code -- inconsistent with this project's existing separation of policy
(caller/ops decides *when* and *what*) from mechanism (the script/library
just does what it's told). It would also make manual testing harder: with
separate units, any mode can be run on demand (`sudo systemctl start
eodhd-daily-update-5m.service`) regardless of what day it actually is,
which mattered a lot during the debugging in "tips() per-tip failure
handling" above.

**Deferred:** a weekday fetch for a "priority" subset of tickers/tips (Ian
wants this eventually, not yet). `_log_unresolved_tips()` stayed
daily-price-only at first (not extended to check `intraday_5m` coverage) --
the plan was to audit 5-minute data for consistency against the daily
table directly instead. Superseded 2026-10-14: it now runs
`unresolved_tips()` against `intraday_5m` too, after that gap let the
2026-08-05..19 5m windows go unfetched for weeks (see "Daily fallback
needs EODHD's confirmation, not an empty table").

### Price fetch every day: --mode all-price (2026-10-29)
**Supersedes the weekday/Saturday/Sunday split above.** Its main reason
was the quota, and the real limit is 100,000 calls a day, not 1,200 (see
"EODHD budget for the alphanume datasets"). A run re-fetches every
still-open tip (about 45 calendar days, ~1,200 tips): about 1,200 daily
calls plus 6,000 for 5m, 7% of the quota.

**Decision (Ian):** `--mode all-price` fetches daily, then 5m, for new and
still-open tips, then runs `update_outcomes()`. The weekday 04:00 run and
the Saturday 04:00 run (Friday's session) both use it; Saturday's also
takes the weekly db snapshot (`snapshot_and_prune()`, moved from Sunday).
The Sunday `intraday-price` timer is redundant and is disabled; the
single-table modes stay for manual runs.

**Gains:** outcomes are current each morning rather than a week late; the
nightly checks see a gap within a day; and no tip can age out of the
still-open window unfetched (the 2026-08-05..19 gap).

**Costs:** a weekday run goes from a few minutes to about an hour (the
1.9 GB pull/push plus the fetch); fine at 04:00, well clear of the 21:00
IG run. Memory is as for the old Sunday run.

**Guard:** a terminal outcomes row is never revisited, so a trigger
decided on a partly published or still-trading day would stay wrong.
`update_outcomes()` now drops bars dated on/after today in the exchange's
timezone (`_completed_sessions_only()`). The scheduled 04:00 run only has
completed sessions anyway; this protects a manual run during the day.

### Weekly runs again (2026-11-20)
**Decision (Ian):** after the 2026-11-20 run, `eodhd-daily-update.timer`
(weekdays) is disabled; the Saturday 04:00 New York `all-price` run
(`eodhd-daily-update-1d.timer`, Friday's session plus the weekly
snapshot) is the only tips/price run. It gives Ian one "how did the run
go" review a week (Saturday evening Melbourne). Saturday rather than
Friday night because Friday's EODHD bars may not be published by Friday
evening.
- `eodhd-ig-margins.timer` stays daily: IG keeps no past versions, so a
  missed day is lost for good.
- Tip emails are unaffected: unseen mail waits on the IMAP server and the
  Saturday run parses the week's emails together.
- `tip_details`/`outcomes` are now up to a week behind. That's expected,
  not a fault. The still-open window (about 45 calendar days) is far
  longer than a week, so no tip ages out between runs.
- Re-enabling the weekday timer brings back the daily runs unchanged; no
  code depends on the schedule.

### --all-emails for a second independent consumer of the same mailbox (2026-09-30)
**Problem:** Ian plans to run `daily_update.py` manually on his Mac, against
the same IMAP mailbox as `mars`'s scheduled runs, to build an independent
comparison database. `download_emails(..., unseen_only=True)` marks each
email `\Seen` on the mail server itself -- shared state, not per-machine.
Whichever of `mars`/the Mac happens to run first on a given day claims that
day's tip email; the other sees nothing new that day. Pointing the Mac's
`ops/daily-update.env` at a different `RCLONE_REMOTE` (separate OneDrive
path, already planned) solves "don't clobber mars's db" but not this --
the contention is upstream, at the mailbox, before either machine's
database is even involved.

**Decision:** a `--all-emails` flag on `daily_update.py`, forwarded through
`run_daily_update.sh`'s new passthrough (`run_daily_update.sh <mode>
[extra args]`, everything after `<mode>` passed straight to
`daily_update.py`). When set, it sets **both** `unseen_only=False` (search
everything, not just mail unseen by this machine) **and** the new
`mark_seen=False` (never flip `\Seen` on anything it downloads).

**Correction during implementation:** the first cut of this only set
`unseen_only=False` and missed that `download_emails()` marks `\Seen`
*unconditionally* on every downloaded email, regardless of `unseen_only` --
that flag only controls what gets searched for, not what gets marked
afterward. A Mac running only `unseen_only=False` would still steal
genuinely-new mail out from under `mars`: if the Mac happened to run first
on a given day, it would download and mark Seen a tip email `mars` hadn't
processed yet, and `mars`'s own `unseen_only=True` search would then find
nothing -- permanently, since (unlike the price-data backfill) there's no
mechanism to recover a tip that was never parsed into `tip_details` in the
first place. `mark_seen` (new, independent parameter on
`download_emails()`, default `True`) closes this: a secondary consumer
needs to never touch the shared Seen state at all, not just search past it.

**Reasoning:** re-parsing the full matching history every run is slower
(re-downloads emails already seen) but `tips_exchange2sqlite`'s `INSERT OR
REPLACE` makes it harmless/idempotent, and it was the simplest fix that
didn't require a second mailbox/forwarding setup. `mars`'s own scheduled
runs are unaffected -- the flag defaults off, so `unseen_only=True` and
`mark_seen=True` there, unchanged.

### What's reconstructable from git vs. host-specific (2026-10-11)
**Context:** after `mars` was resized (more disk/RAM, same disk contents),
Ian asked whether `rclone.conf` should be copied into `ops/` as an
`.example`/`.copy` file, the same way the six systemd unit files got
`.example` templates (see "weekday/Saturday/Sunday split" above) once it
was noticed they weren't tracked.

**Decision:** no -- `.venv`'s requirements.txt-driven dependencies and the
systemd units' absolute-paths-and-username are both safe to template or
regenerate, but `~/.config/rclone/rclone.conf` (outside the repo entirely)
holds a live OneDrive OAuth `token` (access/refresh token, not a
placeholder-safe value) -- copying it anywhere, even redacted-and-renamed,
multiplies where a real credential can leak from. A redacted copy would
just be documentation of the file's shape, which a sentence here already
covers without ever duplicating the token.

**What to do instead on a genuinely fresh machine** (not just a resize,
which keeps the existing disk/home intact and needs none of this):
- `.venv`: `python -m venv .venv && .venv/bin/pip install -r
  requirements.txt` -- fully reconstructable from tracked files.
- `ops/*.service`/`*.timer`/`daily-update.env`: copy from the matching
  `.example` file and edit the host-specific values (username, absolute
  path, `WORK_DIR`/`RCLONE_REMOTE`).
- `rclone.conf`: not reconstructable from this repo at all -- run `rclone
  config` and go through OneDrive's interactive OAuth flow again. This is
  the one piece of this pipeline's setup that's genuinely manual every
  time.

### Weekly db snapshots + retention (2026-10-11)
**Problem:** Ian had been manually making a dated copy of the remote db
(`sda.db` -> `sda.2026-10-05.db`, etc., directly on OneDrive, next to the
canonical file) from time to time, for later comparison via
`scripts/compare_db.py`-style work, and manually deleting old ones. Doing
this by hand against the live production file is exactly the kind of
"fat finger" risk `safe_push()` was built to guard the *normal* push
path against -- a manual `rclone` command against the wrong path, run
half-asleep, has no equivalent safety net.

**Decision:** `run_daily_update.sh` now does this itself,
automatically, in a new `snapshot_and_prune()` function called once at
the end of a successful `intraday-price` run (i.e. "after each Sunday
run" -- `intraday-price` is this codebase's existing operational
definition of Sunday, see "weekday/Saturday/Sunday split" above):
- **Snapshot:** derives the dated filename from `RCLONE_REMOTE` itself
  (split into `<base>`/`<ext>`, insert today's date --
  `sda.db` -> `sda.2026-10-11.db`) and `rclone copyto`s between two paths
  on the *same* remote. Both source and destination being on one OneDrive
  remote means rclone performs this server-side -- no multi-hundred-MB
  round trip through the VM, unlike a naive download-then-reupload.
- **Prune:** lists the same remote folder and deletes any file matching
  exactly `<base>.<yyyy-mm-dd>.<ext>` (using the *same* `<base>`/`<ext>`
  just derived, not a hardcoded `sda`/`db`) whose date is more than
  `SNAPSHOT_RETENTION_DAYS` (default 28, overridable via the environment
  the same way `RCLONE_REMOTE`/`WORK_DIR` already are) days old. A file
  that doesn't match that exact shape -- including anything deliberately
  renamed -- is never a deletion candidate, even if it still has an old
  date somewhere in its name, per Ian's explicit requirement.
- Age comparison uses the venv Python's `datetime` (`.venv/bin/python -c
  "..."`) rather than `date -d`/`date -v`, which differ between GNU/Linux
  and BSD/macOS -- this script already runs on both `mars` and (per
  "--all-emails for a second independent consumer" above) a planned Mac
  checkout, so date-math needed to be portable, not just correct on
  `mars`.
- Both steps log and continue (not `exit 1`) on failure -- unlike
  `safe_push()`'s deliberate hard-stop (an overwrite there is
  destructive), a missed snapshot or a missed prune this week is just
  retried automatically next week, not data loss.

**Why this needs no Mac-specific code at all:** everything is derived
from `RCLONE_REMOTE`, which is already a per-machine value read from
`ops/daily-update.env`. Whenever the Mac's own env file points at its own
OneDrive path (already planned, see "--all-emails" above), the exact same
convention applies there automatically the first time it runs
`intraday-price` -- there is nothing to port or duplicate.

**Verified** against a local fake rclone remote (same technique used to
verify `safe_push()`): a snapshot is created and named correctly; files
40 and 29 days old are pruned; a file exactly 28 days old survives
(strictly `> 28`, not `>=`); a renamed file and a same-date file with a
different extension are both left alone; an unreachable remote directory
logs a warning and exits 0 rather than aborting the run.

### Disk-space alert (2026-10-11)
**Problem:** disk exhaustion on `mars` (see the swap/journal/disk
cleanup work earlier this week) had no automated warning -- it was only
ever noticed because Ian or an investigation happened to run `df` by
hand.

**Decision:** a new, separate script (`ops/check_disk_space.sh`) and its
own systemd timer (`eodhd-disk-space-alert.timer`, hourly, independent
of `run_daily_update.sh`'s schedule), rather than folding this into the
data pipeline:
- Disk-space monitoring is a host-health concern, not a data-pipeline
  one -- tying it to `run_daily_update.sh` would mean it only gets
  checked 3x/week, and specifically *wouldn't* fire in the one scenario
  that matters most (the pipeline itself can't run *because* the disk is
  full).
- Checks `df`-reported available bytes on `/` against
  `DISK_ALERT_THRESHOLD_BYTES` (default 1 GiB, overridable). Below
  threshold, it alerts via the *same* channel already used for stock
  price alerts: `~/repos/alerts/src/notifier.py`'s existing
  `send_sms()`/`send_email()` (SMS first so a failure can be reported in
  the email -- mirroring that module's own `notify_alerts()`), invoked
  by shelling into that project's own `.venv` with `PYTHONPATH=src` and
  its own `.env`/cwd for credentials, so `eodhd2` never imports or
  duplicates `alerts`' code or secrets -- it's a black-box reuse of an
  existing, already-trusted delivery path, not a second alerting system.
- Deliberately only `-VM`-scoped (Ian's own wording) -- no Mac
  equivalent needed, so (unlike `snapshot_and_prune()`) no GNU/BSD `df`
  portability concern applies here.
- No throttling/dedup: every hourly check below threshold sends another
  alert. Not implemented speculatively -- revisit if repeated alerts
  during a sustained low-disk period turn out to be a nuisance in
  practice.
- Like the other systemd units, `eodhd-disk-space-alert.service`/`.timer`
  are gitignored (`User=`, absolute paths) with `.example` templates
  tracked instead.

### Historical tip backfill (2026-10-12)
**Problem:** production's automation only started reliably on
2026-08-05 -- every tip email from 2026-04-08 (the earliest in the
mailbox) through 2026-08-04 was never parsed into `tip_details`, and so
never got a price-window fetch or an `outcomes` row either. Separately,
reviewing a batch of recent tips surfaced three more tickers
(NISN.US/XWIN.US/SATS.US) whose EODHD fetch failed with
`_TransientEodhdResponse` -- researched the same way as the original five
`ticker_aliases` entries (see "ticker_aliases" above) and confirmed as
pure ticker-only renames (NISN->AIOS 2026-02-12, XWIN->XMAX 2026-05-18,
SATS->ECHO 2026-06-24, all `ratio=1.0`), then added.

**Decision on automating that research step:** no. Detection is already
automatic (`_TransientEodhdResponse` logging, `unresolved_tips()`/
`_log_unresolved_tips()`'s warnings) -- that's as far as this gets
automated. Classifying *what kind* of corporate action occurred (pure
rename vs. split vs. merger vs. cash-out vs. a genuine, no-successor
loss) needs judgment against an external source and a price-continuity
sanity check, the same way every existing alias was verified before being
trusted. A wrong automatic classification doesn't fail loudly -- it
silently splices wrong price data into the backtest db, exactly the
failure mode `unresolved_tips()` and this whole table exist to avoid.
Kept as a manual (LLM-assisted-on-request) step, same as the original
five.

**Decision on the backfill itself:** a new `--mode backfill` on
`daily_update.py`, driven by a new batching layer in
`run_daily_update.sh`, run on its own temporary systemd timer
(`eodhd-tip-backfill.timer`) rather than as a single giant one-off run or
a hand-run script:
- **Why batched at all, not one run:** ~3,300-3,400 (code, tip_date)
  tips across the gap (85 weekdays x the ~39.6 tips/day production's own
  history shows), needing one EODHD call each for *both* daily and 5m
  intraday price (Ian wants `outcomes` backfilled too, not just raw
  price) -- roughly 6,600-6,800 calls total against a 1,200/day EODHD
  cap. Comfortably spreadable, since weekdays currently run `tips-only`
  (zero EODHD calls of their own), leaving the full daily cap free.
  (Corrected 2026-10-23: the account's real limit is 100,000 calls a
  day, and an intraday request costs 5 calls, a daily one 1 -- see
  "EODHD budget for the alphanume datasets".)
- **Why a temporary systemd timer, not a script Ian runs by hand each
  day:** Ian's choice, so the fortnight-ish backfill advances on its own
  without a manual step each weekday morning, while he reviews the
  previous night's log (planned login window 6-8am Melbourne time) for
  anything that needs research -- new `ticker_aliases` candidates, or
  anything else `_log_unresolved_tips()`/a crash surfaces.
- **Batch size is `BACKFILL_BATCH_DAYS` (default 14 calendar days)**, an
  env var in `run_daily_update.sh` (overridable via `daily-update.env`,
  same convention as `SNAPSHOT_RETENTION_DAYS`) rather than hardcoded --
  Ian explicitly wanted to be able to widen/narrow it mid-backfill
  without a code change. 14 calendar days reliably covers ~10 weekdays
  (two full Mon-Fri weeks) per batch, matching Ian's own "10 days of tips
  per weekday" plan -- chosen as a *calendar* window rather than
  explicitly walking 10 weekday dates because the newsletter only sends
  on weekdays anyway, so a weekend inside the window just finds nothing
  to download; no separate weekday-skipping logic was needed.
- **Progress tracking:** a small state file (`ops/backfill_state`,
  gitignored -- host-specific progress, not meaningful to share/commit)
  holds the next batch's start date, defaulting to the gap's start
  (2026-04-08) when absent. `run_daily_update.sh` only advances it *after*
  a successful push (`safe_push()`, same as every other mode) -- a crash
  mid-batch just retries the identical window next run, same idempotent
  spirit as the rest of this script. Once the state passes the gap's end
  (2026-08-04), the script logs "backfill complete" and exits 0 without
  touching the db at all -- a deliberate no-op rather than a
  self-disabling timer: disabling the timer via `systemctl` from inside
  an unattended script needs a privilege-escalation path (passwordless
  sudo for that one command) that wasn't judged worth adding for a
  one-time job. Ian disables/removes the unit pair by hand once satisfied
  from the logs that it's done.
- **No `_still_open_tips()` cutoff union** in backfill mode (unlike
  `daily-price`/`intraday-price`) -- every backfilled tip is months past
  its own window closing, so there's nothing "still open" to extend with;
  `tip_list` is built from exactly what was parsed for that batch's date
  range.
- **Email download is read-only**: a new `since_date`/`before_date` pair
  on `download_emails()` (IMAP `SINCE`/`BEFORE`, `SINCE` inclusive /
  `BEFORE` exclusive -- so `end_date` is passed as `end_date + 1 day`)
  narrows the search to exactly the batch's window, with
  `unseen_only=False, mark_seen=False` -- same reasoning as `--all-emails`
  for a second independent consumer (see above): this must never touch
  `\Seen` on mail the normal weekday run has already processed or still
  will. The search-criteria string assembly was pulled out into
  `_build_search_criteria()` so it's unit-testable without mocking an
  IMAP connection; the no-date-filter cases are verified byte-identical
  to the pre-existing behavior.
- **Verified** the batching/state-advance arithmetic against an isolated
  harness (not the real script, to avoid any live IMAP/EODHD/rclone
  calls during testing): the default 14-day batch size produces exactly
  9 batches from 2026-04-08 through 2026-08-04 with the last one
  correctly truncated to the gap end, a non-default batch size (10)
  produces the expected different batch count, and a run after
  completion is a harmless no-op. This caught a real bug before it ever
  ran for real: the date-math `python -c "..."` calls were initially
  indexed `sys.argv[0]`/`sys.argv[1]`/... (copying the pattern from
  `remote_modtime()`'s *shell* code) instead of `sys.argv[1]`/
  `sys.argv[2]`/... -- `python -c CODE arg1 arg2` puts `'-c'` itself at
  `sys.argv[0]`, same off-by-one `snapshot_and_prune()`'s existing
  Python calls already got right.

### IG tiered margins (2026-10-12)
**Problem:** Ian wanted IG's tiered-margin spreadsheet (which ticker can
go short, at what borrow rate, and the position-size tiers before margin
increases) loaded into the db, continuing a monthly archive its
predecessor (`get_ig_margins.py`, copied over from an old, long-gone
"nebula" machine) had been keeping by hand since 2025-02-01.

**Investigation before any code:** downloaded and inspected the real
spreadsheet rather than trusting the old script's assumptions blind.
Found two real data-quality issues the old script didn't handle:
- **Caret-suffixed Reuters codes** (e.g. `APT.AX^B22`) are not part of
  the identifier -- confirmed against real corporate actions (Activision
  Blizzard/Microsoft, Abcam/Danaher, Adamas Pharmaceuticals/Supernus, and
  the Aceto/Achaogen/Adeptus Health bankruptcies all match their
  suffix's encoded month/year almost exactly, using an `A`=Jan...`L`=Dec
  letter scheme). When a ticker is reused after such an event, Reuters
  keeps *both* the retired RIC and the new live one under the same root
  code (e.g. `MTL.AX^C21` and `MTL.AX` both exist) -- exactly 3 real
  `(code)` collisions in the current AU+US data. Dropping every
  caret-suffixed row (not just stripping the suffix text) resolves all 3
  with zero duplicates remaining.
- **14 rows carry a corrupted `tier1_range`** (e.g. `0 - -571,901,888`).
  Checked whether this was a simple sign error (Ian's hypothesis) before
  "fixing" anything: 13 of the 14 share the *exact same* magnitude
  despite being completely unrelated companies with wildly different
  `borrow_rate`s (1.16% to 45.56%) -- inconsistent with a genuine
  per-security overflow (which should vary with each security's price),
  consistent instead with a fixed sentinel/error value IG's backend
  emits when it can't compute a real boundary (every one of the 14 is a
  bankrupt, delisted, or deeply distressed OTC name). `tier1_limit`/
  `tier1_rate` are set to `NULL` for these rather than "corrected" by
  flipping the sign, which would have manufactured a plausible-looking
  but almost certainly fictitious number.

**Decision on scope:** the *sqlite* table (`ig_margins`, in `sda.db`) is
AU/US only, same as the old script -- this is the project's own trading
universe. The *raw monthly spreadsheet* (all ~20 countries) is archived
to OneDrive unfiltered, for continuity with nebula's history, independent
of whatever the sqlite table's own scope ever becomes.

**Decision on history:** `ig_margins` uses PK `(code, download_date)` and
keeps every month's row (`INSERT OR REPLACE` is idempotent for a
same-day retry, but append-only across distinct months) -- Ian's
explicit choice over overwriting a single current snapshot, revisitable
once there's enough history to know how much the data actually moves
month to month. `country` is kept as a plain column despite being
redundant with `code`'s suffix (Ian's own observation) since it costs
nothing and matches the old script's column list.

**Decision on `--mode` vs. a separate script:** `scripts/get_ig_margins.py`
is its own file, not a new `--mode` on `daily_update.py` -- this is a
different domain (broker margin metadata, not tip/price data), matching
the existing `tips_io.py`/`eodhd_io.py` separation ("different concern,
different dependencies, different data model"). It runs on its own
monthly `eodhd-ig-margins.timer`, independent of the weekday/Saturday/
Sunday schedule (Ian's correction after an initial "fold it into the
Saturday run" framing -- the monthly cadence and the historical-
continuity requirement don't fit a weekly job).

**`ops/lib_rclone_sync.sh` (new):** `remote_modtime()`/`safe_push()` were
pulled out of `run_daily_update.sh` into a shared file, sourced by both
it and the new `run_ig_margins.sh` -- both wrappers can touch the same
`sda.db` from independent schedules, so the same ModTime race protection
(see "Manual recovery incident", 2026-10-08) applies to both rather than
being duplicated (and risking the two copies drifting if one is ever
fixed and the other isn't). `recover_leftover_if_any()`/`pull_db()` were
added alongside the moved functions for the same reason -- both wrappers
do the identical pull/leftover-recovery dance.

**Archiving the raw spreadsheet is the wrapper's job, not the script's:**
`scripts/get_ig_margins.py` only downloads locally and writes to
whatever `--db-path` points at -- it never decides where anything lives
remotely, matching `daily_update.py`'s own "never decides where the
canonical database lives" convention. `run_ig_margins.sh` pushes the
downloaded file to `IG_ARCHIVE_RCLONE_REMOTE` (a different remote path
from the db, since it's a different kind of artifact -- an append-only
archive, one new dated file a month, not a single mutable file like the
db -- so it needs no staleness check at all, unlike `safe_push()`). A
failure here is logged and swallowed, not fatal (the db push already
succeeded, which is the important part) -- but unlike
`snapshot_and_prune()`'s weekly snapshots, next month's run won't retry
*this* month's file, so a failure here is a real, permanent gap in the
archive unless someone notices the warning and re-uploads by hand before
the local scratch copy is cleaned up.

**`openpyxl` dependency:** considered removing it (Ian asked) in favour
of a stdlib-only `zipfile`+`xml.etree` parser, since pandas has no
bundled xlsx engine at all -- rejected as meaningfully more code and more
fragile against the sheet's own quirks (merged header cells, shared-
string table) for no functional gain over a small, standard, actively-
maintained library. Kept.

**Verified:** `parse_tiered_spreadsheet()`/`write_to_sqlite()` against
both a crafted fixture spreadsheet (AU/US filtering, caret-dropping,
sentinel-nulling, numeric parsing, history-keeping, same-day-retry
idempotency) and the real downloaded file (8,884 of 9,427 AU+US rows
survive the caret filter -- exactly 543 dropped; exactly 12 of the 14
known sentinel rows remain after 2 were already caret-dropped; zero
`(code)` collisions; BHP.AU's real values sanity-checked by hand).

**Incident during testing (2026-10-12):** an end-to-end test of
`run_ig_margins.sh` was intended to run against local fake rclone
remotes via environment-variable overrides, but `RCLONE_REMOTE`/
`WORK_DIR` were silently clobbered by the real `ops/daily-update.env`
the script sources (a plain, unconditional assignment in that file beats
an exported default) -- so the test's pull/push actually ran against the
real production `sda.db`. No data was lost (every pre-existing table
verified intact afterward) and the content written was correct (the real
spreadsheet, the verified-correct parsing logic) -- Ian reviewed the
outcome and chose to keep it rather than treat it as a rollback
situation. Lesson applied going forward: isolate a test like this by
moving the real env file aside (with a trap to guarantee restoration)
rather than relying on environment overrides a sourced config file can
silently beat.

**Nebula's archive location, and a one-time historical load (2026-10-12):**
Ian placed nebula's full historical archive (2023-08-22 through
2026-10-01) at `onedrive:Data/StockDataAnalytics/mars/tiered` -- the
`IG_ARCHIVE_RCLONE_REMOTE` default (both in `ops/run_ig_margins.sh` and
`ops/daily-update.env.example`) was updated to match, and the real
`ops/daily-update.env` on mars got the explicit var added, so the
ongoing monthly job keeps writing to the same folder nebula always used.

Separately, `ig_margins` was backfilled with every monthly snapshot from
`2026-04-01` through `2026-10-01` (parsed with the exact same
`parse_tiered_spreadsheet()`/`write_to_sqlite()` used by the live job --
no new code needed), on top of the live job's own `2026-10-12` row.
`2026-04-01` was included despite being 7 days before
`BACKFILL_GAP_START` (2026-04-08, the earliest tip email the historical
tip backfill covers) -- at monthly granularity, excluding it would have
left an arbitrary one-month gap right at the start of the backfilled
period for a 7-day technicality, which seemed like the wrong call
relative to the evident intent (margin history aligned with the tip
backfill's coverage). **`tiered.2026-05-01.xlsx` is a cached HTTP 500
error page, not a real spreadsheet** -- confirmed by inspecting its
content (an Akamai edge error page, 502 bytes) rather than attempting to
parse it -- so May 2026 is a genuine, permanent gap in the archive, not
something recoverable by reprocessing. All 6 real months parsed to the
identical 8,884-row AU/US count, and `BHP.AU`'s `tier1_rate` held
constant at 20% across the whole 7-month span -- an early, if small,
data point toward the "how much does this move month to month" question
behind the decision to keep history at all (see above).

### IG's old file was frozen at 2024-04-10; new source; ig_margins_resolved (2026-10-23)
**Problem:** building `ig_margins_resolved` (look up IG's row for a renamed
ticker) showed every snapshot in `ig_margins`, 2026-04-01 to 2026-10-12,
is identical: same 8,884 rows, no value changed. The marketdatasystems.com
file's Last-Modified is 2024-04-10 and the nebula archive's copies are
byte-identical from 2024-05-01 on. So every row describes IG's offering in
April 2024: renamed stocks appear only under their old symbols (GLTO, POAI,
SATS...), and stocks taken over for cash in 2026 (APLS, SLNO, NUVL) are
still listed as open for new positions. `download_date` is when we fetched
the file, not when IG made it.

**New source:** IG's help article "What are IG's shares and ETFs CFD
product details" links its own copy (`TIERED_URL`), which is current
(Last-Modified 2026-10-23, the day it was found) and parses with the same
code. IG's CDN returns 403 without a browser User-Agent, so `curl` sends
one. Differences found: renames are under the new symbols (DMRA, AGPU,
ECHO), cash takeovers are gone, borrow rates mostly 0.8% (0.9% before),
8,213 AU/US rows (8,884), no caret, sentinel or ERROR rows, and a
fractional `tier1_rate` (30.8%), so that column is now REAL. The
monthly timer stays on.

**Decisions:**
- **`source_modified`** (new column, from the server's Last-Modified via
  `curl -R`): when IG last changed the file. Every row from the old source
  is `2024-04-10`. `curl -f` also stops an HTTP error page being saved as
  the spreadsheet (May 2026's archived file is one).
- **`ig_margins_resolved`** (a view, created by `create_resolved_view()` in
  `scripts/get_ig_margins.py`), looked up by the symbol our tables use,
  per snapshot. Which way an alias is followed depends on whether IG's
  file predates the rename (`source_modified < effective_date`):
  - predates it: the new symbol finds IG's old-symbol row (DMRA -> GLTO in
    the 2024 file);
  - postdates it: the old symbol finds the new-symbol row (SATS -> ECHO),
    and IG's row under the old symbol is dropped, since it's another or a
    reused listing: SATS is "Strive Inc 15 PERP" in the 2026-10-23 file. A
    cash-out alias drops the old-symbol row with nothing in its place.

  A row IG lists under the symbol itself wins over both. `ig_code` is the
  symbol IG used, `renamed_on` the alias date (NULL for a direct row).
- Values are IG's, unscaled: `tier1_limit` is a share count for `ig_code`
  (IG's market pages give tiers in shares), not adjusted by an alias ratio.

**Effect, tested on a copy of production with the 2026-10-23 file loaded:**
in the 2024 snapshots 14 new symbols resolve backwards; in the current one
20 old symbols resolve forwards (all 27 aliases except the 3 cash-outs and
4 whose successors IG doesn't list). Tipped tickers found: 1,889 of 2,235
in the 2024 file, 1,773 in the current one (1,754 without the view).
Neither is a fair historical coverage figure: the 2024 file is too old
for recent listings, and the current one omits stocks delisted since
their tip (survivorship). Only researched renames have aliases.

**History loaded the same day.** IG keeps no past versions (its chatbot
confirmed this), so `ig_margins` now also holds every real snapshot we
could find, each with `source_modified` taken from the file's own
`docProps/core.xml` created time (IG generates the file about 23:00 UTC):
- the nebula archive's 10 distinct files, 2023-08-22 to 2024-05-01
  (generated 2023-08-21 to 2024-04-10; the 2024-03-01 file was already a
  week old);
- two Wayback Machine captures of the AU retail file: 2022-01-17
  (marketdatasystems.com copy) and 2025-10-07 (ig.com, generated
  2025-10-06). Their `download_date` is the capture date. Archived next
  to the others as `tiered.<date>.wayback.xlsx`.

The Wayback Machine has nothing else for the AU retail file or the stock
deal settings PDF. Its 2025-10-08 "Tiered Margin Australia.xlsx" has
Professional-level margins (5-10%) and was skipped.

**Stale copies removed (Ian: "when I select distinct download_date, I want
to see the truth"):** the 2026-04-01 to 2026-10-12 snapshots (62,188 rows,
all the 2024-04-10 file again) were deleted, as were the archive's 28
byte-identical copies from 2024-06-01 to 2026-10-01 and the 2026-05-01
error page; 2024-05-01 keeps that version under its real date.
`source_modified` is now the workbook's own created time (when IG
generated it) rather than the CDN's Last-Modified, which for the
2026-10-23 download was 19 hours later. A run that finds a version
already loaded (`already_loaded()`) writes nothing and deletes the
download so it isn't archived either.

### Daily IG snapshots: old mars's copies loaded, and a daily download (2026-10-28)
**Found:** decommissioning the old mars, Ian found 928 copies of IG's file
(2023-03-06 to 2025-10-05, the old marketdatasystems.com copy, downloaded
daily). Grouped by the workbook's created time, they are 358 versions not
yet loaded, near-daily from 2023-03-06 to 2024-04-10; the 543 files from
2024-04-11 on are all the frozen 2024-04-10 version, so the 2024-04 to
2025-10 gap stays. All 371 versions (with the archive's 13) parse, all are
the retail sheet (US median tier-1 rate 20%).

**How much moves day to day** (median per version): about 1,700 AU/US
borrow rates, about 50 shortable flags, about 13 tier-1 limits and rates,
1-2 tickers added or removed. One oddity: 2023-07-12 to 2023-07-19, about
1,470 US tickers carry a flat 5.16% borrow rate, then go back; it's in IG's
own files and was loaded as-is (`doc/LIMITATIONS.md` §6).

**Decision (Ian): keep every daily version, and download daily from now
on.** Point-in-time borrow and shortable data is the reason to keep IG
history at all, and thinning to weekly or monthly throws away exactly the
changes that matter for a trade on a given day. Cost: 3.28M rows; `sda.db`
went from 1.44 GB to 1.89 GB. All 358 were loaded through the same
`parse_tiered_spreadsheet()`/`write_to_sqlite()`, one file per process
(mars's memory), `download_date` from the file name. The files moved from
`tiered/incoming/` into `tiered/` under their own names.

- **Two versions on one date:** `source_modified` is a date, and IG twice
  generated two versions on the same UTC date (2023-03-26; 2024-03-31,
  one of them already loaded as 2024-04-01). `already_loaded()` would have
  skipped the second of each, so the load deduplicated by the full created
  timestamp instead. Both are kept, under different `download_date`s. The
  daily job still uses `already_loaded()`, which can only skip a genuinely
  new version if IG generates two in one day; not worth more machinery.
- **Daily timer:** `eodhd-ig-margins.timer` runs at 21:00 New York, after
  IG's ~23:00 UTC generation in both EDT and EST, and clear of the 04:00
  runs. `run_ig_margins.sh` now skips the push when the script wrote
  nothing (it deletes the download in that case), so an unchanged day
  doesn't re-upload the db.

### sda.db replaced by an error page; pull/push validation and a failure alert (2026-11-19)
**What happened:**
- **2026-11-12 21:04 EST:** the IG run's pull of `sda.db` failed. All
  three rclone attempts got a 585-byte body ("multipart copy: wrote 585
  bytes but expected to write 514654208").
- **The remote copy was broken too.** At the second of the last attempt,
  the remote copy's ModTime changed, and it was now the same 585 bytes of
  OneDrive error HTML. How OneDrive came to replace it is unknown.
- **The junk copy kept being pushed.** `set -e` stopped the run, but left
  the partial download at `DB_PATH`. `recover_leftover_if_any()` treats
  that file as a run's unpushed work. Each later IG run found the remote
  "unchanged since pull", pushed the junk back over the junk, pulled it
  again, and crashed with `sqlite3.DatabaseError: file is not a database`.
- **The daily runs got nothing done.** 11-13's pull failed; 11-14 to
  11-19 refused at leftover recovery, because the remote had changed
  since their own pull.
- **Nothing alerted.** It was found a week later, on 2026-11-19, when Ian
  asked how recent runs had gone.

The ModTime check did what it was built for: it stopped one run
overwriting another's work. But it says nothing about content. A broken
file that nobody else touches passes it every time.

**Recovery (2026-11-19):**
- **Restore:** Ian restored the 2026-11-12 05:20 EST version (the last
  good daily push) from OneDrive's version history on the Mac, and copied
  it into the synced folder.
  - Until the Mac client finished the upload, the remote showed a 0-byte
    placeholder; the web page kept showing 585 bytes.
- **Checks on the restored file:** downloaded to mars and checked:
  - SQLite header and `PRAGMA quick_check`;
  - `tip_details`/`outcomes` up to 2026-11-12;
  - `daily`/`intraday_5m` up to 2026-11-11;
  - `ig_margins` up to download date 2026-11-11.
- **Junk work dirs** moved to `/var/tmp/eodhd-incident-2026-11-12/`.
- **IG file for 11-18:** found in the IG work dir and loaded (8,178
  rows, download date 2026-11-18, generated 11-19 UTC). Also archived to
  `tiered/`.
  - This push hit a 503 mid-upload that rclone retried through; a byte
    comparison of the remote against the local copy confirmed it.
- **Lost:** IG snapshots for 2026-11-12 to 11-17. IG keeps no history,
  and each failed run's download was deleted by the next run's cleanup.
- **Recovered by the normal runs:**
  - The 11-13 to 11-19 tip emails were never downloaded (the runs failed
    first), so they're still unseen on IMAP for the next run to pick up.
  - Prices for still-open tips are refetched by `_still_open_tips()`.

**Decisions (Ian):**
1. **Pull validation** (`pull_db()` in `ops/lib_rclone_sync.sh`):
   - download to `${DB_PATH}.partial`;
   - move it to `DB_PATH` only if its size matches the remote's
     (`remote_size()`) and it starts with SQLite's 16-byte header
     (`is_sqlite_file()`);
   - a failed or junk pull removes the partial and the ModTime sidecar,
     so nothing is left for the next run to "recover".
2. **Push validation** (`safe_push()`, which leftover recovery also goes
   through):
   - refuses a file that isn't SQLite, whatever the ModTime check says;
   - after pushing, checks the remote size matches what was sent.
   - Verified against a local fake remote: good pull; junk remote (pull
     refused, nothing left); junk local (push and recovery refused,
     remote untouched); good push; good leftover recovered; a remote
     moved since pull is still refused; first-ever run.
3. **Failure alert:**
   - each service has `OnFailure=eodhd-failure-alert@%n.service`;
   - that unit runs `ops/notify_failure.sh <unit>`, which sends an SMS
     plus an email with the failed run's last 40 log lines (token
     redacted), through the same `~/repos/alerts` notifier as the
     disk-space alert;
   - not added to the alphanume template (its timers are off since the
     trial).
   - Unlike the disk-space alert, it fires once per failed run, so a
     stuck pipeline sends one alert a run (twice a day at most).

**Not done:** `PRAGMA quick_check` on every pull or push. It takes about 2
minutes on the 2 GB db, and the header and size checks catch this
incident's failure. A genuinely corrupt-but-SQLite file would still get
through until a script fails on it, and then the alert fires.

---

## outcomes design (2026-10-07)

`update_outcomes()` simulates, for every tip, the trade that would result
from buying in the entry zone, selling at target/stop/time, and stores one
row per tip in `outcomes`. Designed from the start with an eventual split
into a separate analysis project in mind (Kelly sizing, portfolio
construction, etc.) -- `outcomes` is meant to be that project's primary
input, which is why it's a stored table rather than computed on demand
(see "outcomes table schema" below) despite this codebase's usual
preference for computing derived state fresh each time.

**Trigger:** called from `daily_update.py`'s `intraday-price` mode
(Sundays), right after the intraday price fetch -- not from `daily-price`
or `tips-only`, since the trigger logic is entirely 5-minute-bar based and
has nothing new to evaluate until `intraday_5m` does.

### outcomes table schema
**Decision:** PK `(code, tip_date)`. `exchange`/`tip_n` are included
(despite not being part of the PK) purely so a row can be traced back to
its exact source `tip_details` row (whose real PK is `(exchange, tip_date,
tip_n)`) for pulling `win_probability`/`pattern_quality_score`/etc. during
analysis. `buy_trigger_price`/`sell_trigger_price` are stored alongside
the slippage-adjusted `buy_price`/`sell_price` so a different slippage
assumption can be explored later by recomputing from the trigger price,
without re-running the whole simulation. `buy_bar_volume`/
`sell_bar_volume` capture the triggering bar's volume at computation time
-- the direct input for Ian's planned investigation into volume-based
slippage, cheap to capture here vs. re-joining `intraday_5m` (millions of
rows) later.

**Deliberately excluded:** `tip_details`'s own inputs (`holding_period_*`,
`stop`, `target`, `entry_zone_*`). Duplicating them risks drift if
`tip_details` is ever corrected/reparsed; reachable via the
`(exchange, tip_date, tip_n)` back-reference instead.

### status: one enum, not separate bought/sell_type fields
**Decision:** a single `status` column (`CHECK`-constrained, same pattern
as `ticker_aliases`) with seven values: `pending`, `aborted`,
`expired_unfilled`, `open`, `closed_target`, `closed_stop`, `closed_time`.

**Reasoning:** two independent fields (a `bought` boolean + a `sell_type`
string, as originally proposed) can represent nonsensical combinations
(`bought=False` with a `sell_type` set) -- "make illegal states
unrepresentable." A single enum also naturally captures a state the
original two-field proposal missed entirely: a tip can be genuinely
*pending* (still inside its entry window, could still trigger), which is
different from *expired_unfilled* (window closed, never triggered) and
different again from *open* (bought, not yet exited). `pending`/`open`
rows sitting unresolved indefinitely are expected, not an error -- same
"surface, don't silently drop" philosophy as `unresolved_tips()`.

**`aborted` vs. `expired_unfilled`:** a stock that trades through the stop
level *before ever entering* is a materially different outcome from one
that simply never reached the entry zone -- the former signals adverse
price action (gap/decline risk), the latter is passive drift. Detected
immediately (not deferred to window-close): once price has breached the
stop without ever having entered, the setup is invalidated regardless of
how much of the entry window remains.

### Fill-price convention: trigger price, with gap-asymmetric realism
**Decision:** `_level_crossed()` (single level: target/stop) and
`_zone_touched()` (a range: the entry zone) both use "fill at the level/
boundary if crossed mid-bar, fill at the bar's open if the bar gapped past
it entirely." For the entry zone specifically: the bar's open if it opened
inside the zone already, otherwise whichever boundary was approached
first (zone_high if falling from above, zone_low if rising from below).

**Reasoning:** with only 5-minute OHLC bars (no tick data), assuming the
best price within any bar that merely touches a trigger is a well-known
source of backtest over-optimism. Fill-at-the-level is the standard,
defensible convention. The gap-handling is deliberately *asymmetric* and
realistic rather than a blanket "use the open": a gap through a sell-side
target fills *better* than the level (favourable to the trader), a gap
through a stop fills *worse* (against the trader) -- this is also where
gap risk shows up in the backtest's numbers for free, without a separate
gap-slippage model.

### Same-bar collisions: assume the worst, always log
**Decision:** if a single bar's range covers both target and stop, assume
stop (the worse outcome) and log a warning. If the exit triggers on the
exact same bar as entry (`_check_open()`'s bars start from `buy_timestamp`
inclusive, so this is possible, not excluded), it's allowed to happen and
also logged.

**Reasoning:** with OHLC-only data, the actual intrabar path is
genuinely unknowable, so there's no way to resolve either case precisely
-- "assume worst case" is conservative (won't overstate performance) for
the collision case, and same-bar entry+exit is realistic enough (a sharp
reversal bar) to allow rather than artificially exclude. Both are logged,
not silently handled, specifically so their actual frequency can be
measured empirically later rather than assumed.

### Slippage: a flat parameter now, a function later
**Decision:** `_apply_slippage(price, side, bps=DEFAULT_SLIPPAGE_BPS)` --
`bps` (default 10, i.e. 0.10% per leg) is a parameter, not hardcoded
inside the function, specifically so a future volume-conditioned model
(bar volume relative to that ticker's own trailing average -- Ian's
planned investigation) can be substituted at the call site without
touching `_apply_slippage()` itself.

### Trading-day window boundaries
**Decision:** `tip_date`/`buy_date` count as day 0. `holding_period_low=N`
means a tip can still enter through day N inclusive (N+1 distinct trading
days total); the entry window closes only once day N+1 (an (N+2)th
distinct day) has been seen. `holding_period_high` for the time-exit
deadline works identically, anchored at `buy_date` instead of `tip_date`.
Day-counting itself (`_trading_days_seen()`) counts dates actually present
in `intraday_5m`, not `exchange_calendars` sessions -- same
half-day-correctness reasoning as `_start_from_actual_dates()`.

**Time exit:** fills at the last available bar's close (not a crossed
level -- there's nothing being "crossed" for a deadline), with the same
slippage treatment as any other exit.

### Duplicate (code, tip_date): lowest tip_n wins, logged
**Decision:** `_seed_new_outcomes()` keeps the lowest `tip_n` (the
newsletter's own best-ranked slot) when the same ticker is tipped more
than once on the same day (e.g. a dual-listed security appearing in both
a NASDAQ and NYSE email) and logs a warning about the discarded
duplicate(s).

### update_outcomes() recomputes fresh, not incrementally
**Decision:** every call fully reprocesses every non-terminal (`pending`/
`open`) row against the complete, currently-available price history for
that tip -- re-scanning bars already examined in a prior call rather than
tracking "where did we leave off." Despite `outcomes` itself being a
stored table (see above -- the opposite choice from `unresolved_tips()`),
the *computation* follows the same wide-recompute-over-incremental-state
philosophy as `_still_open_tips()`/`unresolved_tips()`: per-ticker weekly
data volumes are small, so the wasted re-scan is cheap, and it avoids an
entire class of "which bars have I already looked at" state-tracking bugs.

### Chaining via a dispatch table, not literally-named cross-calling functions
**Decision:** `_advance_position()` is a `while pos["status"] in _CHECKERS`
loop over a `{status: checker_function}` dict, re-applying immediately
whenever a checker changes a position's status -- so a position that both
enters and exits within the same batch of new bars resolves fully in one
call rather than lagging a cycle.

**Reasoning:** this realizes the originally-proposed design (chained
`update_STATUS_positions()` functions, each calling the next by name on
transition) with the same chaining *behavior*, but as a single small loop
over a lookup table instead of N functions referencing each other by
name -- avoids a sprawl of cross-calling functions as more states get
added later, while still fully honoring the "don't lag a cycle" intent.

### update_outcomes() needed the same per-position resilience as tips() (2026-10-08)
**Problem:** the first real run of `--mode intraday-price` after
`update_outcomes()` was wired in crashed outright: one `tip_details` row
had `holding_period_low`/`holding_period_high` both `NULL`, and
`_level_crossed(bar, tip["stop"], ...)` raised an unhandled `TypeError`
(`'>' not supported between NoneType and float`) three calls away from
the actual cause, aborting `update_outcomes()` -- and, since it runs
inside the same `with Database(...)` block as everything else in
`daily_update.py`, the whole script, before the "push db back to
OneDrive" step ever ran. Exactly the same shape of problem `tips()`
already solved (see "tips() per-tip failure handling" above), just not
yet applied here.

Root cause, confirmed by querying the affected db directly: a real
`tips_io.py` parsing gap, not a fluke -- `holding_period_low` is `NULL`
for 54 of 90 full-detail-card tips (`tip_n` 1-3) in the captured history,
but 0 of the compact-card tips (`tip_n` 4+). Worth investigating in
`tips_io.py` separately; not yet done.

**Decision:** two changes, mirroring `tips()`'s fix exactly:
1. `_load_tip()` now validates all six fields it selects and raises
   `ValueError` naming the exact missing field(s), rather than letting a
   `None` silently reach a price comparison several calls later as an
   opaque `TypeError`.
2. `update_outcomes()`'s per-position loop wraps the fetch/advance/write
   in `try/except Exception`, logging (with `_resource_snapshot()`, same
   as `tips()`) and skipping rather than aborting the whole run.

Re-running against the recovered production db (see below) surfaced a
second, still-uninvestigated failure shape under the same resilience net:
a handful of tickers raised a bare `TypeError` (not caught by the new
`_load_tip()` validation, so likely a `None` in a bar's OHLC values
rather than a tip field) -- logged and skipped correctly either way, but
worth root-causing later.

### Manual recovery incident: run_daily_update.sh's leftover-db recovery doesn't account for a different mode updating the remote (2026-10-08)
**Problem:** the crash above left a local scratch db uncommitted to
OneDrive (by design -- `run_daily_update.sh`'s `set -euo pipefail` aborts
before the push step on any failure). Before it could be recovered, the
*next morning's separate* `tips-only` run completed normally and pushed
two new tips to the OneDrive db. At that point, `run_daily_update.sh`'s
own "found a leftover local db from a previous run" recovery logic (see
its own comments) would have blindly done `rclone copyto` of the stale
local file over the now-newer remote one -- a whole-file overwrite, not a
row-level merge -- silently destroying those two new tips (and, since
their source emails were already marked `\Seen`, not trivially
recoverable). The recovery logic's implicit assumption -- "the only thing
that could have changed the remote since I last pulled is my own prior
incomplete run" -- doesn't hold once multiple modes (`tips-only`/
`daily-price`/`intraday-price`) can each independently update the same
remote file.

**Recovery performed manually instead of letting the automatic path run:**
pulled the current (newer) remote db fresh, `ATTACH`ed the stale local
scratch db, and copied only its `intraday_5m` rows in (`INSERT OR REPLACE
... SELECT * FROM stale.intraday_5m`) -- preserving both the newer
`tip_details`/`tip_exchange` state and the expensive intraday fetch work
from the crashed run. Ran the now-fixed `update_outcomes()` against the
merged result, then pushed. The stale scratch directory was then deleted
so a future service start wouldn't re-trigger the unsafe automatic
recovery against now-obsolete data.

**Fixed 2026-10-09:** `run_daily_update.sh` now snapshots `${RCLONE_REMOTE}`'s
rclone `ModTime` into a sidecar file (`${DB_PATH}.pulled_modtime`, living
in the same mode-specific `WORK_DIR` so it's cleaned up automatically on
success) at pull time, and a new `safe_push()` re-checks the remote's
current `ModTime` against that snapshot before *every* push -- both the
leftover-recovery retry (the branch that actually caused the incident
above) and the normal end-of-run push (the same race can happen there
too: the Saturday/Sunday overlap case the mode-specific `WORK_DIR` split
already anticipates means two sibling runs can genuinely have concurrent
in-flight local copies). If the remote has moved since this run's own
pull, the push is refused -- loud failure, `DB_PATH` left in place for
manual merge -- rather than a silent overwrite.

`rclone hashsum` was checked first and rejected: it comes back empty
against this OneDrive remote for a recently-modified file (not computed
server-side yet), so `ModTime` via `rclone lsjson` is the reliable signal
here, not a hash. `remote_modtime()` also has to distinguish "doesn't
exist yet" (`rclone`'s own exit codes 3/"Directory not found" and
4/"File not found" -- a legitimate state on the very first-ever run)
from "couldn't be reached at all" (any other nonzero exit, e.g. a real
network failure) -- conflating the two would otherwise either abort
every first-ever run for no reason, or silently treat a real connectivity
failure as "safe to proceed." This doesn't attempt an automatic merge
(that needs table-level knowledge, same reason the actual incident was
recovered by hand with an `ATTACH`-based merge rather than scripted) --
it only turns a silent destructive overwrite into a loud stop, which is
exactly the outcome the manual recovery above already reached. Verified
against a local fake remote (rclone also operates on plain filesystem
paths) across all the relevant cases: first-ever run, normal recovery
with the remote unchanged, the actual race (remote changed since pull --
refuses, remote left untouched, leftover preserved), a leftover with no
snapshot at all (a pre-fix leftover -- refuses rather than guessing), and
an unreachable remote (refuses rather than guessing).

### outcomes only triggers on real-volume bars (2026-10-08)
**Problem:** the second failure shape surfaced by the resilience fix above
(a bare `TypeError`, not caught by `_load_tip()`'s validation) affected a
dozen-plus tickers. Root-caused by querying `intraday_5m` directly and
cross-checking a live EODHD fetch for the worst case (`WBD.US`, 156 NULL
rows across two full sessions): EODHD itself returns rows with valid
timestamps but blank OHLCV for stretches with no real trade -- not a
parsing bug. A database-wide scan found this is systematic, not isolated:
**435 (code, local_date) pairs** across the whole table have at least one
NULL-OHLC bar, and **100% of them (435/435)** start their NULL run at
exactly `09:30:00` (market open) -- consistent with thin opening liquidity
on small/micro-cap tickers (this newsletter's usual universe), with
`WBD.US`'s two-full-day case being an extreme version of the same thing
rather than a separate cause. `csv2pandas_intraday()`'s per-day forward-
fill (see "Padded rows use zero volume") has nothing to fill these leading
gaps from within the same day, so they reach SQLite as `NULL` -- exactly
what `_level_crossed()`'s price comparisons choked on.

**Decision:** rather than just patching the `NULL`, asked what should
actually happen here as a trading-logic question. Ian's answer, framed as
"what would a minimum-viable-product trading robot actually do": **delay
all trades until a bar with real volume appears.** A `vo == 0` bar --
whether EODHD returned nothing for that slot or returned blank fields,
both normalize to `vo == 0` in `csv2pandas_intraday()`, see "Padded rows
use zero volume" -- represents no real executable price, synthetic or
not, and should never be eligible to trigger an entry, a target/stop exit,
or even a time-exit fill. `_check_pending()`/`_check_open()` now scan only
`bars.filter(vo > 0)` for all three trigger types; `_check_open()`'s
time-exit fills at the last *real* bar's close, and defers (stays `open`)
rather than forcing a fill if no real bar has arrived since buy at all
(an extended halt/illiquid stretch) -- consistent with "pending/open
sitting unresolved indefinitely is expected, not an error" (see
`unresolved_tips()`). Window-closing (`_entry_window_closed()`/
`_time_exit_due()`) is unaffected -- still counts every calendar day
actually present, real-volume or not, since that's a question of elapsed
time, not of execution. This fixes the `TypeError` as a side effect of
doing the financially-correct thing, not as a separate patch: a bar
excluded from the trigger scan can never reach a price comparison, `NULL`
or otherwise.

**The look-ahead-bias question, resolved 2026-10-08:** Ian also asked
whether the *padding value itself* for these gaps should change --
specifically, whether the open of the first real-volume bar of the day is
a better stand-in for the zero-turnover period than carrying forward
yesterday's close, while flagging his own concern about "using future
data." That concern is correct and is the standard objection: filling an
*earlier* gap with a *later* bar's price is textbook look-ahead bias (the
model would be informed, at 9:30, by a price that doesn't exist until
whenever the first real trade actually prints) -- exactly the class of
error point-in-time-correct backtesting exists to avoid. The existing,
already-documented convention (forward-fill from the last known price --
see "Padded rows use zero volume") is correct precisely because it's
strictly backward-looking; the only gap was that it was scoped per-day,
so a session's leading bars had nothing *within that day* to carry from.

**Decision:** extend the forward-fill in `csv2pandas_intraday()` across
day boundaries instead of switching to the first-real-trade's open. The
per-day padding loop no longer calls `.ffill()` on `op`/`hi`/`lo`/`cl`
inside the loop; each day's grid-merged frame (still built per-day, so no
new timestamps are invented between days) is appended unfilled, then
`.ffill()` is applied once across the full, chronologically-sorted
concatenation (`days` is now explicitly `sorted(...)` to guarantee this).
A day's leading gap now carries the previous trading day's last real
close; only the very first bar of a ticker's entire fetched history (no
earlier day to carry from at all) can still be `NULL` -- an unavoidable
floor, not a bug, and covered by its own test
(`test_csv2pandas_intraday_first_bar_ever_stays_null_if_blank`).

No longer load-bearing for `outcomes` specifically -- padded bars are
already unconditionally excluded from every trigger decision regardless
of their fill value (see above) -- but this closes the gap for every
other consumer of raw `intraday_5m` (charts, DB Browser, future code)
that doesn't do its own `vo > 0` filtering, and it only applies to data
fetched from now on: existing `NULL` rows already written to the
production db before this fix stay `NULL` unless/until that date range is
naturally re-fetched (e.g. via `_still_open_tips()`'s backfill window) --
no retroactive backfill was run.

### Daily-bar outcomes fallback (2026-10-13)
**Problem:** Ian noticed `outcomes` would permanently drop four closed-end
funds (EMF.US, AWP.US, CHY.US, JRS.US) surfaced by the tip backfill --
each has complete `daily` coverage but EODHD returns zero rows for every
intraday interval tried (5m, 1h), confirmed against a known-good ticker
in the identical date window to rule out a fetch-mechanism bug. Since
`_check_pending()`/`_check_open()` only ever scan `intraday_5m`, these
four would stay `pending` forever -- and scoping the actual size of the
problem (rather than guessing from 4 examples) found it's not an edge
case: **69 tip-rows across 57 distinct tickers** currently have full
daily coverage but zero intraday, stale-pending with no realistic path
to ever resolving. Ian's concern was specifically about a planned future
pass computing statistics over every `outcomes` row -- permanently-stuck
`pending` rows are exactly the kind of silent gap that would quietly
skew that analysis.

**Decision:** `update_outcomes()` falls back to `daily` bars when
`intraday_5m` has zero rows for a ticker, but only once two conditions
both hold (`_load_bars_with_fallback()`):
- the tip's window has permanently closed (`tip_date + n2*2+5` calendar
  days in the past -- the same buffer `unresolved_tips()` already uses to
  call a gap "permanent" rather than "still filling in"), and
- `intraday_5m` has zero rows for this code **at all**, not just from the
  current anchor date onward -- distinguishes "EODHD has never had any
  intraday history for this ticker" from "hasn't been fetched yet this
  week" (don't guess early) or "has intraday elsewhere in time, just not
  from this anchor" (a genuine coverage gap -- don't paper over it with
  daily data; let it keep surfacing as a real problem).

The daily bars are normalized into the exact column shape intraday bars
already have (`date` -> `local_date`; a null `local_time` column added)
so `_check_pending()`/`_check_open()`/`_sell_fields()`/`_trading_days_seen()`
etc. needed **zero changes** -- they just operate on whichever `bars`
they're handed. The existing `vo > 0` filtering carries over unchanged
(a zero-volume daily row is padding, same convention as intraday).

**The precision tradeoff, and why it's tagged rather than silently
blended:** a daily OHLC bar has no intrabar ordering -- a single day's
range can span both target and stop far more often than a 5-minute bar
does, so the existing "assume stop, log a warning" same-bar-collision
rule (see "Same-bar collisions: assume the worst, always log" above)
fires routinely for daily-resolved positions instead of rarely. That
makes a daily-resolved outcome systematically lower-fidelity than a
5-minute-resolved one, not a like-for-like substitute. Rather than
either (a) blending them silently, contaminating the 5-minute population
for Ian's planned stats pass, or (b) leaving them unresolved forever and
permanently losing 57+ tickers' signal, a new nullable `fill_granularity`
column (`'5m'` / `'1d'`, no DB-level CHECK constraint -- SQLite can't
retroactively constrain a column added via `ALTER TABLE` to an existing
table) records which bar source actually produced each position's
current state, so a later statistical pass can include, exclude, or
segment by it deliberately instead of either option happening by
accident.

**Migration for the existing production table:** every row resolved
before this column existed was necessarily resolved against
`intraday_5m` (the daily fallback didn't exist yet, so there was no other
path) -- a one-time `ALTER TABLE` + `UPDATE ... SET fill_granularity =
'5m' WHERE fill_granularity IS NULL AND status NOT IN ('pending', 'open')`
retroactively tags all pre-existing terminal rows, gated on the column
not already existing (same "only fires for a table created before X was
part of the DDL" pattern as `local_time`'s migration in `pandas2sqlite()`)
so it runs exactly once. Still-`pending`/`open` rows need no backfill --
they get tagged naturally the next time they're actually (re)checked.

**Verified** against a scratch copy of the production db: all four named
CEFs resolved and tagged `'1d'`; 128 total rows resolved via the fallback
across the wider 57-ticker backlog; the other 213 stale-`pending` rows
(a separate, larger gap -- no price data of any kind, likely from the
pre-backfill transition period -- not today's problem) correctly stayed
untouched; 1,794 pre-existing resolved rows retroactively tagged `'5m'`
by the migration; and the predicted increase in same-bar-collision
warnings was observed (9 new warnings), confirming the precision tradeoff
is real and now visible rather than silent.

### Daily fallback needs EODHD's confirmation, not an empty table (2026-10-14)
**Problem:** running `unresolved_tips()` against `intraday_5m` (it had only
ever been run against `daily`) flagged 95 tips. 91 were from 2026-08-05..19,
the first fortnight of automation: their 5-minute data was simply never
fetched (they aged out of the Sunday job's ~45-day still-open window before
its first run on 2026-10-04, and the historical backfill stops at
2026-08-04). For 102 of these tips -- mostly blue chips like KLAC, DASH,
C -- `_load_bars_with_fallback()` saw "zero `intraday_5m` rows for this
code, window closed" and resolved the outcome from daily bars, exactly as
designed. But that condition was only ever a *proxy* for "EODHD has no
intraday for this ticker"; it can't tell that apart from "nobody asked
yet". EODHD had full 5m data for all of them. A second, compounding gap:
once a row was terminal at `'1d'`, nothing ever revisited it, so even
after 5m data was fetched the less precise result stuck.

The data was fixed by hand the same day (re-fetch + delete/reseed of the
affected rows -- see the "unresolved tips cleanup" notes); this entry is
about stopping it recurring.

**Decision:**
1. **Positive evidence, not absence.** `csv2pandas_intraday()` now raises
   `_NoIntradayData` (a `ValueError` subclass, so existing handling is
   unchanged) for EODHD's well-formed-but-empty response. `tips()` catches
   that one case and records `(code, tip_date, tablename)` in a new
   `intraday_unavailable` table before re-raising into its usual
   log-and-skip; any later successful fetch for the same tip deletes the
   row. The fallback now additionally requires such a row. Other failures
   (`_TransientEodhdResponse`, network errors) deliberately don't count --
   only EODHD actually saying "nothing here" does.
2. **Reopen when better data arrives.** `update_outcomes()` first deletes
   any `'1d'` row whose ticker now has `intraday_5m` bars on/after its
   tip_date (`_reopen_daily_resolved_with_intraday()`, logged), so
   `_seed_new_outcomes()` re-adds it `pending` and it's recomputed at 5m in
   the same call. This makes a wrong fallback self-correcting rather than
   permanent.

The existing "zero intraday rows for this code at all" condition is kept
alongside the new one (conservative: a ticker with intraday elsewhere in
time is still treated as a real gap to surface, not papered over).

**Why per tip, not per ticker:** "EODHD has nothing" is only known for the
window that was actually asked for; a ticker can gain intraday coverage
later (e.g. an IPO). Keyed per tip it's exactly as strong as the evidence.

**Existing production rows:** the four CEFs (EMF/AWP/CHY/JRS) resolved
`'1d'` before this table existed have no confirmation row. They're terminal
and have no intraday data, so neither change touches them; only a full
outcomes rebuild would leave them `pending` until their next intraday
fetch records the confirmation.

**Nightly detection:** `_log_unresolved_tips()` now also checks
`intraday_5m` (it had been daily-only -- see "weekday/Saturday/Sunday
split"), which would have surfaced the August gap weeks earlier. Tips
whose outcome is `fill_granularity='1d'` are expected to be short there,
so they're counted in the log line rather than listed as problems.

### Stale-ticker check, and unresolved_tips() counted the wrong rows (2026-10-15)
**Problem:** BLBX and ELWS were both tipped months after a ticker change
(-> ALOY, -> PDC), so EODHD had nothing under the tipped symbol at all.
`unresolved_tips()` only flags a tip once its ~45-day window has closed,
so each took six weeks or more to surface.

**Decision:** `_log_stale_tickers()` in `daily_update.py` warns, from a
week after the tip, about any tip whose symbol has no `daily` bars in the
14 days up to tip_date. The newsletter charts a stock before tipping it,
so missing *pre*-tip history is a much sharper signal than short post-tip
coverage: a merger or delisting after the tip (CTRA) leaves pre-tip
history intact and stays `unresolved_tips()`'s job. Tickers with an alias
already effective by tip_date are skipped. The entry zone goes in the log
line because matching it against a candidate's prior close is how BLBX
and ELWS were confirmed (see `doc/TICKER_ALIASES.md`).

**What the first run against production found instead:** 31 ordinary
tickers (AVGO, ADI, GLW...) from 2026-08-05..14. Their `daily` windows
had never been fetched -- the same aging-out as the 5m gap in the entry
above, never checked for `daily`. `unresolved_tips()` hadn't noticed
because it counted every row from tip_date onward with no upper bound, so
a later tip's rows for the same ticker covered for the missing window
(IESC's 08-14 tip "had" 24 days, all from 09-08 on). It also counted rows,
not dates, so one day of 5m bars (~78 rows) passed the 21-day threshold.

**Fix:** `unresolved_tips()` now counts distinct dates within the tip's
own window (`tip_date` .. `tip_date + n2*2+5`). Re-fetched `daily` for all
320 tips from 2026-08-05..14; the `daily` check is back to HOOZ/THR and
the stale-ticker check is clean. The corrected count also flags 42 tips
from 2026-08-05..19 with partial `intraday_5m` windows (6-20 days),
which the row count had hidden.

### outcomes triggers are bounded to the tip's own windows; same_bar (2026-10-16)
**Problem 1, same-bar entry and stop:** `_check_pending()` checked each bar
for a stop breach before the entry zone, so a bar that touched both was
always `aborted` (0R). That's the optimistic reading, the opposite of the
"assume the worst" rule used for target/stop collisions, and plainly wrong
when the bar opened inside the zone (the entry is certain). Only WS.US
2026-08-05 was affected.

**Decision:** a bar reaching both the zone and the stop is an entry,
stopped out on the same bar, unless it opened at/below the stop (the setup
broke before any trade: still `aborted`). Every same-bar case is recorded
in a new `same_bar` column (`entry_target`, `entry_stop`,
`entry_target_stop`, `target_stop`) rather than only logged, so analysis
can exclude or test them.

**Problem 2, unbounded scans (found while replaying every row to fill
`same_bar`):** neither checker limited itself to the tip's windows.
`_check_pending()` looked for an entry in every bar the table held for the
ticker, so bars fetched for a *later* tip of the same ticker could
"enter" a tip months after its entry window (ALGM 2026-04-17,
`holding_period_low=2`, entered 2026-07-30). `_check_open()` checked
target/stop on every bar after the buy, and the time exit sold at the
newest bar in the table rather than at the deadline (TSLA 2026-09-09,
`holding_period_high=7`: should sell 09-18, sold 10-07). So a stored
result depended on what else happened to be in the table when it was
computed. The backfilled tips, fetched with their full 20-day window in
one go, were hit hardest.

**Decision:** `_window_bars()` restricts trigger scans to days
0..`holding_period_low` (entry, from tip_date) and 0..`holding_period_high`
(exit, from buy_date), which is what those fields were always documented
to mean. The time exit is the deadline day's last real close.

**Rebuild:** the whole table was rebuilt from scratch (DELETE, then
`update_outcomes()`), after recording EODHD's no-intraday confirmation for
the 4 closed-end funds so their daily-bar rows came back. 677 of 3,213 rows
changed, mostly positions previously held past their deadline
(closed_stop -> closed_time 243, closed_target -> closed_time 116) and
entries previously taken after the window (now `expired_unfilled`).
Closed trades: 2,583 -> 2,494, total R -300.7 -> -192.6, mean R -0.116 ->
-0.077. A second `update_outcomes()` call changes nothing.

`doc/OUTCOMES_SCHEMA.md` (new) documents the table for the analysis
project.


### Dead intraday days: the third rename signal (2026-10-18)
**Problem:** SBLX.US (tipped 2026-05-26, renamed FABC 2026-04-29) was only
caught because its backfilled window happened to be short. EODHD kept
serving SBLX *daily* bars until 07-10, but from the rename date its *5m*
rows had no trades (vo=0, prices filled forward from the 04-28 close). So
the `daily` checks were clean, and `unresolved_tips()` counts days that are
present, empty or not. A one-off scan of production for 5m days with no
volume while the daily bar traded found one more: RVYL.US -> RTB.US
(2026-05-13), whose tip had closed before the rename, so its outcome was
fine. Bars with no volume never trigger an outcome, so a tip on such days
resolves wrongly or stays unresolved. SBLX's first, pre-alias result was
`expired_unfilled` from those empty bars; on FABC's real bars it's
`aborted`.

**Decision:** `_log_dead_intraday()` in `daily_update.py`, run every mode
after the other two checks. It flags days inside a tip's window where
`intraday_5m` has bars, none with volume, and the `daily` bar traded at
least `DEAD_INTRADAY_MIN_DAILY_VO` (5000) shares. The threshold is there
because genuinely thin tickers (MKDW, RDAC: a few hundred shares a day)
have whole empty 5m days legitimately; both renames had 9,600+ shares on
every dead day. Days with no 5m rows at all are left to
`unresolved_tips()`. Days with some 5m volume but far less than daily (2-5%
on a busy day, seen on FGNX/AKTX/PBT/AEHL) aren't flagged: their bars are
real, it's a volume-reporting mismatch. No alias exclusion is needed: once
an alias is added and the window re-fetched, the days have real volume
and drop out on their own; if the re-fetch is forgotten, the check keeps
reminding.

**Lesson recorded in `doc/TICKER_ALIASES.md`:** set an alias's
`effective_date` from whichever feed stops first; for SBLX that was the 5m
feed, nearly three months before daily.

### Intraday cash-out bars (2026-10-21)
**Problem:** the guard above was hit for real. The newsletter tipped
NUVL.US on 2026-07-06, during GSK's $124.00 cash tender; the merger
completed 07-15, inside the tip's 5m window. With NUVL's cash alias in
place, `tips()`'s 5m fetch raised `NotImplementedError` (caught, logged,
skipped), so the window could never be completed and `unresolved_tips()`
would have flagged the tip every night. The outcome itself was right
(`closed_time` at the 07-14 deadline, from bars an earlier NUVL tip had
already fetched). The newsletter tipped NUVL three times during the
tender, so this is likely to recur with later takeovers.

**Decision:** `_fetch_intraday_resolved()` resolves a cash alias with
`_generate_intraday_cashout_rows()`: flat bars at `cash_price`, `vo = 0`,
for every bar slot (open up to the last bar before close, from the
calendar's schedule) of every session from `effective_date`. The same
convention as `_generate_cashout_rows()` for daily. Zero-volume bars never
trigger an entry or exit (see "outcomes only triggers on real-volume
bars"), so they only complete the window; any position still open at the
cash-out time-exits at its last real close, at or near the deal price.
The old objection (no real 5m price path exists) still holds, which is why
the bars carry no volume rather than pretending to be trades.

### Splits inside a tip's window (2026-10-23)
**Problem:** EODHD's daily `op`/`hi`/`lo`/`cl` and all intraday bars are
unadjusted for splits; only daily `ac` is adjusted (checked on NVVE's
1-for-18, 2026-07-06: close 0.32 then open 5.97; `ac` 5.76 = 0.32 x 18).
The tip's entry zone, target and stop are in pre-split prices, so a split
inside the window looks like a crash (forward split, a false stop) or a
surge (reverse split, a false target). Scanning production for splits
inside tip windows found one: CVNA 2026-04-28, bought at 403, 5-for-1 on
2026-05-08, recorded `closed_stop` at -8.43R on the 81 post-split open, the
worst row in the table. Aliases can't express this (same symbol).

**Decision:** `update_outcomes()` converts bars on/after a split into
pre-split terms in memory before the triggers see them
(`_splits_after()`, `_split_adjust()`). Ian's option (a), "adjust the tip's
levels", rather than rescaling stored bars; scaling the bars by the factor
is the same as dividing the levels by it, and keeps every checker
unchanged. Stored bars stay unadjusted. The split is read from the jump in
daily `ac`/`cl` between consecutive rows, so no API calls:
- only a jump of more than `SPLIT_MIN_JUMP` (1.25x either way) counts, so
  dividends are ignored;
- the unadjusted close must move more than the adjusted one. `ac` rows
  fetched at different times can sit on different bases after a later
  split, which also jumps `ac`/`cl`, but there `cl` is continuous;
- a split dated on the tip date itself isn't adjusted (it's unclear which
  basis the newsletter quoted) and is logged as a warning.

Outcome prices (`buy_price`, `sell_price` etc.) are therefore in the tip
date's price terms: CVNA's `sell_price` is 364.51, i.e. 72.90 x 5.

**Spin-offs also qualify:** ATRO (1.25x, 2026-06-15) and REZI (1.44x,
2026-08-04) are adjusted the same way. That's the right reading for a
holder (the value lost from the share price is held in the spun-off
shares), and neither outcome changed.

**Large special dividends too (Ian, 2026-11-24: good enough for now):**
INDV/SUPN paid $8.13 cash on 2026-11-03 (36.28 -> 28.15, 1.29x), which
the same rule treats as a split. Scaling the later bars up by a ratio
approximates the holder's value (shares plus the cash); the exact
treatment would add the fixed amount instead. A dividend under 25% of
the price isn't adjusted at all. Neither INDV outcome spans the date.
Revisit if a tip's position does.

**Verification:** a full rebuild on a copy of production changed 4 of 5,293
rows. CVNA went to `closed_stop` at -1.01R on 05-13 (low 72.97 x 5 is
below the 364.87 stop). The other three weren't split-related: CBZ
2026-08-07, CRSR 2026-08-10 and LB 2026-08-11 were terminal rows decided
before their 5m windows were completed (the 2026-08-05..19 gap), which is
never revisited once a row is terminal. All four were recomputed in
production; closed trades 4,388 -> 4,390, total R -213.4 -> -206.1.

### Entry bar: no target exit from before the entry (2026-11-21)
**Problem (found by sda):** `_check_open()` scanned bars from
`buy_timestamp` inclusive and applied `_level_crossed()` to the entry bar
like any other. An entry bar that opened at/above the target and fell into
the zone was recorded as an entry at `entry_zone_high` and a target exit
at the bar's **open**, a price from before the buy. sda's simulator,
written from `doc/OUTCOMES_SCHEMA.md`, matched every other row and
differed on 19 in-sample exit prices, all of this kind.

Checking every production `entry_target`/`entry_target_stop` row (67, by
the entry bar's open) showed a second, related case:
- **opened at/above the target (21 rows):** sold at the open, impossible;
- **opened between the zone and the target (18):** sold at the target,
  but the bar may have made its high before falling into the zone, so the
  exit is unknowable from OHLC;
- **rose into the zone from below (2), or opened in it (26):** the target
  can only have come after the entry; fine.

**Decision (Ian, option 2 of two):** on the entry bar, an entry from above
takes a target exit only if the bar **closed at or above the target**
(which proves the price crossed it after entering), filled at the target.
Otherwise the position stays open and later bars decide it. If the bar
also reached the stop, it's `closed_stop` with `same_bar = 'entry_stop'`.

**Alternative rejected:** sda's minimal fix, fill at the target but keep
the exit. It removes the impossible price but keeps the 18 unknowable
exits, against the "assume the worst" rule used for every other same-bar
case (target/stop collisions, entry and stop on one bar).

**Effect (production, 2026-11-23):** 68 `entry_target*` rows: 39
entries from above (21 opened at/above the target, 18 between zone and
target), 3 from below, 26 opened in the zone. Of the 39, 9 closed
at/above the target and stay `closed_target` at the target (6 of them had
sold at the open); 30 are re-decided by later bars (24 later
`closed_target`, 6 `closed_stop`). So 36 rows changed; the other 32 came
back identical. Closed trades' total R
-340.3 -> -354.8 (5,407 rows; the count doesn't change).

**Rebuild:** terminal rows are never revisited, so every row with
`same_bar LIKE 'entry_target%'` was deleted and `update_outcomes()`
reseeded and recomputed them (the 28 unaffected ones come back
identical). Extracts now record the rules in force as
`extract_info.outcomes_rules` (`OUTCOMES_RULES` in `src/eodhd_io.py`).
The delivered sda extract isn't rebuilt; sda's simulator has both rules.

---

## tips_io design

### All tickers appended with ".US"
**Decision:** tips_io.py always appends ".US" to ticker codes.

**Reasoning:** StockDataAnalytics only covers US stocks. There is no exchange
indicator in the email HTML.

**Risk:** If the newsletter ever adds non-US stocks, this will silently produce
wrong codes. No defensive check exists for this.

### Two-format parser
**Decision:** `_parse_tip_card()` detects full-detail vs compact card format
per card (`tip_n <= 3` vs `tip_n > 3`) and branches internally, rather than
using two separate functions.

**Reasoning:** The email format changed between April 2026 (all full) and June
2026 (3 full + 17 compact). The two branches share enough structure (both
populate the same result dict) that a single function with an if/else reads
more clearly than two functions with a large overlapping field list.

**Risk:** Future email format changes will require updating the parser. The
format is controlled by the newsletter provider and can change without notice.
The test suite includes specific value assertions against real emails which
will catch format changes.

### Unified per-quality score column (supersedes "numeric score values absent
### from compact cards")
**Decision (2026-09-12):** Each of the four per-tip qualities (pattern
quality, setup, risk/reward, context) has exactly one score column
(`pattern_quality_score`, `setup_score`, `risk_reward_score`,
`context_score`) and one colour column, populated for *every* tip 1-20 —
not separate `..._number`/`..._height` columns with one half always zero.

**Reasoning:** The original decision (below, kept for history) held that
compact cards (tip_n 4-20) carry no numeric score, only a coloured bar, so
the number columns were left `None` for them. Forensic analysis of every
captured email (166 emails, 13,040 individual score bars) showed this bar
is not just a colour indicator — its rendering is fully deterministic from
the underlying score:
- Each quality has a fixed maximum: pattern_quality=40, setup=20,
  risk_reward=18, context=20 (these sum to 98, matching the newsletter's
  own "Total Score: X / 98" on every full card with zero exceptions).
- The bar's outer box is a constant 40px on full cards and 24px on compact
  cards, regardless of category, and the filled height is always exactly
  `score / category_max * box_height` (floor-rounded) — confirmed as a
  unique exact fit for Setup and Risk/Reward, and consistent for Pattern
  Quality and Context.
- The colour itself follows a single universal rule across all four
  categories and both card formats: fill fraction >=0.75 -> green, 0.50-0.74
  -> yellow, <0.50 -> orange (red never observed on any of the four
  qualities in the captured corpus). Zero exceptions across all 13,040 bars.

This means a compact card's bar height can be inverted back into an
estimated score using the same box/max constants (see `CATEGORY_MAX`,
`BOX_HEIGHT_FULL`, `BOX_HEIGHT_COMPACT`, `_height_to_score()` in
`tips_io.py`), giving one continuous score column across all 20 tips
instead of a column that's only ever populated for 3 of them.

**Precision caveat:** full-card scores are exact (the newsletter's own
printed number). Compact-card scores are *estimates* reconstructed from a
24px-tall bar and are only accurate to roughly +/-0.75-1.7 points depending
on category (see `doc/LIMITATIONS.md`). Downstream code that needs to tell
the two apart should compare `tip_n <= 3` rather than assume the column
means the same precision everywhere.

**Validation, not enforcement:** the parser cross-checks its own work on
every card — score bounds (`[0, category_max]`), the derived-vs-parsed
colour (should agree; see the original per-quality decision below on why
this is a stronger check on full cards than compact ones), and the full
card's own "Total Score: X / Y" text against the 4 parsed scores and the
expected /98 denominator — logging a warning (not raising) if the
newsletter's template or scoring rubric ever changes underneath us. As of
this decision, running the new parser across the entire 166-email archive
produces zero warnings.

**Original decision (2026-09 and earlier, now superseded above):**
pattern_quality_number, setup_number, risk_reward_number, context_number
were None for compact cards; only bar colours were extracted, because the
compact card format was believed not to encode a numeric score at all.

### newsletter template change 2026-08-31
**Problem:** `update_outcomes()`'s per-position resilience fix (see
"outcomes design" above) was logging `tip_details` rows with NULL
`holding_period_low`/`high` for every full-detail tip (`tip_n` 1-3) --
54/90 at the time, growing to 168/276 by 2026-10-08. Investigating found a
clean, 100% cutover at `tip_date = 2026-08-31` (0/6 NULL every day before,
6/6 every day since, with no exceptions across 46 days) -- a template
change, not an intermittent parsing bug. Pulled a real 2026-08-31 email
(`--all-emails`, read-only against the mailbox) and found three changes,
not one:
- **Full cards:** Hold Period moved out of its own `20px` labeled pair
  entirely, into the Win Probability caption text ("Win Probability ·
  1-6d hold").
- **Full cards:** Exp. Reward/Exp. Risk moved from that same `20px` pair
  into a new `18px` 4-column strip (Exp. Reward / Exp. Risk / Exp. Return
  / Trade R:R) -- still present and parseable, just at the font-size the
  parser already used for Entry Zone/Target/Stop Loss, not the one it was
  looking for. This one was invisible until now: nothing had surfaced it
  as a NULL field anyone was checking for.
- **Compact cards:** the reward/risk dollar breakdown is gone from the
  newsletter *entirely*, replaced by a single net "Exp. Return" figure
  and an R:R ratio (not captured -- not asked for). Confirmed this isn't
  recoverable by recomputing from entry/target/stop: a worked pre-change
  example's printed reward/risk didn't match any simple arithmetic
  difference of entry/target/stop, confirming these were the newsletter's
  own probability-weighted model output, now simply not printed anymore
  for compact cards.
- Compact cards' `holding_period` was unaffected throughout (always
  derived from a plain "N-Md" fragment wherever it sits in the card).

**Decision:**
1. Full-card Hold Period: added a fallback text scan (`r'(\d+)-(\d+)d\s*
   hold'`) used only when the original labeled-pair extraction finds
   nothing -- keeps parsing pre-2026-08-31 archived emails identically.
2. Full-card Exp. Reward/Exp. Risk: the existing `20px` label-matching
   loop now also checks `18px` paragraphs. Checking both sizes (rather
   than switching outright) keeps old archived emails working the same
   way with no format-detection branch needed.
3. Added `expected_return` as a new column (`tip_details`, migrated via
   `ALTER TABLE ADD COLUMN` for an existing table -- same pattern as
   `local_time`'s migration in `eodhd_io.py`) -- the newsletter still
   prints this net figure for *both* card types post-2026-08-31, so it's
   captured going forward even though it didn't exist before. Sign is
   kept (unlike `expected_risk`, always positive by convention) since a
   net expectancy can legitimately be negative. The newsletter omits the
   sign character entirely when the figure rounds to exactly $0.00 ("$0.00
   exp. return", no leading `+`) -- found by re-parsing the whole archive
   and getting a non-zero NULL count on several post-cutover dates; the
   regex's sign group is optional to handle this.
4. Compact-card `expected_reward`/`expected_risk` are left NULL from
   2026-08-31 onward, by design -- not a bug, the newsletter stopped
   providing the data. `doc/LIMITATIONS.md` updated to document this
   alongside the existing compact-card score-estimation caveat.

**Verification:** re-parsed the entire 258-email archive (read-only
re-download via `--all-emails`, not the production db) after the fix --
zero NULL `holding_period`/`expected_reward` for any full-card tip across
every date, zero NULL `expected_return` for any tip (full or compact)
from 2026-08-31 onward, and the pre-2026-08-31 archive's values are
byte-identical to before this change (same `expected_reward`/
`expected_risk`/`holding_period` values, `expected_return` correctly NaN
throughout since the newsletter didn't show it yet).

**Not done:** `Trade R:R` (shown on both card types alongside Exp. Return)
isn't captured -- wasn't asked for, and unlike Exp. Return it duplicates
information already derivable from `entry_zone_low`/`target`/`stop`-style
fields plus the already-separate `risk_reward_score` quality metric.
Revisit if a future need for the newsletter's own literal ratio arises.

---

## Additional data sources

### Next Day Movers: fetch and wrangle here, analyse elsewhere (2026-10-18, proposed)
**Status:** agreed direction, nothing built yet. Ian may start in about a
month.

**Context:** Ian is considering evaluating alphanume's "Next Day Movers"
dataset (https://www.alphanume.com/guides/next-day-movers-guide): first
"buy at open, sell at close" on each day's picks, then an opening range
breakout (ORB) on the same stocks, both on 5m bars. Per the guide, picks are
published at 3:30 PM ET for the *next* session through a REST API
(`api.alphanume.com/v1/next-day-movers`, API key). Each record is `date`,
`ticker`, and the realised `return`/`absolute_move` (NULL until the next
session closes). The universe is liquid, optionable US equities. The signal
is non-directional: it predicts the size of the move, not its direction.
History is described as point-in-time and never revised. Picks per day and
how far back the history goes aren't stated.

The question was whether to set up a separate project (and Claude session)
to download and test this, or to do all fetching and wrangling in this
project and hand data to separate analysis projects.

**Decision:** consolidate fetching and wrangling here. Strategy testing
goes to separate analysis projects, which work from dated, read-only copies
of the db plus a schema doc (the same pattern as `doc/OUTCOMES_SCHEMA.md`).
- The picks get their own table (working name `ndm_picks`), alongside
  `tip_details`.
- Their prices go into the existing `daily`/`intraday_5m` tables, so a
  ticker that both sources pick is fetched once.
- The nightly checks (`_log_unresolved_tips()`, `_log_stale_tickers()`,
  `_log_dead_intraday()`) are extended to the new source.
- Strategy simulation (buy-open/sell-close, ORB) is *not* built here.
  `outcomes` lives in this project only because it's tied to the
  newsletter's own entry zone, target and stop. Strategies that are meant
  to be iterated on belong in the analysis project. Without this line this
  project slowly becomes the analysis project too.

**Why consolidate:**
- **The EODHD learning curve is already paid for.** A new project would
  meet again, one at a time:
  - renamed tickers that EODHD silently stops serving (17 aliases so far;
    the 5m feed goes empty before daily);
  - bars with no volume;
  - tickers EODHD has no intraday data for;
  - unreliable 5m volume (`doc/LIMITATIONS.md` §7);
  - windows that were never fully fetched;
  - the remote-overwrite race `safe_push()` guards against.
- **One EODHD key means one daily quota** (100,000 calls; intraday
  requests cost 5 each). Two projects
  fetching on their own schedules would compete for it with neither aware
  of the other; one scheduler can share it out, e.g. between the tips and
  the movers backfills.
- **One writer to `sda.db`.** The sync model assumes a single writer
  (`ops/lib_rclone_sync.sh`). A second project writing the same file would
  bring back the race described in "Manual recovery incident" above.
- **Shared price data.** Movers are liquid, optionable names, and the
  newsletter often tips the same ones (TSLA, NVDA, PLTR, MU are already in
  `intraday_5m`). A fix such as an alias benefits both sources.
- **Cleaner analysis projects.** They only ever see a read-only copy and a
  schema doc, never the fetching mess.

**Costs and risks accepted:**
- **Size and sync time.** `sda.db` is 991 MB (2026-10-18), and every run
  pulls and pushes the whole file (Sunday 2026-10-18's pull took about 16
  minutes); the weekly snapshots copy it too. Movers add 5m bars for every
  pick every trading day. If size or sync time becomes a problem, move
  `intraday_5m` into its own db file and `ATTACH` it, which is mostly
  invisible to queries. Deferred until needed.
- **Bigger blast radius.** A bug in movers ingestion that writes bad rows
  into the shared `daily`/`intraday_5m` tables (`INSERT OR REPLACE`) would
  also damage the tips data, and the reverse. The weekly snapshots and the
  nightly checks reduce the risk, but don't remove it.
- **Different window shape.** `tips()` assumes a tip day at day 0 with
  `n1`/`n2` trading days either side. Movers mainly need the *next*
  session's 5m bars, plus a short history before it (e.g. for an opening
  range or ATR). `tips()`'s parameters may cover it, but the anchor date
  (pick date vs. trade date) needs designing, not just reusing.
- **New ingestion code.** A REST API rather than IMAP email, with its own
  failures: auth, rate limits, the realised `return` filled in a day late.
- **More context for each session.** The movers source gets its own doc
  rather than growing the existing ones further.

**Alternatives considered:**
- **Separate project with its own fetching and db:** repeats the learning
  curve, splits the EODHD quota between uncoordinated schedulers, and
  duplicates overlapping price data. Rejected.
- **Shared library code, separate db per source:** reuses the code, but
  still duplicates price data, still needs one scheduler for the quota, and
  every fix (aliases especially) has to be applied twice. Rejected for now.
  Splitting off only `intraday_5m` (above) is the version of this worth
  keeping open.

**MCP server:** alphanume also offers a hosted MCP server
(`https://mcp.alphanume.com/mcp` with OAuth; `/key/mcp` with an `X-API-Key`
header for clients without a browser). It's useful in analysis sessions for
exploring: checking a schema, looking at other datasets, one-off questions.
It isn't a stored source: a query returns whatever the API serves today, so
a backtest built on it can't be rerun against the same data, and the
picks still have to be joined to EODHD's 5m bars, which alphanume doesn't
supply. The picks a backtest uses come from `ndm_picks`, ingested here.

**Access and cost (checked 2026-10-18; re-check before subscribing):**
- No free tier or trial. Pro is $349/month or $1,999/year; Enterprise is
  custom. REST and MCP access both need Pro or Enterprise. (A Medium post
  by alphanume's founder describes a free tier with a rolling 30-day delayed
  window; it has since been withdrawn.)
- Pro rate limit is 600 requests/minute, shared between REST and MCP; HTTP
  429 when exceeded.
- Most recent date's `return`/`absolute_move` are NULL until the next
  session closes, then filled in automatically.

**Build first, then subscribe for a short period.** With no free way to
scope the data, and Pro opening the full history, the ingestion and the
`ndm_picks` table should be built and tested (against the sample response
in the guide) *before* paying. Then, within one paid month:
- pull the full history;
- also capture each day's picks live, as published at 3:30 PM ET;
- compare the live captures with the history pulled for those dates,
  which tests the "never revised" claim before a backtest relies on it;
- fetch the EODHD 5m windows for the picks.
That check is a data-side job, so it belongs here. Whether to keep
subscribing is then an analysis-project decision.

**Still unknown (the docs don't say):**
- picks per day, and how far back the history goes (these set the EODHD
  call budget and the db growth rate);
- whether the endpoint paginates, and how.

### Analysis runs on the Mac; extracts go through OneDrive (2026-10-28)
**Problem:** mars has 961 MB of RAM and one CPU. This session alone uses
about 390 MB; one analysis Claude session next to it already runs in swap,
two get background jobs killed (the IG parse was, on 2026-10-28), and three
would put the scheduled jobs at risk. Disk was a lesser limit once old
scratch copies were cleared (12 GB free).

**Decision (Ian):** mars stays the wrangler (this repo, the timers, all
fetching, `sda.db`, `alphanume.db`, building extracts); the analysis repos
and their sessions run on the Mac. Each extract is built on mars one at a
time, checked, uploaded to `onedrive:Data/StockDataAnalytics/extracts/<repo>/`
and deleted locally; the Mac copies it out of its OneDrive folder into the
repo's `data/` before opening it. Proposals still arrive by git: pull the
analysis repo on mars and read it. The plan and steps are in
`~/repos/analysis/analysis-common/project/move-to-mac.md`.
(Superseded 2026-12-08 for the wrangler: eodhd2 now runs on venus, see
"eodhd2 moves to venus". Extracts still go through OneDrive.)

### Extracts are built from a named, kept snapshot (2026-11-19)
**Problem:** the sda project asked which copy of `sda.db` its 2026-10-30
extract came from. `extract_info` didn't say. The answer, from this
session's log: a scratch pull of the live db at 2026-10-30 20:23 UTC,
deleted after the build. That copy was the state pushed by that morning's
weekday run (05:09 EDT). No copy of that exact file exists now; the
nearest is the Saturday snapshot `sda.2026-10-31.db`, taken one run later.

**Decisions (Ian and sda):**
- **Every builder records its sources** (`scripts/extract_source.py`,
  used by `build_sda_extract.py`, `build_jml_extract.py` and
  `build_qgmi_extract.py`). For each input db, `extract_info` gets
  `<key>_path`, `_bytes`, `_mtime`, `_sha1` (hashed before the build
  reads it), `_wal_bytes` if a WAL file holds data, and `_origin` from
  `--<db>-origin`.
- **Future extracts are built from a dated snapshot, not the live db.**
  This matters most for sda's hold-out extract. Steps:
  1. Take a server-side copy on the remote under a name the 28-day prune
     never matches, e.g.
     `rclone copyto onedrive:Data/StockDataAnalytics/mars/sda.db
     onedrive:Data/StockDataAnalytics/mars/sda.<date>.extract-<repo>.db`.
  2. Pull that copy, and build with `--sda-db-origin` naming it.
  3. The same goes for any local input that's still being written
     (`alphanume.db`, `jml.db`, `universe.db`): build from a dated copy
     uploaded beside it, not the file in use.

  The recorded sha1 then matches a file anyone can fetch again.
- **`sda.2026-10-31.db` is kept**, as the nearest named source of the
  delivered extract. It's copied to `sda.2026-10-31.keep.db`, which the
  prune doesn't match; the original rotates out as usual.
  (Deleted 2026-12-07, with `extracts/sda/` and
  `sda.2026-10-25.complete.db`, after the sda project was discontinued.)
- **The delivered extract isn't rebuilt.** sda keeps it read-only with
  its checksum, so its results can be rerun from that file.

### jml's stopped series researched; bad series rejected (2026-11-23)
**Problem:** jml's 2026-11-08 extract listed 22 stock-periods whose series
stop early (`series_gaps`), unresearched. jml asked for the research
(`jml/proposals/eodhd2-series-gaps.md`), and flagged RLOG as possibly two
companies. Ian had expected the takeover/rename research done for the
tips (`TICKER_ALIASES.md`) to cover this too; it hadn't, since jml.db is a
separate bulk pull.

**Decisions (Ian: a rebuilt extract, not an add-on):**
- **Research, not aliasing.** Each stop gets a `series_events` row from
  primary sources (`scripts/jml_series_events.csv`, loaded by
  `jml_screen.py events`): event, dates, cash per share, shares received
  and in what, CVR terms. The follow-on series (acquirers, 0941.HK and
  USD/HKD for CHL) go in `follow_on_daily`, from 45 days before the stop,
  so the extract's `event_checks` can set the last closes against the
  terms. Unlike `ticker_aliases`, nothing is spliced into the stock's own
  bars: jml decides how to carry a position across the event, and CVRs
  need a valuation choice anyway.
- **Bad series go through the existing rule.** RLOG is Rand Logistics to
  2018-01-04 ($0.15; delisted, then Chapter 11 with nothing for equity)
  and an unidentified security from 2018-01-05 ($9.35 to $23). A scan of
  every in-sample series for one-day `ac` moves of more than 3x either way
  also found RRD (two weeks at about 1% of the price, Dec 2015, and a
  change of basis either side) and CBD (a 3x jump on 2016-01-04 with no
  event). All three are pre-period defects, so they joined
  `REJECT_BY_HAND` and `validate` replaced them with the next stock in
  their band's in-sample order (KAI, LDL, GOL; checked the same way).
  Other big moves (AMC, PHUN, NNDM, ACRS...) were real and kept. The scan
  isn't yet part of the frozen method for the hold-out: jml's call.
- **Acquirers in cash deals aren't recorded:** the buyer doesn't affect
  the value, and naming it could name a hold-out stock.

**Found along the way:**
- **EXAS's first fetch stopped at 2025-11-19**, four months before its
  last trade (2026-03-20). Not an event: a refetch returned the rest.
  TAST and AVDL lack their final session in EODHD (still so on refetch).
- Every cash deal's last close is within 0.1% of the deal price, and
  every stock deal's within 0.8% of ratio x the acquirer's close; CHL's
  ADS against 5 Hong Kong shares differs by a few percent (different
  closing times during the delisting).
- jml's guesses were right except TAST (a cash takeover, but not by
  the buyer jml guessed) and AVDL (raised to $21.00 after a rival bid);
  PDCE's ratio is 0.4638 and ONDK's terms 0.092 ENVA + $0.12.
- **Sources are the target's own filings** (or, for a share deal, a
  named follow-on company's). Five first-draft links were the cash
  buyer's (a press release, and SEC paths under the buyer's CIK, one of
  them a hold-out stock); each was replaced by the target's closing 8-K,
  which states the same price. The filings themselves still name the
  buyer: "not recorded" keeps it out of the extract, it doesn't make it
  unknowable.

**Source:** built from `jml.2026-11-23b.db`, a copy of `~/data/jml.db`
uploaded to `onedrive:Data/StockDataAnalytics/mars/`, per "Extracts are
built from a named, kept snapshot".

### jml's 3x rule, written down for the hold-out (2026-11-25)
**Request (jml):** the one-day `ac` jump scan that found RLOG, RRD and CBD
(entry above) must be part of the frozen check, so the hold-out is cleaned
the same way as the in-sample (otherwise in-sample/hold-out differences
are partly data artefacts); and the period and outcome years should be
scanned too, flagging rather than replacing.

**Decision:** `scripts/jml_screen.py` now enforces it.
- `ac_jumps()` finds moves over `JUMP_FACTOR` (3x) either way between
  consecutive bars with volume.
- `pre_period_problem()` (so `validate`) refuses to pass a stock-period
  with a pre-period move that has no verdict, and replaces it if the
  verdict is `bad`. The checklist and kinds are in the module docstring
  and `JUMP_KINDS`; no event found counts as `bad`.
- Verdicts are data, not code: `scripts/jml_jump_verdicts.csv` for
  in-sample stocks; hold-out verdicts go in
  `~/data/jml_jump_verdicts_holdout.csv`, outside the repo, so no
  hold-out code is committed.
- `jumps` reports every move in the in-sample spans by segment (pre,
  period, outcome) with its verdict. Moves after the period start are
  only ever flags.

**In-sample result:** the current draw is unchanged (every pre-period
move is a sourced real event). One outcome-year flag: GPORQ 2020-03-13, a
bad close of 2.74 (6x the open, at the high; the next open is 0.70),
still served by EODHD. Also noted: ARDX's raw `cl` is 4x `ac` before
2021-07-20 with no split behind it; `ac` is right, and the screen (period
5, 2023) uses later bars, so nothing changes.

### Alphanume trial capture: raw responses first, parse later (2026-10-23)
**Context:** alphanume now offers a 3-day free trial with full Pro access
(see `DAProjects/Alphanume Trial Plan.md`). Nothing is reachable without a
key, history depths aren't published, and several endpoints' paging and
row caps aren't documented exactly.

**Decision:** `scripts/get_alphanume.py` stores every HTTP response body
unchanged in a separate `alphanume.db` (`windows` + `raw_responses`), and
parses nothing. Parsing into tables like `ndm_picks` happens after the
trial, from the stored bodies, with no time pressure; during the trial the
only goal is to capture each history once, plus live snapshots to compare
with it.
- **Resumable:** a request window is marked complete only once all its
  pages are stored, and a rerun skips completed windows.
- **Defensive about truncation:** paged endpoints follow `next_cursor`
  (each key sent back as `cursor_<key>`); a window from an unpaged endpoint
  returning 1,000+ rows is marked superseded and refetched as two halves,
  in case it was silently cut off.
- **Polite:** one request a second (the limit is 600 a minute and the
  terms forbid aggressive scraping), with backoff on 429/5xx.
- **Per-ticker datasets** (market cap, filing intensity, Wikipedia views)
  are pulled only for tickers already captured from the strategy datasets,
  rather than the whole market.

**Why not `sda.db` and the pull/`safe_push` sync:** `alphanume.db` lives on
mars's disk and is only copied to OneDrive after each run
(`ops/run_alphanume.sh`, a consistent snapshot via SQLite's backup API). A
history pull can run for hours while the live-capture timers also need to
write; with the pull/push model one of them would have its push refused.
WAL mode lets both write the same local file. Nothing else writes it, so
there's no remote copy to race against.

**Timers** (`eodhd-alphanume-*.timer`, New York time, trial days only):
Pre-Market Drop Risk 09:05 and 09:35, Risk Regime 10:15, Next-Day Movers
15:35 and 16:35, and from 2026-10-28 Dilution 23:15 and 08:00 (its rows
appear in a nightly batch at about 23:00 ET).

**Fields filled in after the event (Ian, 2026-10-28).** Some datasets
update a row after it's first published: Dilution's `became_effective`,
`effective_date` and `offering_withdrawn` fill in later (896 of 926 rows
have a `last_updated` after their filing date), and NDM's
`return`/`absolute_move` fill in after the trade day. When parsing for an
analysis repo:
- a field known only later carries an **available date** column (when it
  became known: e.g. `effective_date` for `became_effective`, the trade
  day's close for NDM's `return`), so the analysis can use it only from
  that date;
- a field whose available date can't be identified is **withheld** from
  the extract, not delivered with a caveat.

Which fields change is established by comparing live captures with later
ones (and with the history pull), not assumed.

### EODHD budget for the alphanume datasets (2026-10-23)
**Context:** how many EODHD calls, and how much storage, the alphanume
datasets need is only known once their history is pulled, so
`scripts/eodhd_budget.py` turns a pull into a fetch list and an estimate.
It reads `alphanume.db` and makes no price calls.

**Costs, checked against the account's usage counter (`/api/user`):** a
daily request costs 1 call whatever its date range, an intraday request 5
(5m and 1m alike). The limit is `dailyRateLimit` = 100,000 calls a day,
not the 1,200 earlier entries assumed. 1,200 is real but per minute: every
response carries `X-RateLimit-Limit: 1200`, and `X-RateLimit-Remaining`
drops by one per request (including `/api/user`, which `apiRequests`
doesn't count) and refills within a minute (checked 2026-10-23).

**Decisions in the estimate:**
- **Daily:** one request per ticker spanning all its events, so daily
  calls equal distinct tickers. Stored rows count only sessions inside the
  needed windows (trimmed, as `tips()` does).
- **Intraday:** two counts. One request per event day is what `tips()`
  does today; merging a ticker's event days into spans of at most 600 days
  (5m) or 120 days (1m) needs a new fetch path but costs far fewer calls.
  On synthetic data shaped like NDM (10 picks a day) plus Pre-Market Drop
  (20 a day) from 2019, that's 286k calls one per event against 38k merged.
- **NDM's `date` is taken as the pick date** and the trade day as the next
  session; before 5m starts (2020-10) the trade day comes from 1m,
  aggregated to 5m. Both to confirm against real responses.
- **Flagged, not solved:** daily sessions before 2006-06-30 (clipped by
  `csv2pandas_daily()`), 1m days before 2015 (coverage unchecked), tickers
  missing from EODHD's current and delisted symbol lists (alias research),
  and rows with no usable date (`DATE_FIELDS` is a guess per dataset).

**Storage finding:** Pre-Market Drop's 1m days dominate. A padded 1m day
from 04:00 to 20:00 is 960 rows against 79 for a 5m day, so on the
synthetic data above they come to about 4.7 GB of the 5.3 GB total.
Storing only the hours the strategy uses (e.g. 04:00-10:30), or putting
1m in its own db file, is a decision for when the real numbers are in.

### EODHD 1m bars aggregated to 5m vs. EODHD's own 5m bars (2026-10-24)
**Question (Ian):** before relying on 1m-aggregated-to-5m for NDM trade days
before 2020-10, does it agree with the 5m feed? Spot check on 13
ticker-days, 2020-11 to 2026-08, liquid (AAPL, SPY, NVDA, KO) to thin
(IESC, HOOZ), including GME 2021-01-27: raw 1m and 5m requests for the
same day, 1m bucketed by `floor(ts / 300) * 300` (a bar's timestamp is
its start; shifting the buckets a minute either way matches far worse).

**Found:**
- **Mostly the same:** most bars' OHLC match exactly; the rest usually
  differ by 3-10 bp. Volume matches within 0.1% outside the opening bar
  on 10 of the 13 days.
- **1m keeps bad prints that 5m filters out.** Where they differ, the 1m
  high is at or above the 5m high and the 1m low at or below the 5m low
  (two exceptions, both lows). Three days had a single 1m spike far
  outside the 5m bar: TSLA 2021-03-05 12:00 high 600.00 vs 571.27 (+5.0%),
  GME 2021-01-27 12:41 350.00 vs 336.56 (+4.0%), NVDA 2023-05-25 09:54
  385.46 vs 377.90 (+2.0%). The neighbouring minutes come nowhere near.
- **The 09:30 bar's volume is lower in 1m**, usually 0.5-0.9x of 5m's
  (GME 0.05x, HOOZ 0.37x), likely because 5m includes the opening
  auction. Opening prices still match.
- **Thin tickers disagree more:** IESC had 138 of 390 regular-hours
  minutes, 23 of 59 bars differ (up to 54 bp), and 1m volume is 0.76x of
  5m's.
- **The 5m feed is regular hours only** (78-79 bars); 1m includes pre-
  and post-market, so Pre-Market Drop needs 1m regardless.

**Decision:** prefer 5m wherever it exists. Aggregated 1m is fine for
open-to-close returns (opens and closes match), but anything that
triggers on highs and lows (ORB, stops) needs a spike filter on the 1m
bars first, e.g. reject a 1m high or low that is more than some
percentage beyond its neighbouring minutes' range. Don't use 1m opening
volume for liquidity or slippage work. Nothing built yet; the filter
belongs wherever the 1m-to-5m aggregation gets written.

---

### Optionable stocks, captured daily: US and AU (2026-11-26)
**Problem:** Alphanume's Optionable Tickers history (monthly, 2019-01 to
2026-10-01) stops where the trial did, and Ian wanted an Australian
equivalent too. No free source serves history: OCC, Cboe and ASX publish
only the current list, and EODHD's options add-on (US only, about a year
of history, $29.99 a month) isn't on our subscription and has nothing for
the ASX. So the only way to have this history later is to capture it now.

**Decision (Ian):** `scripts/get_optionable.py`, daily on weekdays
(`eodhd-optionable.timer`, 18:30 New York), into its own
`~/data/optionable.db`, copied to OneDrive after each run like
`alphanume.db`. Sources:
- **US:** OCC's list of option underlyings, Cboe's symbol directory and
  Cboe's list of available weeklys;
- **AU:** ASX's derivatives master list (every listed option series);
- **EODHD's US and AU symbol lists** (2 calls), to classify each
  underlying on the same day.

Raw downloads are gzipped unchanged into `optionable_raw/<date>/` and
copied to OneDrive (`mars/optionable_raw/`), kept locally 14 days. Each
download is checked for its header and a minimum row count; a market's
rows are stored only if all its sources arrived, and a failed source
fails the run (so the alert fires).

**The US rule, matched to Alphanume:** an OCC underlying that EODHD types
as Common Stock on NYSE, NASDAQ or AMEX, and isn't an ADR by name
(ADR/ADS/depositary/NY registry). Alphanume's list has no ETFs, ADRs or
OTC names; OCC's has about 2,150 ETFs and 280 ADRs besides. Against
Alphanume's last snapshot (2026-10-01, 3,533 tickers), the first capture
(2026-11-26) keeps 3,532, 3,480 in both. The 53 and 52 either side are
about what Alphanume's own list changed over two months (08-03 to 10-01:
50 out, 37 in); most are renames, takeovers and new listings since 10-01,
and about 10 are ADRs Alphanume kept (AZN). `has_weeklies` comes from
Cboe's weeklys list (548 eligible, against Alphanume's 557). From 2026-11-30 it means on any of
Cboe's, OCC's or NYSE Arca's/American's weekly lists, and `weekly_member`
marks qgmi's universe (weeklies, listed common stock, ADRs kept, index
options out; see "Optionable history from archived Cboe lists").
`avg_days_between` isn't available for the US (it would need per-symbol
expiry data). OCC writes class shares without the dot (BRKB); they're
matched to EODHD's BRK-B.

**The AU rule:** an underlying with options over stock (`ProductType`
OS; LEPOs and XJO index options are kept in `au_underlyings` but not
eligible) that EODHD types as Common Stock. 114 eligible on 2026-11-27,
plus 4 ETFs (STW, IVV, NDQ, GOLD) kept but not eligible, as in the US.
`has_weeklies` (24: the banks, big miners, CSL, WES, WOW...) and
`avg_days_between` come straight from the listed expiries. An adjusted
class after a corporate action (GMDN beside GMD, seen 2026-11-25) maps to
its stock and isn't counted twice. ASX's file is dated for the next
business day (generated 14:55 AEST); that date is `captures.as_of`.

**Caveats for analysis:**
- The two sources are spliced at 2026-10-01 / 2026-11-26: Alphanume
  monthly before, ours daily after, with a gap between, and our rule is
  an approximation of Alphanume's (about 1-2% of names differ by
  definition). Extracts keep the source visible.
- AU has no history before 2026-11-26. Today's list used as a stand-in
  for earlier years misses stocks that lost their options before today
  (survivorship).
- Only about 120 AU names: the top 100 or so and a few liquid mid-caps.

### Optionable history from archived Cboe lists, for qgmi (2026-11-29)
**Request (qgmi, `proposals/eodhd2-ot-replica.md`):** test whether the
optionable replica can stand in for Alphanume's Optionable Tickers in
live use, by running it over the 70 in-sample months (2019-01 to
2024-10). Its universe is the weekly-options stocks only.

**Problem:** the daily capture starts 2026-11-26, and OCC, Cboe and ASX
serve no history. Today's list applied to past dates would miss stocks
that lost their weeklies or delisted, which flatters the test.

**Found:** the Wayback Machine holds 68 full copies of Cboe's own weeklys
list, 2018-06 to 2024-09:
- the "available weeklys" page (2018-2020, with its own "As Of" date);
- its JSON (2021) and CSV download (2022-2024);
- Cboe's symbol directory of weeklys (2021-2024, HTML and CSV).

OCC's list isn't archived before 2024-11, but every weekly-options stock
is optionable, so the weeklys lists are enough for this universe.

**Decision (Ian):** per rebalance date, use the newest list dated before
it, and report its age (`scripts/build_qgmi_otreplica.py`; median 31
days, worst 190).
- **Membership:** the daily capture's US rule. Common stock by EODHD's
  current and delisted lists, so stocks delisted since are kept; not an
  ADR by name; not an index option.
- **No exchange filter:** EODHD's exchange is today's.
- **Reused symbols** (EODHD's FB is another security now): the list's
  own name decides.
- **Names across lists:** ADR and index names count across lists only
  for the same issuer (first word of the name).

**Result:** Jaccard with OT's weeklies is 0.91 median, 0.97 after the
$50m filter (0.935 and 0.984 on lists 31 days old or less).
- **Cboe's list misses some weeklies** listed only on other exchanges
  (ORCL, SO, DELL in 2018-12), which accounts for most of OT's extras.
- **Some ADRs get in:** those whose names never said ADR, on the
  2018-2020 page.

Delivered as `qgmi_otreplica_2026-11-29.db` with `doc/QGMI_OTREPLICA.md`.

**Follow-up (2026-11-30): other exchanges' weeklies, ADRs kept.** qgmi's
test passed on returns (correlation 0.983, growth and drawdown within
noise) but failed on stock matching: the same top 5 in 63% of months
against 80% needed. All 31 missing top-5 stock-dates were OT stocks
missing from the replica, never a ranking difference.
- **Sources added:** OCC's weekly options summary (every exchange, with
  each symbol's effective date; archived 2021-06 to 2024-09) and NYSE
  Arca's and NYSE American's short-term options pages (2019-2024). No
  archived list was found for Nasdaq's exchanges, MIAX or BOX.
- **Union of lists, any family:** qgmi's spec, each family's newest list
  of any age, lowered overlap (0.81): old lists keep stocks that lost
  their weeklies.
- **Decision (Ian):**
  - a family's list counts while at most 120 days old (the freshest
    always counts);
  - stocks whose weeklies began before the date by a later OCC list's
    effective date (captured before the hold-out) are added and flagged
    `via_effective`. These stand in for archive gaps, which live use
    doesn't have.
- **ADRs are kept** (qgmi's request; OT itself keeps only IEP, MT and
  PSNY).
- **Result:** all 31 are members (11 via NYSE lists, 3 MT, 17 via effective
  dates). Overlap 0.877, or 0.923 after $50m; without ADRs 0.933 and
  0.985, the closest yet.
- **Daily capture:** `get_optionable.py` now captures the three new lists
  too. `has_weeklies` is "on any list"; `weekly_member` (view
  `weekly_members`) is qgmi's universe.

Delivered as `qgmi_otreplica_2026-11-30.db`, replacing the 2026-11-29 one.

### Reused symbols: EODHD's `_old` series (2026-12-01)
**Problem:** EODHD gives a symbol to its current holder and moves an
earlier holder's history to `<symbol>_old`, `_old1`, `_old2`... A fetch
by plain symbol for a past date gets the current holder's bars, or none.
The ndm build found it when NDM's returns didn't match (SPWR, PARA,
WOLF). `universe.db` (qgmi's in-sample bars) was fetched that way.
Ian: scan it and reply to qgmi.

**Found:** 719 universe symbols have `_old` series. Where one trades on
an in-sample date and the extract's bar is missing or another security,
178 codes are affected, including FB (no bars 2019-01 to 2022-06), GOLD
(another company's bars throughout), B, BBBY, AMTD, LB, PARA, SPWR, WOLF
and, in the replica, AZN.

**Decision:** an add-on (`scripts/build_qgmi_reuse.py`,
`qgmi_reuse_2026-12-01.db`, `doc/QGMI_REUSE.md`) rather than rebuilding
qgmi's delivered extracts, which qgmi keeps read-only with their
checksums.
- **Segments:** a segment of an `_old` series is used only if it is the
  stock on an in-sample date where the extract is wrong.
  - Segments break at more than 10 sessions without volume, and at a
    shell-to-listing jump (more than 10x up from under $1).
  - Without that, pre-listing shells (WISH, GB, LDI) would put junk into
    the 12-month lookback, and old series with long gaps (CNR, OSG)
    would overwrite right bars.
- **Evidence:** Alphanume's implied price, on every fixed date with a
  market cap at most 10 days old. The `_old` close fits on all 1,973 such
  dates; the extract's alone on none. The build stops if that ever turns
  round.
- **Two `_old` series on the same days** (VIA, ATC and 3 more) are listed
  as ambiguous, not guessed.
- **One-day moves over 2x** inside the spans are listed, not changed.

**Not covered:** reuse where the old holder was renamed (its history is
under its new symbol, with no `_old` series), which needs alias research
ticker by ticker. `get_universe_daily.py` itself isn't changed. Any
future bulk fetch of historical tickers (qgmi's hold-out, small caps)
should check `_old` series the same way.

---

### qgmi's hold-out extract (2026-12-03)
**Request (qgmi, `proposals/eodhd2-holdout.md`):** after Ian froze the
strategy (tag `qgmi-frozen`), the months the in-sample extract left out:
picks, snapshots, bars, market caps, IG and the replica, in one file
(`scripts/build_qgmi_holdout.py`, `qgmi_holdout_2026-12-03.db`,
`doc/QGMI_HOLDOUT.md`).

**Decisions:**
- **The reused-symbol fix is applied and marked (Ian, 2026-12-02).**
  `daily.reuse_fix` marks the `_old` bars, and `daily_replaced` holds the
  plain bars they replaced. qgmi records in its plan, before running,
  which of the two runs is the test.
- **Hold-out-only aliases live outside the repo**
  (`~/data/qgmi_holdout_aliases.csv`, read by `bars --holdout-aliases`),
  like jml's hold-out verdicts, so no hold-out code is committed. They
  cover renamed stocks whose whole history EODHD has moved to the new
  symbol, so the old symbol serves a 404, another security, or a broken
  series. Their `effective_date` is the fetch start, and `reason` gives
  the real date and the company's 8-K. `sda.db` isn't touched.
- **No `_old` fix for a code aliased from its window's start.** Its bars
  all come from the successor, which holds the company's history. One
  `_old` series ran unbroken from the company's own prices into another
  security's (100x), and the implied-price check stopped the build on it.
- **The replica reads the in-sample archive's names too** (`names` step,
  table `prior_names`). Recent lists give some index options as a bare
  symbol, and one matched a delisted stock's symbol in EODHD's list.

**Not changed:** the reuse rule's segment breaks (gaps, and shell jumps
from under $1). A large jump between two real prices still doesn't break
a segment. Here the alias made that moot, and the implied-price check is
the backstop.

---

### Tips pipeline retired; sda.db becomes refdata.db (2026-12-07)
**Decision (Ian):** the sda analysis project is discontinued (no profit
potential), and with it the tips pipeline: the Saturday `all-price` run
(tip emails, daily and 5m prices, `outcomes`, the nightly checks). Ian
removed its timer. `ticker_aliases` and the IG history are
used by every project's extracts and stay.

**What changed:**
- **The db is cut down and renamed.** `daily`, `intraday_5m`,
  `tip_details`, `tip_exchange`, `outcomes` and `intraday_unavailable`
  were dropped and the rest vacuumed into `refdata.db` (490 MB, from
  2.2 GB; `intraday_5m` alone was about 1.6 GB with its index). Before
  and after, `ticker_aliases`, `ig_margins` and `ig_margins_resolved`
  hash identically. `RCLONE_REMOTE` in `ops/daily-update.env` now names
  `mars/refdata.db`.
- **Old copies deleted (Ian):** the final full `sda.db` (briefly kept as
  `sda.2026-12-07.keep.db`), the weekly `sda.<date>.db` snapshots,
  `sda.2026-10-25.complete.db`, `sda.2026-10-31.keep.db` and
  `extracts/sda/`. The only full copies left are the dated source copies
  of delivered qgmi and ndm extracts (`sda.<date>.extract-*.db`).
- **The weekly snapshot moves to the IG run.** `snapshot_and_prune()` is
  now in `ops/lib_rclone_sync.sh`, and `run_ig_margins.sh` calls it on
  Saturdays, whether or not IG's file was new (so a week without a new
  file still gets one). Snapshots are `refdata.<date>.db`.
- **Builders take `--refdata-db`** (was `--sda-db`), and record it in
  `extract_info` as `refdata_db_*`. Delivered extracts keep their
  `sda_db_*` keys.
- **Kept, not run:** `daily_update.py`, `run_daily_update.sh`,
  `update_outcomes()` and the tips code, and `build_sda_extract.py`
  (which still expects the old tables). Re-enabling the pipeline would
  need the tables back, from the newest `sda.<date>.extract-*.db` (tips
  and prices to 2026-12-02), refetching after that.

**Effect on the venus move:** eodhd2 on venus has no scheduled jobs, and
the IG split planned in `doc/MIGRATION_TO_VENUS.md` isn't needed. The IG
job (mars) and alias research (by hand) are `refdata.db`'s two writers,
never at once, both through `safe_push()`.

---

### eodhd2 moves to venus (2026-12-08)
**Why:** mars (961 MB RAM, one CPU) couldn't run extract builds, bulk
fetches and Claude sessions side by side (see "Analysis runs on the
Mac"). The plan is `doc/MIGRATION_TO_VENUS.md`.

**Where things run now:**
- **venus** (Mac, account `eodhd`): this repo, the work dbs in `~/data`
  (mode 700, so hold-out material stays out of the analysis account's
  reach), extract builds, bulk fetches, alias research. Nothing
  scheduled: a missed run here can always be caught up.
- **mars, copytrade:** the IG job (`copytrade-ig-margins.timer`, from
  2026-12-07; see `doc/HANDOVER_IG_TO_COPYTRADE.md`), including the
  Saturday `refdata.db` snapshot.
- **mars, eodhd2's old checkout:** the optionable capture, the
  disk-space alert and the failure alerts, until the optionable job is
  handed to copytrade as well. The checkout stays until then.

**Checks before calling it done:**
- **rclone** with venus's own OneDrive login (not mars's `rclone.conf`).
  A test pull of `refdata.db` passed `quick_check`.
- **`ops/lib_rclone_sync.sh` on macOS** (bash 3.2, BSD tools): it uses
  nothing GNU-only. Against a local fake remote: first-ever run, good
  pull, good push, junk remote, junk local, remote moved since pull,
  leftover recovered, leftover without a ModTime record, and the
  snapshot prune (28-day boundary kept, `*.keep.db` and odd names left
  alone) all behaved as on mars. The other `ops/` scripts are
  systemd/GNU and stay mars-only.
- **Data:** mars's `~/data` (20 files, 4.97 GB, not `optionable*` or
  `alerts/`) copied with `rsync -c`. sha1 matches on both ends, and
  every db passes `quick_check`. `rsync -a` carried mars's 775/664
  modes over, so permissions were re-tightened afterwards: do the same
  after any copy into `~/data`. There was no
  `jml_jump_verdicts_holdout.csv` to copy (jml's hold-out isn't scanned
  yet).
- **Dry run:** `build_qgmi_extract.py` on venus, from the copied
  `alphanume.db`/`universe.db` and the pulled `refdata.db`, reproduced
  the delivered `qgmi_insample_2026-10-29.db` table for table. The only
  difference is the newer `extract_info` source keys. 11 minutes, 250 MB.

**Open:**
- **GitLab:** the analysis repos (`gitlab.com:ian_mac/<repo>`) can't be
  cloned on venus yet, because this account's key isn't on GitLab.
  Until it is, proposals are read and replies committed through mars's
  clones.
- **mars's `~/data` copies** are left in place for now. Ian decides when
  to free them.

### Sharing the EODHD key with copytrade (2026-12-09)
**Why:** from 2026-12-08 copytrade fetches qgmi's live data from EODHD
itself, on the same key (Ian: nothing on the live path may depend on
venus). eodhd2's bulk fetches must never starve it, and Ian wanted an
automated channel rather than people passing numbers on.

**The contract** is copytrade's (`doc/EODHD_USAGE.md` in copytrade's repo).
copytrade publishes its needs daily at 18:00 New York to
`onedrive:Data/StockDataAnalytics/mars/copytrade/eodhd_usage.json`:
a daily reserve (twice its busiest day, at least 20,000), its
per-minute cap (300), and its fetch windows (New York time).

**eodhd2's side:** `src/eodhd_share.py`. Every eodhd2 call to eodhd.com
goes through `eodhd_share.get()`: `eodhd_io._fetch_with_retry()` and
the scripts' own fetchers (`build_qgmi_reuse`/`_holdout`/`_otreplica`,
`jml_screen`, `eodhd_budget`). Before each call it:
1. reads the contract (hourly, via rclone). If the file is missing,
   unreadable or more than 2 days old, it uses the defaults (reserve
   20,000; copytrade at 300 a minute; no fetching 18:00-21:00 New York
   on the first 3 weekdays of each month), and logs that;
2. waits while inside a window or within 15 minutes before one;
3. reads `/api/user` (free) every 200 calls, and stops with
   `ReserveReached` if the calls left today (UTC), less 200 intraday
   calls' worth, would be below the reserve;
4. keeps its own rate below 1,200 less copytrade's cap.

**Decisions:**
- **Every call, not only "large" fetches.** The contract asks this only
  for fetches of more than a few hundred calls. Guarding every call
  means nobody has to judge a job's size, and a small job costs one
  rclone read and one free `/api/user` call.
- **`ReserveReached` is a `BaseException`.** The fetchers log and skip a
  failed ticker (`except Exception`), so an ordinary exception would be
  swallowed once per remaining ticker. This stops the run instead. The
  fetchers resume where they stopped, so a rerun after 00:00 UTC picks
  up.
- **Waiting out a window covers fetches already running,** not only new
  ones: a fetch that runs into a window pauses until it ends.
- **Not covered:** `get_optionable.py` (mars, 2 calls a day, moving to
  copytrade) and `get_alphanume.py` (not EODHD). Any new EODHD fetcher
  must use `eodhd_share.get()`, `fetch_daily()`/`fetch_intraday()` or
  the `Database` class, not `requests` directly.

### orb's 5m extract: renames found by empty 5m responses (2026-12-09)
**Request (orb, `proposals/eodhd2-orb-5m.md`):** 5m bars for qgmi's ranks
1-40 and two matched baskets that orb chose from qgmi's in-sample
extract. Delivered as `orb_5m_2026-12-09.db` (`doc/ORB_EXTRACT.md`).

**Found:**
- **Renames show up in 5m first.** EODHD moves a renamed company's 5m
  history to the new symbol, but often keeps daily bars under the old
  one. So the plain symbol's daily bars matched orb's selection data
  while its 5m came back empty or patchy: SQ (XYZ), HFC (DINO), FISV
  (FISV_old), VIAC (PARA_old2), ANTM (ELV), GPS (GAP from the change).
  Each override was checked against the extract's daily closes. A
  future 5m fetch should treat an empty 5m response for a stock with
  daily bars as a rename to research.
- **A reused symbol in qgmi's selection data:** plain BBBY in 2020-21 is
  Overstock's series (EDGAR's CIK 1130713 later took the Bed Bath &
  Beyond name). qgmi's frozen in-sample ranking and orb's lists ranked
  it as BBBY. The bars delivered are Bed Bath & Beyond's (BBBY_old), and
  the 12 rows are flagged for orb to decide.
- **EDGAR by-name matching picks the wrong company** when the first word
  is shared (ABC to Ameris Bancorp, BK to BankUnited, COUP to Coupang),
  and ticker search can return a later holding company with no filings
  in the period (BLK, QDEL, XOM). Check that each mapped company filed
  periodic reports while the stock was in use.
- **EODHD rescaled ENVX's unadjusted daily prices** by 1.25 after
  2026-10-29. `ac` and the 5m bars are unchanged.

### IBKR shortstock files, captured daily (2026-12-28)
**Why (Ian):** he may later trade CFDs and short with IBKR instead of IG.
IBKR publishes, per country, each stock's shares available to borrow and
its borrow fee and rebate rates, plus each IBKR entity's stock margin
requirements, on a public FTP server (`ftp2.interactivebrokers.com`, user
`shortstock`, no password). Like IG, IBKR keeps no past versions, so
point-in-time history for testing an IBKR version of a strategy exists only
if it's captured now.

**Decision (Ian):** a daily capture, run from mars's eodhd2 checkout
(`ops/run_ibkr_shortstock.sh`, `eodhd-ibkr-shortstock.timer`, 09:00 New
York every day, with the usual failure alert), keeping:
- every `<country>.txt` shortstock file (18 on 2026-12-28; new ones are
  picked up from the listing), about 1 MB a day gzipped;
- IBKR Australia's margin file (`stockmargin_final_dtls.IB-AU.dat`, every
  market IBKR Australia's clients can trade, about 2.5 MB gzipped). The
  other seven entities' margin files (about 20 MB a day together) are left
  out.

**Raw first, parse later,** as for the alphanume trial: files are kept
unchanged and gzipped in `~/data/ibkr_shortstock/<New York date>/` with a
`manifest.tsv`, copied to `onedrive:.../mars/ibkr_shortstock/` and kept
locally 14 days. No db yet: parsing waits until there's a use.

**Format and checks (found 2026-12-28):**
- Pipe-separated, CRLF, a `#BOF|<date>|<time>` line (New York time) and a
  `#SYM|...` header, then data rows, then `#EOF|<rows>`. Shortstock
  columns: `SYM, CUR, NAME, CON` (IBKR's contract ID), `ISIN, REBATERATE,
  FEERATE, AVAILABLE, FIGI`. Some ISINs are masked (`XXXXXXX...`).
- IBKR's `<file>.md5` is the md5 of the file with LF endings; a binary
  download has CRLF. The capture compares after stripping CRs.
- A file is kept only if its md5 matches and its `#EOF` count equals its
  data rows; a mismatch is retried once (a file regenerated mid-download).
  `usa.txt` must have at least 5,000 rows (19,892 on 2026-12-28).
  `singapore.txt` is legitimately empty.
- Any file failing its checks fails the run after the others are kept, so
  the alert fires.

**Not decided:** whether short CFD availability and borrow at IBKR follow
the shortstock file exactly. IBKR's share CFD pages say short CFDs carry a
borrow charge set per stock from market borrow rates; check before relying
on it.

**IBKR's CFD list, weekly (Ian, 2026-12-28).** IBKR's CFD product page is
built by JavaScript from `POST /webrest/search/products-by-filters` on
`www.interactivebrokers.com.au` (JSON body: `domain` "au", `productType`
["CFD"], pages of 500; `domain` "com" returns other products). It gives every
CFD IBKR Australia offers: symbol, description, conid, underConid, currency,
`exchangeId` (US share CFDs are `IBUSCFD`). No field says whether a CFD is
open to new positions.
- `scripts/get_ibkr_cfd_list.py`, run by the same wrapper on Mondays (New
  York), or whenever none was taken in the last 7 days, into the day's
  folder as `cfd_list_au.json.gz`. It refuses a list with fewer than 8,000
  records or 4,000 US share CFDs, or a repeated conid.
- The first copy, taken by hand, is
  `onedrive:.../mars/ibkr_cfd/cfd_au_2026-12-28.json.gz`: 9,577 CFDs, 4,649
  US share CFDs. Every current S&P 500 member (502 lines) and Nasdaq-100
  member (101, Wikipedia's list of 2026-12-21) had one, matched by ticker and
  checked by name.
- **No history:** the Wayback Machine holds only scattered pages of IBKR's
  old CFD listing (at most 8 of about 70 pages of one 2024 snapshot).

### Index membership from Wikipedia, for sf1 (2026-12-28)
**Why:** sf1 (a new analysis project) wants S&P 500 and Nasdaq-100 membership
history as its list of stocks IBKR (and IG) cover. EODHD sells historical
components, but our plan is refused them (HTTP 403 on `GSPC.INDX`
fundamentals and on the S&P Global add-on). Ian: rebuild from Wikipedia for
now.

**Decision:** `scripts/build_index_membership.py` replays Wikipedia's dated
change tables backwards from today's lists, matching members by article
(redirects resolved), then by ticker, then by a short hand-checked rename
list. Every page's revision id is recorded, so a build can be repeated
exactly.
- **Checked against old revisions of Wikipedia's S&P 500 list:** within one
  company from 2011 on, once renames are allowed for. 2010 is off by about
  13 and earlier years by more, because the change table is sparse before
  2007. So the S&P 500 is called reliable from 2011-01-01.
- **The Nasdaq-100 can't be checked that way** (Wikipedia never kept a past
  member list); its table starts in 2007 and its counts are consistent.
- **Spans carry today's ticker, not the ticker at the time.** Mapping to the
  EODHD code in force at each date is left to sf1's extract.

See `doc/INDEX_MEMBERSHIP.md`.

### sf1's pool: EODHD volume is split-adjusted (2026-12-30)
**Request (sf1, `proposals/eodhd2-sf1.md`):** at each month end, the top
1,000 US common stocks by median daily dollar volume (`cl` x `vo`) over 60
trading days, from EODHD's whole universe, delisted included (Ian chose this
pool over the Wikipedia membership).

**Found:** EODHD's `cl` is as traded but `vo` is adjusted for every later
split (AAPL 2006-01-03: 807M, about 28x the shares traded). So `cl` x `vo`
overstates dollar volume before each split by its ratio, and `ac` x `vo`
understates it by each stock's own dividend factor. Dollar volume is
`cl` x `vo` divided by the product of later split ratios, from EODHD's
splits endpoint (one call a code, fetched to today since `vo` is adjusted
for splits after the in-sample end too).

**Decisions (told to sf1 as defaults):**
- **Every Common Stock in both lists, whatever its last exchange.** EODHD's
  exchange is the last one (Washington Mutual's NYSE history is under
  `WAMUQ`, OTC), so a filter on it would drop failures.
- **Per-ticker fetch** (51,225 calls, plus splits) rather than EODHD's bulk
  endpoint (100 calls a date, about 490,000 for 2006-2025).
- **Not available on our plan:** historical market cap and fundamentals
  (HTTP 403), and EODHD gives no delisting date or reason.

### sf1's pool and membership mapping (2026-12-31)
**Part 2 of sf1's request** (`sf1_insample_2026-12-31.db`, `doc/SF1_EXTRACT.md`).

**Found:**
- **EODHD types some non-stocks as Common Stock:** warrants, units, rights,
  and preferred or debt lines (WFC-WS, BAC-WS-A, LHC-UN, ISF-CL, SHA). Some
  carry the stock's own bars, so they ranked in the pool.
  - Rule: a ticker with a dash is kept only with a class letter A-H (BRK-B).
  - Names saying warrant, rights, units each, preferred (not as the first
    word: Preferred Apartment Communities) or when issued are out.
- **One series under several codes** after renames (CTL/LUMN; the old IAC
  under IAC, PPLI and MTCH): ranked once.
- **Wikipedia's article for a member can redirect to its acquirer** (Centex to
  PulteGroup, Rowan to Valaris). Another ticker of the same article can be a
  different share class (GOOGL's to GOOG).
  - So the span's own tickers come first.
  - Other codes fill only runs of more than 10 unmapped sessions, and must
    match the span's own names, not the article title.
  - Codes found by name alone must match the whole name ("Apple Inc." matched
    "Apple iSports" on the first word, and STT matched SPY's "State Street").
- **EODHD has thin or empty series for some large past members:** Allegheny
  Energy's volume is missing, Goodrich 2009-2012 has 81 bars, and Sara Lee,
  Marshall & Ilsley and Countrywide have none. These are listed (a `checks`
  row, `bar_gaps`), not patched.
- **`ig_margins_resolved` follows a merger alias** to the target's row
  (MasterBrand to American Woodmark's 2022 row). The extract keeps alias rows
  only for pure renames (ratio 1, no cash). The view itself is unchanged; any
  extract that uses it should do the same.

### sf1's pool: EODHD's volume isn't always split-adjusted (2027-01-02)
**Follow-up from sf1:** the delivered pool's top ranks were OTC penny stocks
with impossible dollar volumes (SONG at $36 quadrillion a day, AAPL 52nd in
April 2012). Dividing `vo` by every later split assumed EODHD adjusts volume
for all of them (true for AAPL and NVDA). For SONG it adjusts for none: its
2012 `vo` is shares as traded despite four later reverse splits with a
product of about 1e-13.

**Found:**
- **Reverse splits are often left unadjusted, even on large listed stocks:**
  E*TRADE's 1-for-10 (2010), Sun's 1-for-4 (2007) and Rite Aid's 1-for-20
  (2019) carry raw volume before the split. Dollar volume is continuous
  across each.
- **Forward splits are adjusted:** AAPL, NVDA and BRK-B in sample, and NFLX,
  BKNG, KLAC and NOW after 2025-06-30 (their 2025 `vo` is about the split
  ratio times what traded). LCID's and AMCR's reverse splits after 2025-06-30
  are adjusted too.
- **The step test** (`cl` x `vo` across the split: a level if raw, a step of
  1/ratio if adjusted) is noisy. Trading moves the 20-day median by tens of
  percent, and more at the events that come with splits: BRK-B's 50:1 with
  its S&P inclusion tests "raw" (0.43) though its volume is adjusted. It
  also tests Weatherford's 2019 bankruptcy exchange as "adjusted".
- **Some series are junk, whatever the splits:** prices at EODHD's
  1,000,000 cap, a Colombian stock in pesos (CELSIA), a dead company's code
  carrying another security's prices years later (Longs Drug 2015-2022,
  Vintage Petroleum 2018-2022). About 400 pool codes have a one-day close
  move of 10x or more that no recorded split explains. Some are real events
  (Macquarie's 2021 distribution, Chemtura's exit from bankruptcy) or splits
  EODHD didn't record.

**Decisions** (`split_volume` in the builder):
- forward splits always applied;
- reverse splits under 4:1 applied untested;
- larger reverse splits applied only if the step test says adjusted;
  untestable ones (after 2025-06-30, or too few bars) applied;
- a reverse split is dropped if applying it puts the code above the largest
  S&P 500 member's median dollar volume that month, unless the code is itself
  an index member then. Members are exempt because TSLA (Nasdaq-100 only)
  out-traded every S&P 500 member in 2020. A first version took the ceiling
  over both indexes instead, and junk series (SBER, Longs Drug) then passed in
  the months TSLA raised it;
- a code-month still above that ceiling is set aside from the pool
  (`pool_implausible`);
- `securities` flags `ac_capped` (bars at EODHD's 999999.9999) and
  `price_jumps` (unexplained 10x one-day moves). Whether to drop flagged
  codes is sf1's call, not a pool rule.

Only in-sample splits' verdicts go into the extract; later ones are applied
but not listed (hold-out dates).

### Cboe's files relayed from venus (2026-12-31)
**Request (copytrade, `proposals/cboe-relay-for-eodhd2.md`; Ian's option 3,
2026-12-30):** Cboe's website refuses mars with HTTP 403 since 2026-12-29
(data-centre addresses, it seems), which loses qgmi's universe the members
only Cboe lists (9 of 586 on 2026-12-28). venus, at home, gets 200 for both
files (checked 2026-12-31; the directory URL redirects, so redirects are
followed, as `requests` does on mars).

**Decision (Ian: install it):** `scripts/cboe_relay.py`, eodhd2's first
scheduled job on venus, a LaunchAgent for account `eodhd`.
- **Every 5 minutes, acting 18:15-18:34 New York** on weekdays until both
  copies are up: launchd's calendar times are venus's local time, and
  Melbourne and New York change daylight saving on different dates. The
  retries stop at 18:35, when mars reads the copies.
- **Checks are copytrade's** (header and its own row count); a file that fails
  isn't uploaded, since mars treats a missing file and a bad one alike. No
  alert here: mars reports a missing copy.
- **Path through `onedrive_paths`** (`cboe_relay`): `mars/cboe_relay` in the
  old layout, `capture/cboe_relay` in the new, and in the cutover's moves, so a
  copy written before Monday 4 January doesn't put files in `Data/Trading`
  before the move (which refuses a new root holding files).
- **Depends on venus being awake.** Its AC sleep setting was 1 minute, and a
  LaunchAgent doesn't wake the Mac, so venus must stay awake on AC
  (Ian set `pmset -c sleep 0` on 2026-12-31; it needs an admin password, so not from this account).

---

## v2.0 deferred features

These were discussed and explicitly deferred:

1. **Lazy fetch / automatic URL construction**: Database.to_pandas() currently
   auto-fetches missing data, but the v2.0 vision is for the database to be
   fully self-populating — given a code and a date range, it constructs the
   right EODHD URLs and fetches exactly what's missing. The timestamp column
   (UTC market open epoch) is designed to support this. The human wants to
   validate that timestamps produce correct download URLs before building this.

2. **tips() called as daily scheduled job**: The design supports this (INSERT
   OR REPLACE, idempotent), but the scheduler itself is not part of the
   library.

3. **Backtesting logic**: The pipeline feeds data into a backtesting workflow
   but no backtesting code exists yet. tips() and the OHLCV fetch are the
   data preparation layer.

---

## Open design questions

1. **Multiple emails for test_eodhd.py**: Currently the --eml option accepts
   one email. To run both April and June tests in one pytest invocation, the
   fixture would need to accept a list. Not yet implemented.

2. **Pre-2006 timestamp strategy**: If the human ever needs pre-2006 daily
   data (e.g. for long-horizon backtests), a fallback strategy for timestamp
   derivation is needed — either midnight UTC or some other convention.
   Currently the data is simply dropped.

3. **Non-US tips**: If StockDataAnalytics ever adds LSE or ASX tips, the
   ".US" hardcoding in tips_io.py needs to change. The email HTML would need
   to be inspected for exchange indicators.

4. **Half-day padding**: Currently no padded rows are generated for half-day
   sessions (e.g. July 3rd). If the EODHD data for that day is missing, there
   is no way to detect that it's a half-day and generate appropriate padded
   rows (since exchange_calendars doesn't model them). This is an accepted gap.

5. **is_padded flag**: No boolean column distinguishes padded from real rows.
   Users rely on vo == 0 as a proxy. This is fragile for instruments that
   genuinely trade at zero volume. A proper solution would be an `is_padded`
   boolean column, but this would require schema changes.
