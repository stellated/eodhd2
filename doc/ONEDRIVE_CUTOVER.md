# OneDrive cutover to `Data/Trading`: eodhd2's steps

Agreed with copytrade (its `proposals/eodhd2-onedrive-layout.md`, reply of
2026-12-28). Ian's plan, with who does what and when, is copytrade's
`proposals/onedrive-cutover-plan.md`; the step numbers below are its steps.
**Revised 2026-12-29: Monday 4 January Melbourne (still Sunday 3 January in
New York), in two halves: 7:00-8:00 (steps 5-7: timers stopped, eodhd2 moves
the files) and 13:30-14:30 (steps 8-11: copytrade switches, timers started).** The layout is `doc/onedrive_root/README.md`; the root is
`onedrive:Data/Trading` (Ian, 2026-12-30).

## Ready before the day

- `src/onedrive_paths.py`: every eodhd2 OneDrive path from one root,
  `DATA_ROOT` (environment, else `DEFAULT_ROOT`). A root ending in
  `StockDataAnalytics` has the old layout, any other the new one: the same
  rule and the same paths as copytrade's `src/onedrive.py`. `DEFAULT_ROOT` is
  the old root until the cutover, so nothing changes before it.
- `src/eodhd_share.py` reads the contract under `DATA_ROOT`, and under the new
  layout falls back to the old path (copytrade publishes to both for a week).
- `ops/run_ibkr_shortstock.sh` (the one eodhd2 job that's scheduled, on mars),
  `run_alphanume.sh`, `run_optionable.sh`: their remote defaults come from
  `onedrive_paths.py`, with `DATA_ROOT` exported from `ops/daily-update.env`.
  `run_ig_margins.sh` and `run_daily_update.sh` are copytrade's or retired and
  keep explicit paths in the env file.
- `scripts/onedrive_cutover.py`: `plan`, `move` (takes the listing first,
  `~/data/onedrive_cutover/before.json`, logs each move to `moves.tsv`, then
  verifies), `verify`, `notes` (README.md and MOVED.txt), `rollback`.
  Anything in the old root no rule places stops it before any move. Tested on
  a local stand-in built from the real listing (757 files: move, verify,
  notes, rollback with copytrade's double publishing simulated, a stray file).
  On OneDrive itself a folder move is a server-side rename (checked in a
  scratch folder: about 10 s a folder, modtimes and hashes kept).
- venus's one scheduled job, the Cboe relay (`eodhd.cboe-relay`, from
  2026-12-31), acts only on New York weekdays, so it doesn't run that Monday
  morning (Sunday in New York). It writes `mars/cboe_relay/` until the
  `DEFAULT_ROOT` flip, then `capture/cboe_relay/`; the move carries the folder
  across. Otherwise nothing to pause in step 6: no fetches, builds or alias pushes from venus that morning before
  the moves are checked.
- IBKR timing: Sunday's 09:00 New York capture runs at 01:00 Monday
  Melbourne, before step 5, so it's taken and then moved; no run falls while
  the timer is stopped, so nothing catches up at step 11. The first run on the
  new path is Monday 09:00 New York (Tuesday 01:00 Melbourne), with the weekly
  CFD list.

## Step 6 (venus), after Ian says mars is stopped

```
cd ~/Repos/eodhd2
python3 scripts/onedrive_cutover.py plan          # 33 moves, nothing unplaced
python3 scripts/onedrive_cutover.py move          # ~5 minutes; ends with verify
python3 scripts/onedrive_cutover.py notes         # verifies again, then README.md + MOVED.txt
```

Report to Ian: verify's before/after file counts and bytes. If verify says
NOT OK, don't go on: `rollback`, and Ian runs step 11's command (plan step 7).

Then switch eodhd2's side straight away (plan step 6 asks for this; don't
wait for step 10). On venus, commit and push:
- `DEFAULT_ROOT = NEW_ROOT` in `src/onedrive_paths.py`;
- the docs' paths: CLAUDE.md, TECHNICAL_SPEC.md, DESIGN_DECISIONS.md (a dated
  entry; older entries stay as history), the extract docs that give a source
  path, `INDEX_MEMBERSHIP.md`, `daily-update.env.example`;
- memory files that name `mars/...` paths.

**Mars too (Ian, 2026-12-30), from venus over ssh, while
`eodhd-ibkr-shortstock.timer` is still stopped:** steps 1-3 of step 9 below. That way, if the second half is lost and
Ian only restarts the timers (the plan's fallback), Monday's IBKR run still
writes to the new path rather than recreating `mars/ibkr_shortstock/` in the
old root. Step 9 then only checks it.

## Step 9 (mars): the switch, or a check if step 6 already did it

1. `git pull` (fast-forward; the checkout has no local changes).
2. `ops/daily-update.env` (gitignored): add `DATA_ROOT=onedrive:Data/Trading`;
   set `RCLONE_REMOTE=onedrive:Data/Trading/reference/refdata.db` and
   `IG_ARCHIVE_RCLONE_REMOTE=onedrive:Data/Trading/capture/ig_tiered` (not used
   by any timer; kept right). Back up the file first (`cp -p`).
3. `python3 src/onedrive_paths.py ibkr_shortstock` with the env sourced
   prints `onedrive:Data/Trading/capture/ibkr_shortstock`.
4. Don't run the capture by hand (the revised plan): Monday's scheduled run
   tests it.
5. Tell Ian it's done. He restarts `eodhd-ibkr-shortstock.timer` with the
   others (step 11).

## Step 10 (venus)

Nothing to do if step 6 already switched venus. After Tuesday 01:00
Melbourne, check Monday's IBKR upload: `capture/ibkr_shortstock/2027-01-04/`
with `manifest.tsv` and `cfd_list_au.json.gz`, and nothing new under
`Data/StockDataAnalytics/mars/`.

## After

- When copytrade stops publishing to the old path (about 2027-01-09), drop the
  fallback in `eodhd_share.contract_remotes()`.
- What's left under `Data/StockDataAnalytics/` (MOVED.txt, copytrade's
  week of double copies) is Ian's to delete.

## Rollback

`python3 scripts/onedrive_cutover.py rollback` moves everything in
`moves.tsv` back (folders merge into one that exists again, e.g.
`mars/copytrade/` from the double publishing), and lists files written at the
new root after the move, which stay there to be placed by hand (e.g. a
`refdata.<date>.db` snapshot from step 11's catch-up IG run). Then revert the `DEFAULT_ROOT`
commit, and on mars remove `DATA_ROOT` and restore the env file's backup.
