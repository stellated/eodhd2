#!/usr/bin/env python3
"""Move the shared OneDrive files from onedrive:Data/StockDataAnalytics (old
layout, everything under mars/) to onedrive:Data/Trading (new layout, named
by what the data is): the cutover agreed with copytrade for Saturday
2027-01-02 New York (copytrade's proposals/onedrive-cutover-plan.md, step 6;
eodhd2's steps are doc/ONEDRIVE_CUTOVER.md).

Every move is a server-side rename (rclone moveto); nothing is copied or
deleted, so a rollback is as quick as the move.

    onedrive_cutover.py plan       # listing of the old root, and the moves; changes nothing
    onedrive_cutover.py move       # listing (before.json), the moves (moves.tsv), then verify
    onedrive_cutover.py verify     # every file from before.json at its new path, same size and hash
    onedrive_cutover.py notes      # README.md at the new root, MOVED.txt at the old one
    onedrive_cutover.py rollback   # the moves in moves.tsv, reversed

Anything in the old root that the rules below don't place stops `plan` and
`move` before anything moves. --old-root/--new-root point it at a local
stand-in for tests; --state-dir holds before.json and moves.tsv (default
~/data/onedrive_cutover).
"""
import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
import onedrive_paths  # noqa: E402

NOTES = REPO / 'doc' / 'onedrive_root'

# Folders moved whole: old (relative to the old root) -> new (relative to the new root)
DIRS = {
    'mars/ig_markets': 'reference/ig_markets',
    'mars/tiered': 'capture/ig_tiered',
    'mars/optionable_raw': 'capture/optionable_raw',
    'mars/ibkr_shortstock': 'capture/ibkr_shortstock',
    'mars/ibkr_cfd': 'capture/ibkr_cfd',
    'mars/cboe_relay': 'capture/cboe_relay',
    'mars/index_membership': 'datasets/index_membership',
    'mars/copytrade': 'live/copytrade',
    'mars/units': 'live/units',
    'extracts': 'extracts',
}
DATASETS = {'optionable.db', 'alphanume.db', 'universe.db'}
ATTIC = {'sda 2026-10-13.db': 'attic/sda'}
# refdata.db and its weekly snapshots
SNAPSHOT = re.compile(r'refdata(\.\d{4}-\d\d-\d\d)?\.db')
# build sources and work copies
DATED_COPY = re.compile(r'[a-z_]+\.\d{4}-\d\d-\d\d[A-Za-z0-9_.-]*\.db')


def file_dest(name):
    """New folder for a file directly in mars/, or None if no rule places it."""
    if SNAPSHOT.fullmatch(name):
        return 'reference'
    if name in DATASETS:
        return 'datasets'
    if name in ATTIC:
        return ATTIC[name]
    if DATED_COPY.fullmatch(name):
        return 'build-sources'
    return None


def rclone(*args, check=True):
    r = subprocess.run(['rclone', *args], capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f'rclone {" ".join(args)}: exit {r.returncode}: {r.stderr.strip()[-500:]}')
    return r


def listing(root):
    """Every file and folder under root (lsjson -R, with hashes)."""
    r = rclone('lsjson', '-R', '--hash', root + '/', check=False)
    if r.returncode in (3,):      # directory not found
        return []
    if r.returncode:
        sys.exit(f'listing {root}: rclone exit {r.returncode}: {r.stderr.strip()[-500:]}')
    return json.loads(r.stdout)


