# Plan: moving eodhd2 from mars to venus

Status: planned, not started. Ian will do it when he has time. Nothing
here is scheduled.

## Why

mars has 961 MB of RAM and one CPU. Extract builds, bulk fetches and
Claude sessions are competing for memory: background jobs have been
killed for lack of it. venus (a Mac, M2) has far more of both.

venus is almost always on, but not always. It reboots for system
updates, and could be unplugged or stolen. So jobs are split by whether
a missed run can be caught up later.

## Who runs what afterwards

**Stays on mars, owned by copytrade.** These are the jobs where a missed
run is lost for good. copytrade stays on mars anyway.

| Job | Now | Why it can't move |
|---|---|---|
| IG tiered margins (`get_ig_margins.py`, `run_ig_margins.sh`) | daily 21:00 New York | IG keeps no past versions |
| Optionable capture (`get_optionable.py`, `run_optionable.sh`) | weekdays 18:30 New York | OCC, Cboe and ASX serve only today's list |
| Alphanume live captures (`run_alphanume.sh`), if ever re-enabled | off since the trial | a live snapshot can't be taken later |
| Disk-space and failure alerts for mars | hourly / on failure | they watch mars itself |

These jobs publish to OneDrive. eodhd2 on venus only ever reads what
they publish.

**Moves to venus, as eodhd2.**
- **The Saturday `all-price` run** (`eodhd-daily-update-1d`). A missed
  week catches up: unseen emails wait on IMAP, and still-open tips are
  re-fetched for about 45 days.
- **`sda.db`'s only writer.**
- **All extract building**, bulk fetches and the analysis repos' data
  requests.
- **The local work dbs** (see "Data to move").
- **Claude sessions for this repo.**

## The change needed first: IG margins out of `sda.db`

Today `run_ig_margins.sh` pulls `sda.db`, adds the day's rows and pushes
it back. If that job stays on mars while the Saturday run moves to
venus, there are two writers to one file. That is exactly the case
`safe_push()` refuses, and before `safe_push()` it was the cause of
lost work.

Change, before the move:
1. **The IG job writes its own `ig_margins.db`.** It uses the same
   `ig_margins` schema and parser, and is copied to OneDrive after each
   run, the way `optionable.db` is now. It never touches `sda.db`.
2. **The Saturday run merges new snapshots into `sda.db`.** It reads
   the `download_date`s that `sda.db` doesn't have yet from the OneDrive
   copy, and inserts them. `ig_margins_resolved` and every extract
   builder keep reading `sda.db` as now.
3. **Seed `ig_margins.db` from `sda.db`'s current `ig_margins`.** That
   way the dedup check (`already_loaded()`) sees the full history.

This changes a timer's data flow, so it needs Ian's OK when the work
starts. It can be done and run for a while on mars before anything
moves. As a side effect, mars no longer needs a 2 GB work copy of
`sda.db`.

## Handing the capture jobs to copytrade

- **Code moves to copytrade's repo**, with its history if practical:
  - the two scripts and their wrappers;
  - `lib_rclone_sync.sh` if still needed;
  - the unit templates;
  - their tests, if any.
- **The design notes go with them.** They are in
  `doc/DESIGN_DECISIONS.md`: "IG tiered margins", "IG's old file was
  frozen at 2024-04-10", "Daily IG snapshots...", "Optionable stocks,
  captured daily", and the optionable parts of "Optionable history from
  archived Cboe lists". copytrade gets a handover note. eodhd2 keeps the
  history and points to copytrade for anything current.
- **The outputs are an interface.** Their paths, schemas and the
  `optionable` view stay as they are, because eodhd2's extract builders
  read them. Any change to them is agreed between the two projects first.
- **eodhd2 stops running those units on mars** once copytrade's are
  running. Stop eodhd2's first, then start copytrade's, within the same
  gap between runs. Never run both at once.
- **The ticker classification that `get_optionable.py` takes from
  EODHD's symbol lists** uses copytrade's own EODHD calls once it's
  there. It's two calls a day.

## Setting up venus

1. **A separate macOS account for eodhd2** (Ian).
   - Its `~/data` is mode 700, and the account's home is not readable
     by the analysis account.
   - This keeps hold-out material out of reach of analysis sessions:
     jml's stock pool and hold-out verdicts, the qgmi and ndm hold-out
     work dbs.
2. **OneDrive access through rclone in that account** (`rclone config`,
   a fresh OAuth login).
   - Don't copy `rclone.conf` from mars: it holds a live token.
   - The analysis account's OneDrive sync should include `extracts/`
     but not `mars/`, which holds `sda.db`, source snapshots and the
     extracts' work copies.
