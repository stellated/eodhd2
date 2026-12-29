# OneDrive cutover to `Data/Trading`: eodhd2's steps

Agreed with copytrade (its `proposals/eodhd2-onedrive-layout.md`, reply of
2026-12-28). Ian's plan, with who does what and when, is copytrade's
`proposals/onedrive-cutover-plan.md`; the step numbers below are its steps.
**Saturday 2027-01-02, 18:15-20:45 New York = Sunday 3 January, 10:15-12:45
Melbourne.** The layout is `doc/onedrive_root/README.md`; the root name
`Data/Trading` is Ian's to confirm (plan step 2).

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
- Nothing of eodhd2's on venus is scheduled, so there's nothing to pause in
  step 6: no fetches, builds or alias pushes from venus between steps 5 and 10.

## Step 6 (venus), after Ian says mars is stopped

```
cd ~/Repos/eodhd2
python3 scripts/onedrive_cutover.py plan          # 32 moves, nothing unplaced
python3 scripts/onedrive_cutover.py move          # ~5 minutes; ends with verify
python3 scripts/onedrive_cutover.py notes         # verifies again, then README.md + MOVED.txt
```

Report to Ian: verify's before/after file counts and bytes. If verify says
NOT OK, don't go on: `rollback`, and Ian runs step 11's command (plan step 7).

Then, still on venus, commit and push (so mars pulls it in step 9):
- `DEFAULT_ROOT = NEW_ROOT` in `src/onedrive_paths.py`;
- the docs' paths: CLAUDE.md, TECHNICAL_SPEC.md, DESIGN_DECISIONS.md (a dated
  entry; older entries stay as history), the extract docs that give a source
  path, `INDEX_MEMBERSHIP.md`, `daily-update.env.example`;
- memory files that name `mars/...` paths.

## Step 9 (mars), Ian starts `cd ~/repos/eodhd2 && claude` and says "cutover day"

1. `git pull` (fast-forward; the checkout has no local changes).
2. `ops/daily-update.env` (gitignored): add `DATA_ROOT=onedrive:Data/Trading`;
   set `RCLONE_REMOTE=onedrive:Data/Trading/reference/refdata.db` and
   `IG_ARCHIVE_RCLONE_REMOTE=onedrive:Data/Trading/capture/ig_tiered` (not used
   by any timer; kept right). Back up the file first (`cp -p`).
3. `python3 src/onedrive_paths.py ibkr_shortstock` with the env sourced
   prints `onedrive:Data/Trading/capture/ibkr_shortstock`.
4. Run `ops/run_ibkr_shortstock.sh` by hand (as `ian`, no sudo). Saturday's
   files were captured at 09:00, so it says "already captured today" and only
   uploads. Check `rclone lsf onedrive:Data/Trading/capture/ibkr_shortstock/`
   lists 2026-12-27 to 2027-01-02 and nothing new appeared under
   `Data/StockDataAnalytics/mars/`.
5. Tell Ian it's done. He restarts `eodhd-ibkr-shortstock.timer` with the
   others (step 11).

## Step 10 (venus)

`git pull` (nothing else runs here). The first scheduled IBKR run on the new
path is Sunday 2027-01-03 09:00 New York; check its upload afterwards.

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
Saturday `refdata.<date>.db` snapshot). Then revert the `DEFAULT_ROOT`
commit, and on mars remove `DATA_ROOT` and restore the env file's backup.
