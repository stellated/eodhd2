# Plan: moving eodhd2 from mars to venus

Status: **done 2026-12-08.** eodhd2 runs on venus (account `eodhd`).
The checks and what's still open are in `doc/DESIGN_DECISIONS.md`, "eodhd2
moves to venus". Still open: the optionable job's handover to copytrade,
which runs from mars's eodhd2 checkout until then; GitLab access for the
analysis repos; freeing mars's `~/data` copies. The rest of this file is
the plan as written.

**2026-12-07: much smaller now.** The tips pipeline is retired (the sda
project was discontinued): no Saturday run, no tip emails, prices or
`outcomes`. `sda.db` was cut down to `ticker_aliases` and the IG history
and renamed `refdata.db`. So eodhd2 on venus has no scheduled jobs at
all, and the IG split this plan used to need first is no longer needed.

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

The IG job also takes `refdata.db`'s weekly snapshot (Saturdays).

**Moves to venus, as eodhd2.**
- **Alias research**, written to `refdata.db` through `pull_db`/
  `safe_push`, by hand and outside the IG job's 21:00 New York window.
- **All extract building**, bulk fetches and the analysis repos' data
  requests.
- **The local work dbs** (see "Data to move").
- **Claude sessions for this repo.**

## `refdata.db`: two writers, never at once

The IG job (mars, later copytrade) adds a day's rows; eodhd2 (venus) adds
aliases now and then. Both go through `pull_db`/`safe_push`, which
refuses a push if the remote moved since the pull, so the worst case is
a refused push to redo, never lost work. eodhd2 just avoids the IG
window. (The earlier plan here, splitting IG into its own db with a
Saturday merge, was only needed because the Saturday run wrote the same
file every week.)

## Handing the capture jobs to copytrade

The IG job's handover note is `doc/HANDOVER_IG_TO_COPYTRADE.md`
(2026-12-07: copytrade writes the shared `refdata.db`).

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
     but not `mars/`, which holds `refdata.db`, source snapshots and the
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
6. **No scheduling on venus.** Nothing of eodhd2's runs on a timer any
   more, so there's no launchd job, no `OnFailure=` substitute and no
   wake/sleep concern.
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
finished), the tips pipeline's units and work dirs, old logs, scratch
dirs.

Copy over the network with checksums, e.g. `rsync -c`, or `sha1sum` on
both ends. Do this with no build running on mars.

## Cutover

No timer moves, so any quiet time works (not around 21:00 New York).

1. **Nothing in progress on mars:** no extract build, no bulk fetch,
   no `refdata.db` work copy left unpushed.
2. **Done beforehand, or later:** copytrade runs the capture jobs. The
   move to venus doesn't depend on it.
3. **Copy the data** (see "Data to move").
4. **Check on venus:** a test pull of `refdata.db` to a scratch path,
   and one extract builder's dry run against it.
5. **Update the docs:**
   - CLAUDE.md, TECHNICAL_SPEC.md and DESIGN_DECISIONS.md for the new
     host;
   - `analysis-common/project/eodhd2-requests.md`, plus
     `move-to-mac.md`, for where eodhd2 now runs;
   - the memory entries.

## Afterwards

- **Keep mars's eodhd2 checkout** for a few weeks as a fallback, then
  remove it (the IG, optionable and alert units stay, with copytrade).
- **Free space on mars:** `~/data` copies that moved.

## Open questions for when it starts

- Does eodhd2 currently feed copytrade anything on a schedule (EODHD
  prices)? If it does and copytrade needs it on time, that job goes to
  copytrade too, under the same rule as the captures.
- Does the eodhd2 account stay logged in on venus? If not, use a
  LaunchDaemon.
- Does the eodhd2 account get its own OneDrive sync, or rclone only?
  rclone only is simpler and keeps `mars/` out of any synced folder.
