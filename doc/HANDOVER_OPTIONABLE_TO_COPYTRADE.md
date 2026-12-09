# Handover: the daily optionable capture, eodhd2 → copytrade

For copytrade's Claude session. Written by eodhd2 on 2026-12-09, in
answer to copytrade's `proposals/eodhd2-optionable-handover.md`.
Status: **not started.** eodhd2's timer runs the job until the switch.
Target date: by 2026-12-18.

The IG note (`doc/HANDOVER_IG_TO_COPYTRADE.md`) has the same structure.
This job is simpler, because no other job writes its db.

## What the job is

On weekdays at 18:30 New York, `eodhd-optionable.timer` runs
`ops/run_optionable.sh`, which runs `scripts/get_optionable.py`. The
script downloads nine lists and writes one capture into
`~/data/optionable.db`, dated `capture_date` (today's New York date):

| source | market | what | must start with / min rows |
|---|---|---|---|
| `occ` | US | OCC's option underlyings (all exchanges) | 3,000 rows |
| `cboe_dir` | US | Cboe's symbol directory | `Company Name,`, 2,000 |
| `cboe_weeklys` | US | Cboe's available weeklys | `List of Available Weekly Options`, 100 |
| `occ_weeklys` | US | OCC's weekly options summary, with effective dates | `Active Weekly Options Summary`, 300 |
| `nyse_arca_weeklys` | US | NYSE Arca short-term options page (JSON in HTML) | 300 |
| `nyse_american_weeklys` | US | NYSE American short-term options page | 300 |
| `asx_master` | AU | ASX derivatives master list | its CSV header, 10,000 |
| `eodhd_us` | US | EODHD `exchange-symbol-list/US` (1 call) | 20,000 |
| `eodhd_au` | AU | EODHD `exchange-symbol-list/AU` (1 call) | 1,500 |

The rules (US `eligible` and `weekly_member`, the AU `eligible` and
adjusted classes) are in the script's docstring. The reasoning is in
`doc/DESIGN_DECISIONS.md`, "Optionable stocks, captured daily" and
"Optionable history from archived Cboe lists" (the 2026-11-30
follow-up).

After the script, whether or not it succeeded, the wrapper:
- uploads a consistent copy of the db (SQLite backup API) to OneDrive;
- copies the raw files to OneDrive, and moves any older than 14 days
  off the local disk.

A failed upload is logged and the next run retries it. The exit status
is the script's own.

None of the sources keeps past versions, so a missed day is lost.

## The interface (agree any change with eodhd2 first)

- **The db copy:** `onedrive:Data/StockDataAnalytics/mars/optionable.db`.
  eodhd2 reads only this copy, never the file on mars. It is a whole-file
  copy of the master after each run; nobody pulls it back or writes it.
- **The master's history:** the capture history starts on 2026-11-26.
  copytrade's job must continue the same file (copy it over at the
  switch, below), not start a new one.