def plan_moves(entries):
    """[(old, new, is_dir)] for the old root's listing, or exit naming what no rule places."""
    tops = {e['Path']: e for e in entries if '/' not in e['Path']}
    mars = {e['Path']: e for e in entries
            if e['Path'].count('/') == 1 and e['Path'].startswith('mars/')}
    moves, unplaced = [], []
    for p, e in sorted(tops.items()):
        if p == 'mars' and e['IsDir']:
            continue
        if p in DIRS and e['IsDir']:
            moves.append((p, DIRS[p], True))
        elif p == 'MOVED.txt':
            continue
        else:
            unplaced.append(p)
    for p, e in sorted(mars.items()):
        name = p.split('/', 1)[1]
        if e['IsDir']:
            if p in DIRS:
                moves.append((p, DIRS[p], True))
            else:
                unplaced.append(p + '/')
        else:
            d = file_dest(name)
            if d:
                moves.append((p, f'{d}/{name}', False))
            else:
                unplaced.append(p)
    if unplaced:
        sys.exit('no rule places these (nothing moved): ' + ', '.join(unplaced))
    return moves


def new_path(old, moves):
    """Where a file at old (relative to the old root) ends up."""
    for src, dst, is_dir in moves:
        if old == src:
            return dst
        if is_dir and old.startswith(src + '/'):
            return dst + old[len(src):]
    return None


def summary(files):
    by_top = {}
    for e in files:
        top = e['Path'].split('/', 1)[0]
        n, b = by_top.get(top, (0, 0))
        by_top[top] = (n + 1, b + e['Size'])
    return by_top


def cmd_plan(a):
    entries = listing(a.old_root)
    moves = plan_moves(entries)
    files = [e for e in entries if not e['IsDir']]
    print(f'{a.old_root}: {len(files)} files, {sum(e["Size"] for e in files) / 2**30:.2f} GiB')
    for src, dst, is_dir in moves:
        print(f'  {src}{"/" if is_dir else ""}  ->  {dst}{"/" if is_dir else ""}')
    existing = listing(a.new_root)
    if existing:
        print(f'NOTE: {a.new_root} already holds {len(existing)} entries')
    return moves


def cmd_move(a):
    state = Path(a.state_dir)
    state.mkdir(parents=True, exist_ok=True)
    if (state / 'moves.tsv').exists():
        sys.exit(f'{state}/moves.tsv exists: a move already ran (verify, or roll back first)')
    if [e for e in listing(a.new_root) if not e['IsDir']]:
        sys.exit(f'{a.new_root} already holds files; not moving into it')
    entries = listing(a.old_root)
    moves = plan_moves(entries)
    (state / 'before.json').write_text(json.dumps(
        {'old_root': a.old_root, 'new_root': a.new_root,
         'taken': datetime.now(timezone.utc).isoformat(timespec='seconds'),
         'entries': entries, 'moves': moves}, indent=1))
    print(f'listing kept: {state}/before.json ({sum(not e["IsDir"] for e in entries)} files)')
    with open(state / 'moves.tsv', 'a') as log:
        for src, dst, is_dir in moves:
            if is_dir:   # a server-side folder rename where the backend has one (OneDrive does)
                rclone('move', f'{a.old_root}/{src}', f'{a.new_root}/{dst}',
                       '--delete-empty-src-dirs')
            else:
                rclone('moveto', f'{a.old_root}/{src}', f'{a.new_root}/{dst}')
            log.write(f'{src}\t{dst}\t{int(is_dir)}\n')
            log.flush()
            print(f'moved {src} -> {dst}')
    return cmd_verify(a)


