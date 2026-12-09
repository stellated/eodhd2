# Handover: the daily IG margins job, eodhd2 → copytrade

For copytrade's Claude session. Written by eodhd2 on 2026-12-07, at
Ian's request. Status: **switched 2026-12-07.** `copytrade-ig-margins.timer`
runs on mars and `eodhd-ig-margins.timer` is removed. eodhd2 checked the
first run (2026-12-07 21:04 EST): 8,155 rows for download 2026-12-07,
pushed through `safe_push`, `refdata.db` passes `quick_check`, and the
raw file is archived. Still to check: the first Saturday snapshot
(`mars/refdata.2026-12-12.db`). Step 7 is done in eodhd2's docs.

## What the job is

Each day at 21:00 New York the job downloads IG's tiered-margin
spreadsheet: borrow rate, shortable flag and position tiers for every
share CFD. It keeps the AU and US rows and adds them to `ig_margins` in
`refdata.db` as a new snapshot. It also archives the raw file (every
country).

IG keeps no past versions, so a missed day is lost for good. That's why
the job stays on mars, which is always on, under copytrade. Ian's
decision is in `doc/MIGRATION_TO_VENUS.md`.

Two kinds of run:
- **IG's file is a version already loaded** (IG generates it about
  23:00 UTC, so this is most re-runs): nothing is written, nothing is
  pushed, and the download is deleted.
- **A new version:** the rows are loaded, the db is pushed back, and
  the raw file is archived.

On Saturdays the job also takes the weekly snapshot of `refdata.db`,
whether or not IG's file was new.

## The shared file: `refdata.db`

`onedrive:Data/StockDataAnalytics/mars/refdata.db`, about 490 MB. It
holds:
- `ig_margins`: PK `(code, download_date)`, about 3.6M rows, snapshots
  from 2022-01-17 on, with gaps;
- `ig_margins_resolved`: a view that follows renames both ways through
  `ticker_aliases`;
- `ticker_aliases`: eodhd2's table of renamed, merged and cashed-out
  tickers.

**Two writers, never at once:**
- **copytrade:** the IG job, daily at 21:00 New York.
- **eodhd2:** new aliases now and then, by hand, outside the IG window.
  This will be from venus after eodhd2 moves there.

Both go through `lib_rclone_sync.sh`. `pull_db` records the remote's
ModTime, and `safe_push` refuses to push if the remote has moved since
the pull. So a collision means a refused push to redo, never lost work.
Keep that mechanism. Don't replace it with a plain `rclone copyto`.

**The interface** (agree any change with eodhd2 first; every extract
builder reads these):
- the path `mars/refdata.db`;
- `ig_margins`' schema and meaning (DDL in `get_ig_margins.py`);
- `ig_margins_resolved`'s definition;
- the raw archive `onedrive:Data/StockDataAnalytics/mars/tiered/`, named
  `tiered.<download_date>.xlsx`;
- the weekly snapshots `mars/refdata.<yyyy-mm-dd>.db`, kept 28 days.
  Only names of exactly that form are pruned. Other names, such as
  `*.keep.db` and `*.extract-*.db`, are never touched.

copytrade leaves `ticker_aliases` alone. The view reads it as it finds
it.

## What to take from eodhd2 (`~/repos/eodhd2`, commit `fadd3bd` or later)

| File | Notes |
|---|---|
| `scripts/get_ig_margins.py` | Download, parse, dedup (`already_loaded()`), load, view. |
| `ops/run_ig_margins.sh` | The wrapper: pull, run, push if new, archive, Saturday snapshot. |
| `ops/lib_rclone_sync.sh` | `pull_db`, `safe_push`, `recover_leftover_if_any`, `snapshot_and_prune`, and the size and SQLite-header checks. |
| `ops/notify_failure.sh` | SMS and email on failure, with the log tail, via `~/repos/alerts`. |
| `ops/eodhd-ig-margins.service.example`, `.timer.example` | Rename for copytrade, e.g. `copytrade-ig-margins.*`. |
| `ops/eodhd-failure-alert@.service.example` | Take your own copy (e.g. `copytrade-failure-alert@`). eodhd2's stays in use for the optionable and disk-space units. |
| `ops/daily-update.env.example` | The env-file pattern, below. |
| `tests/test_get_ig_margins.py` | It imports `Database` and `add_ticker_alias` from eodhd2's `src/eodhd_io.py`. |