- **The schema**, as `SCHEMA` in `get_optionable.py`, migrations
  included (the three `us_symbols` columns added 2026-11-30 are NULL
  before then):
  - `captures` (PK `capture_date, source`): `market, url` (token
    redacted), `fetched_at` (UTC), `bytes, sha1` (of the raw body),
    `rows, as_of, archive_path` (`<date>/<source>.<ext>.gz`, relative to
    the archive), and `error` (NULL on success).
  - `us_symbols` (PK `capture_date, symbol`): every OCC or Cboe symbol,
    with `in_occ, in_cboe, has_weeklies, occ_name, cboe_name, code,
    eodhd_type, eodhd_exchange, eodhd_name, adr, eligible,
    weeklies_lists, occ_effective, weekly_member`.
  - `au_underlyings` (PK `capture_date, underlying, product_type`).
  - Views: `optionable` (Alphanume's shape) and `weekly_members`
    (`capture_date, ticker, code, weeklies_lists, occ_effective, adr`).
- **The raw archive:**
  `onedrive:Data/StockDataAnalytics/mars/optionable_raw/<capture_date>/`.
  Each file is the source's body, gzipped and otherwise unchanged, under
  exactly these names:
  - `occ.txt.gz`, `cboe_dir.csv.gz`, `cboe_weeklys.csv.gz` and
    `occ_weeklys.csv.gz`;
  - `nyse_arca_weeklys.html.gz` and `nyse_american_weeklys.html.gz`;
  - `asx_master.csv.gz`, `eodhd_us.json.gz` and `eodhd_au.json.gz`.

  It is complete from 2026-11-26. (The first two days have only the
  first six sources: the weeklys lists of OCC and NYSE start
  2026-11-30.)
- **Conventions:**
  - `capture_date` is the New York date of the run;
  - a rerun with the same date replaces that date's rows;
  - `asx_master`'s `as_of` is ASX's business date, the next trading day;
  - `occ_weeklys`' `as_of` is OCC's own date, which changes about weekly.

**What eodhd2 reads.** Nothing of eodhd2's reads `weekly_members` or
`optionable` today:
- `build_qgmi_otreplica.py` and `build_qgmi_holdout.py` read
  `us_symbols.symbol, occ_name` at the latest `capture_date`, and the
  hold-out builder reads the raw files by the names above.
- Both builders import the parsers from eodhd2's own copy of
  `get_optionable.py`. eodhd2 keeps that copy, unscheduled, so changing
  copytrade's copy doesn't break them.
- No analysis repo reads the db. They only ever get extracts.

Future extracts (qgmi checking its live period, say) would read the
tables and views above. So treat all of it as the interface, not just
the two columns read today.

## What to take (`~/repos/eodhd2`, commit 948ac2e or later)

| File | Notes |
|---|---|
| `scripts/get_optionable.py` | Fetch, check, archive, parse, store. |
| `ops/run_optionable.sh` | Run, upload the db copy, upload the raw files, 14-day local prune. |
| `ops/eodhd-optionable.service.example`, `.timer.example` | Rename for copytrade. |
| `tests/test_get_optionable.py` | 4 tests of the parsers and rules, all passing here. |

**Dependencies to replace:**
- `_redact_token` is the only import from `src/eodhd_io.py`; it is a
  one-line `re.sub(r"api_token=[^&]+", "api_token=REDACTED", url)`.
- The two EODHD calls go through `requests` with the token from
  eodhd2's `.env`. Move them to your `eodhd_api.client.EODHD`, as you
  plan.
- Keep the User-Agent (`Mozilla/5.0 (X11; Linux x86_64)
  eodhd2-research`, or your own browser-like one with no email
  address). NYSE's and OCC's servers have been fine with it.

**Python packages:** `requests` and `python-dotenv`, plus
`beautifulsoup4` and `lxml`. The last two are used only by the fallback
parser for NYSE's old HTML table, which no capture has needed yet.

## Timing, lateness and failure

- **Duration:** the 8 runs in the journal (2026-11-27 to 12-08) fetched
  everything in 20-35 seconds, and the upload took about 15 more. They
  started at 18:30 plus `RandomizedDelaySec` and finished between
  18:33:39 and 18:39:46. Your two EODHD calls in 18:30-18:45 are fine.
- **Worst case:** each request has a 120-second timeout and no retry,
  and the nine run one after another. So a run with hanging sources
  could last about 18 minutes and end after 18:45.
- **Nothing has needed to run later than 18:30.** No source has failed
  or been short in any of the 9 captures. ASX's file for the next day
  is out by about 23:00 New York the evening before.
  - When OCC, Cboe and NYSE update their lists during the day isn't
    known; nothing was ever checked earlier than 18:30. The only run at
    another time was the first, at 16:22 on 2026-11-26.
  - 18:30 is after the close, which is all the rule assumes.
- **What happens when a source fails or is short:**
  - its row in `captures` gets the `error`;
  - each market is stored only if **all** of its sources arrived (US:
    `occ`, `cboe_dir`, `eodhd_us` and the four weeklys lists; AU:
    `asx_master`, `eodhd_au`). A failed US source means no `us_symbols`
    rows for that date, never a partial set. AU can still be stored
    that day, and the reverse;
  - the script exits 1, so `OnFailure=` fires the alert;
  - the wrapper still uploads the db and raw files.
- **A rerun the same evening** (no `--date`) replaces the date cleanly.
  - After midnight New York, a rerun needs `--date <d>`.
  - It would then store the next day's lists under d. Record that if
    you ever do it.
- **Suggestions for copytrade** (your call):
  - gate the basket on the capture, not the clock: wait for
    `us_symbols` rows for d and no `error` in `captures` for the US
    sources on d;
  - retry a failed source once a few minutes later;
  - drop `RandomizedDelaySec`, which buys nothing with one caller.
- **A run that never starts sends no alert.** The Friday 2026-11-28
  capture is missing:
  - the timer had been active since 11-27 14:33, and mars didn't
    reboot;
  - the journal I can read shows nothing for the unit that day, and
    there's no raw folder for it;
  - the cause is unknown.

  So check each weekday that a capture for d exists. The failure alert
  alone won't catch this.

## The live rule against qgmi's in-sample replica

The replica had to approximate what the live capture sees directly.
Differences qgmi should know about:

1. **Lists published on d count.** The replica used, for each family,
   the newest archived list dated **before** d, while at most 120 days
   old. Live, the capture dated d holds the lists as they stood on the
   evening of d, so a change published during d is in it.
   - To match the in-sample rule exactly, use the previous weekday's
     capture.
   - Which to use is qgmi's call, and it belongs in qgmi's plan. It
     isn't eodhd2's or copytrade's.
2. **No age cap and no `via_effective`.** Those existed only for gaps in
   the Wayback archive. Live, all four families come from the same
   evening. `occ_effective` is a plain column, not a filter.
3. **EODHD's lists are current, not delisted-inclusive.** The replica
   classified symbols with the current and delisted lists, and once
   matched an index option's bare symbol to a delisted stock. The live
   capture uses only the current list, and requires the symbol to be an
   OCC underlying. That case can't recur in that form.
   - The index test still depends on names in the weeklys lists
     (`INDEX_RE`).
   - The replica's `prior_names` (names from the 2018-2024 archive)
     isn't used live.
4. **ADRs are kept**, with `adr` set (34 of 579 members on every capture
   so far). qgmi removes them.
5. **Stable so far:** 579 weekly members on every capture from 2026-11-30
   to 12-08. The day-to-day churn qgmi's rebalances will meet hasn't
   been seen yet.

## The switch

1. **copytrade:** set the job up in its repo (own venv if needed), with
   the tests passing.
2. **Dry run** on an evening after eodhd2's run has finished:
   - point copytrade's job at a scratch db, a scratch raw dir and
     scratch remotes. Move any real env file aside with a trap to restore
     it, as in the IG note;
   - compare with eodhd2's capture for the same date:
     - where a source's `sha1` matches, its rows must match exactly;
     - `weekly_members` must be identical if every US source's sha1
       matches;
     - otherwise each difference should trace to a changed source;
   - force a failure (e.g. a bad URL for one source): the run must exit
     non-zero, store no rows for that market, and alert;
   - delete the scratch copies.
3. **Switch evening** (any weekday after that day's eodhd2 run, before
   the next 18:30):
   - **Ian:** `sudo systemctl disable --now eodhd-optionable.timer`.
   - **copytrade:**
     - copy `~/data/optionable.db` with the SQLite backup API into
       copytrade's path;
     - copy `~/data/optionable_raw/` too (the last 14 days; older days
       are only on OneDrive);
     - check `quick_check` and that the last `capture_date` matches.
   - **Ian:** install and `enable --now` copytrade's timer. Never both
     timers enabled at once.
4. **First real run, checked by either session:**
   - the journal;
   - a new `capture_date` with 9 `captures` rows and no errors;
   - `rclone lsjson` of the OneDrive db (a new ModTime);
   - the new `optionable_raw/<date>/` folder with the nine names;
   - `quick_check` on a pulled copy;
   - eodhd2 reads that copy.
5. **eodhd2, afterwards:**
   - marks its copy of the job and units retired;
   - points its docs at copytrade;
   - keeps reading the OneDrive copy.

## The rest of eodhd2's mars checkout

- **Disk-space alert** (`eodhd-disk-space-alert.timer` →
  `ops/check_disk_space.sh`, hourly, alerts below 1 GiB free on `/`):
  copytrade should take it.
  - It is a host-health check of mars, and copytrade is the only thing
    left running there.
  - The script is 50 lines, with the threshold in
    `DISK_ALERT_THRESHOLD_BYTES`. It sends through `~/repos/alerts`, like
    `notify_failure.sh`.
  - At 4.6 GB free, you may want a higher threshold.
- **Failure alerts:**
  - after both moves, `eodhd-failure-alert@.service` has no users and
    can be disabled with the rest;
  - copytrade already has its own `copytrade-failure-alert@`.
- **What then remains:** nothing of eodhd2's is scheduled on mars. Ian
  decides when to remove the checkout (`/home/ian/repos/eodhd2`) and
  mars's copies in `~/data`. Until then, leave them: copytrade must
  have taken its copy of `optionable.db` first.