def cmd_verify(a):
    state = Path(a.state_dir)
    before = json.loads((state / 'before.json').read_text())
    moves = [tuple(m) for m in before['moves']]
    old_files = [e for e in before['entries'] if not e['IsDir']]
    now = {e['Path']: e for e in listing(a.new_root) if not e['IsDir']}
    problems, moved = [], []
    for e in old_files:
        p = new_path(e['Path'], moves)
        got = now.get(p)
        if got is None:
            problems.append(f'missing: {p} (was {e["Path"]})')
            continue
        h0, h1 = e.get('Hashes') or {}, got.get('Hashes') or {}
        common = set(h0) & set(h1)
        if got['Size'] != e['Size'] or any(h0[k] != h1[k] for k in common):
            problems.append(f'differs: {p} ({e["Size"]} -> {got["Size"]} bytes)')
        moved.append(got)
    left = [e['Path'] for e in listing(a.old_root) if not e['IsDir'] and e['Path'] != 'MOVED.txt']
    b0, b1 = summary(old_files), summary(moved)
    print(f'before: {len(old_files)} files, {sum(e["Size"] for e in old_files):,} bytes')
    print(f'after:  {len(moved)} of them at their new paths, '
          f'{sum(e["Size"] for e in moved):,} bytes')
    for top in sorted(b0):
        print(f'  old {top + "/":<12} {b0[top][0]:>5} files {b0[top][1]:>15,} bytes')
    for top in sorted(b1):
        print(f'  new {top + "/":<16} {b1[top][0]:>5} files {b1[top][1]:>15,} bytes')
    extra = sorted(set(now) - {new_path(e['Path'], moves) for e in old_files})
    if extra:
        print(f'new files at the new root since the listing (not a problem): {len(extra)}')
        for p in extra[:20]:
            print(f'  {p}')
    if left:
        print(f'still at the old root: {len(left)}')
        for p in left[:20]:
            print(f'  {p}')
    for p in problems[:50]:
        print('PROBLEM', p)
    ok = not problems and not left
    print('OK: every file is at its new path, same size and hash' if ok else
          f'NOT OK: {len(problems)} problems, {len(left)} files left at the old root')
    return 0 if ok else 1


def cmd_notes(a):
    if cmd_verify(a):
        sys.exit('verify failed: notes not written')
    rclone('copyto', str(NOTES / 'README.md'), f'{a.new_root}/README.md')
    rclone('copyto', str(NOTES / 'MOVED.txt'), f'{a.old_root}/MOVED.txt')
    for remote, local in ((f'{a.new_root}/README.md', NOTES / 'README.md'),
                          (f'{a.old_root}/MOVED.txt', NOTES / 'MOVED.txt')):
        if rclone('cat', remote).stdout != local.read_text():
            sys.exit(f'{remote} does not match {local}')
        print(f'wrote {remote}')
    return 0


def cmd_rollback(a):
    state = Path(a.state_dir)
    log = state / 'moves.tsv'
    done = [line.split('\t') for line in log.read_text().splitlines() if line]
    for src, dst, is_dir in reversed(done):
        if is_dir == '1':
            # rclone move merges into a folder that exists again (copytrade's
            # double publishing recreates mars/copytrade/).
            rclone('move', f'{a.new_root}/{dst}', f'{a.old_root}/{src}', '--delete-empty-src-dirs')
        else:
            rclone('moveto', f'{a.new_root}/{dst}', f'{a.old_root}/{src}')
        print(f'moved back {dst} -> {src}')
    log.rename(state / f'moves.rolled-back.{datetime.now().strftime("%Y%m%dT%H%M%S")}.tsv')
    left = [e['Path'] for e in listing(a.new_root) if not e['IsDir']]
    print(f'{a.new_root}: {len(left)} files left (written there after the move)')
    for p in left:
        print(f'  {p}')
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['plan', 'move', 'verify', 'notes', 'rollback'])
    ap.add_argument('--old-root', default=onedrive_paths.OLD_ROOT)
    ap.add_argument('--new-root', default=onedrive_paths.NEW_ROOT)
    ap.add_argument('--state-dir', default=str(Path.home() / 'data' / 'onedrive_cutover'))
    a = ap.parse_args(argv)
    a.old_root, a.new_root = a.old_root.rstrip('/'), a.new_root.rstrip('/')
    out = {'plan': cmd_plan, 'move': cmd_move, 'verify': cmd_verify,
           'notes': cmd_notes, 'rollback': cmd_rollback}[a.step](a)
    return out if isinstance(out, int) else 0


if __name__ == '__main__':
    sys.exit(main())