**One dependency to replace:** `get_ig_margins.py` imports `Database`
from `src/eodhd_io.py`, but only as `with Database(path) as db:` and
`db.conn`. A plain `sqlite3.connect(path)` (and commit and close) does
the same job. The test uses `add_ticker_alias` only to put alias rows in
place: a plain `INSERT INTO ticker_aliases` does, with the table's DDL
copied from `eodhd_io.py`.

**Environment:**
- Python packages: `pandas`, `openpyxl`, `python-dotenv`.
- Tools on the PATH: `curl` (IG's CDN returns 403 without a browser
  User-Agent; the script sends one), `jq` and `rclone`.
- rclone uses Ian's existing `onedrive:` remote. If copytrade's units run
  as Ian's user on mars, nothing to set up.
- An env file (gitignored), sourced by the wrapper:
  ```
  RCLONE_REMOTE=onedrive:Data/StockDataAnalytics/mars/refdata.db
  WORK_DIR=/var/tmp/<copytrade work dir>
  IG_ARCHIVE_RCLONE_REMOTE=onedrive:Data/StockDataAnalytics/mars/tiered
  ```
  Use a `WORK_DIR` different from eodhd2's (`/var/tmp/eodhd-daily-update-mars`).
  A leftover in eodhd2's would otherwise be "recovered" by the wrong job.
- `~/repos/alerts` and its `.env` for `notify_failure.sh`, as now.

**Read before changing anything** (`doc/DESIGN_DECISIONS.md` in eodhd2):
"IG tiered margins", "IG's old file was frozen at 2024-04-10; new
source; ig_margins_resolved", "Daily IG snapshots...", "sda.db replaced
by an error page; pull/push validation and a failure alert", and "Tips
pipeline retired; sda.db becomes refdata.db". `doc/LIMITATIONS.md` §6
lists the data's known gaps and oddities.

## The switch

1. **copytrade:** set the job up in its repo, with the tests passing.
2. **Dry run.** Point the wrapper at a scratch copy and run it once:
   - `RCLONE_REMOTE` names a copy, e.g.
     `mars/scratch/refdata.test.db`, made with `rclone copyto`;
   - `IG_ARCHIVE_RCLONE_REMOTE` names a scratch folder.
   - Move the real env file aside while doing this, with a trap to
     restore it. A sourced env file overrides exported variables, and
     that once pointed a "test" at production (DESIGN_DECISIONS,
     2026-10-12).
   - Check the outcome: a new version loads, or a known one pushes
     nothing.
   - Delete the scratch copies afterwards.
3. **Pick a gap** well away from 21:00 New York (and not Saturday
   evening, when the snapshot runs).
4. **Ian:** `sudo systemctl disable --now eodhd-ig-margins.timer`.
5. **Ian:** install copytrade's units, then
   `sudo systemctl enable --now <copytrade's timer>`. Never have both
   timers enabled.
6. **First real run, checked by either session:**
   - the journal;
   - `rclone lsjson` of `refdata.db` (new ModTime only if IG had a new
     version);
   - the new `tiered.<date>.xlsx`;
   - `SELECT MAX(download_date), MAX(source_modified) FROM ig_margins`;
   - on the first Saturday, `refdata.<date>.db`.
7. **eodhd2, afterwards:**
   - removes or marks retired its copy of the IG code and units;
   - points its docs at copytrade;
   - keeps reading `refdata.db` as before.

## The optionable capture

The optionable capture (`get_optionable.py`, `run_optionable.sh`) is the
other capture job due to move. It has its own db (`~/data/optionable.db`,
copied to OneDrive after each run) and no shared file, so it's simpler.
Its note is `doc/HANDOVER_OPTIONABLE_TO_COPYTRADE.md` (2026-12-09).