3. **Repo and Python:**
   - clone the repo into the account;
   - `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
     (arm64 wheels exist for pandas, polars, pyarrow and
     exchange_calendars);
   - run `pytest tests/ -q`.
4. **Secrets:** copy `.env` by hand (scp, never git). Also copy
   `~/repos/alerts` and its `.env` for the alert scripts.
5. **Shell portability.** The wrappers were written on GNU/Linux. Check
   each for GNU-only flags:
   - `check_disk_space.sh` uses `df --output=avail -B1`, which BSD `df`
     doesn't have;
   - look for `sed -i`, `readlink -f`, `timeout` and `flock`;
   - `lib_rclone_sync.sh` already avoids `stat -c`, and date maths
     already goes through Python.

   Test the pull/push path against a local fake remote, as the earlier
   `safe_push()` changes were. Move the real env file aside during the
   test (see the 2026-10-12 incident in DESIGN_DECISIONS).
6. **Scheduling with launchd instead of systemd.**
   - A LaunchAgent in the eodhd2 account replaces
     `eodhd-daily-update-1d.timer`. It needs the account to be logged
     in; a LaunchDaemon with `UserName` doesn't.
   - launchd fires on the Mac's local (Melbourne) time, and Melbourne
     and New York change clocks on different dates. So fire hourly on
     Saturdays and Sundays (Melbourne). The wrapper proceeds only if it
     is Saturday between 04:00 and 10:00 New York and this week's run
     hasn't happened yet. A missed run is caught up the next week.
   - No `OnFailure=` on macOS: the wrapper calls `notify_failure.sh` (or
     the alerts notifier directly) itself on a non-zero exit, with the
     log tail.
   - Keep the Mac awake for the run (`caffeinate -i` around it). Sleep
     settings need checking too.
7. **A disk-space check on venus**, if wanted. It's a separate
   LaunchAgent, with BSD `df`.
8. **Claude memory.** `~/.claude/projects/<repo path>/memory/` is keyed
   to the repo's path. Copy it into the eodhd2 account's `~/.claude/`,
   renamed for the new path. Then check `MEMORY.md`'s entries that name
   mars paths.

## Data to move

**Copy from mars's `~/data`** (about 6 GB; most of it isn't on OneDrive):
- **`jml.db`** (includes the hold-out stock pool) and
  `jml_jump_verdicts_holdout.csv`;
- `universe.db`, `otreplica.db`, `qgmi_reuse.db`, `qgmi_holdout.db`;
- `ndm.db`, `ndm_src/` and any ndm work db;
- `alphanume.db`, after its WAL is checkpointed, or from the OneDrive
  copy;
- `holdout_src/` and other dated source copies, if their builds aren't
  finished. They're already on OneDrive `mars/`, so they can be pulled
  again instead.

**Stays with copytrade on mars:** `optionable.db`, `optionable_raw/`,
the IG work directory and the tiered archive.

**Not needed:** `ops/backfill_state` (the historical backfill is
finished), old logs, scratch dirs.

Copy over the network with checksums, e.g. `rsync -c`, or `sha1sum` on
both ends. Do this with no build running on mars.

## Cutover

Choose a gap with no runs due. Avoid Friday night to Saturday morning
New York, because the Saturday run starts at 04:00.

1. **Nothing in progress on mars:** no extract build, no bulk fetch,
   and no `sda.db` work copy left unpushed (`~/eodhd-work/*`).
2. **Done beforehand:** the IG split (above) is live, and copytrade runs
   the capture jobs.
3. **On mars:** disable `eodhd-daily-update-1d.timer`. Leave its files
   in place.
4. **Copy the data** (see "Data to move").
5. **Dry run on venus** against a copy of `sda.db`: `RCLONE_REMOTE`
   pointing at a scratch path, and no push to the real one. Check:
   - emails parse;
   - prices fetch;
   - outcomes update;
   - the IG merge picks up copytrade's snapshots;
   - the nightly checks log as usual.
6. **Enable the venus LaunchAgent.** The first real run is the next
   Saturday.
7. **Check the first real run:** its log, the pushed `sda.db`
   (`rclone cat | cmp` against the local copy), the weekly snapshot and
   prune.
8. **Update the docs:**
   - CLAUDE.md, TECHNICAL_SPEC.md and DESIGN_DECISIONS.md for the new
     host and launchd;
   - `analysis-common/project/eodhd2-requests.md`, plus
     `move-to-mac.md`, for where eodhd2 now runs;
   - the memory entries.

## Afterwards

- **Keep mars's eodhd2 checkout and units** (disabled) for a few weeks
  as a fallback, then remove them.
- **The rule doesn't change:** one writer to `sda.db`. If venus is
  offline for a long stretch, the Saturday run can be re-enabled on mars
  temporarily, but only with venus's LaunchAgent unloaded first.
- **Free space on mars:** `~/data` copies that moved, the
  daily-update work directories (`sda.db` work copies).

## Open questions for when it starts

- Does eodhd2 currently feed copytrade anything on a schedule (EODHD
  prices)? If it does and copytrade needs it on time, that job goes to
  copytrade too, under the same rule as the captures.
- Does the eodhd2 account stay logged in on venus? If not, use a
  LaunchDaemon.
- Does the eodhd2 account get its own OneDrive sync, or rclone only?
  rclone only is simpler and keeps `mars/` out of any synced folder.
