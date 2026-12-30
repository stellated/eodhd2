#!/usr/bin/env python3
"""Cboe's two optionable-capture files, fetched from venus for copytrade.

Cboe refuses mars (HTTP 403 since 2026-12-29; data-centre addresses, it seems)
but serves venus, at home. copytrade's capture (mars, 18:30 New York) falls
back to these copies if Cboe still refuses it (copytrade's
proposals/cboe-relay-for-eodhd2.md, Ian's option 3, 2026-12-30).

Each weekday (New York), each file is downloaded as copytrade would, checked
as copytrade checks it (header, row count), gzipped unchanged and uploaded to
<cboe_relay>/<New York date>/<name>.csv.gz (onedrive_paths: mars/cboe_relay
in the old layout, capture/cboe_relay in the new). A file that fails its check
isn't uploaded: mars treats missing and bad alike. Date folders older than
KEEP_DAYS are deleted (mars archives what it used).

    cboe_relay.py              # fetch and upload now (any day, any hour)
    cboe_relay.py --scheduled  # only on a New York weekday from 18:15 to 18:34,
                               # and only if today's copies aren't there yet

--scheduled is for venus's launchd job (ops/eodhd.cboe-relay.plist), which
fires every 5 minutes: the New York time is then right through both
countries' daylight-saving changes, and a failed try is retried until 18:35,
when mars reads the copies. Not an EODHD call.
"""
import argparse
import csv
import gzip
import io
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
import onedrive_paths  # noqa: E402

NY = ZoneInfo('America/New_York')
# copytrade's src/capture/optionable.py: SOURCES, UA, MIN_ROWS, TICKER_RE, parsers
UA = 'Mozilla/5.0 (X11; Linux x86_64) copytrade-research'
TICKER_RE = re.compile(r'[A-Z][A-Z0-9./]{0,6}')
FILES = {
    'cboe_dir': ('https://www.cboe.com/us/options/symboldir/equity_index_options/?download=csv',
                 'Company Name,', 2000),
    'cboe_weeklys': ('https://www.cboe.com/available_weeklys/get_csv_download/',
                     'List of Available Weekly Options', 100),
}
KEEP_DAYS = 14
RUN_FROM, RUN_UNTIL = (18, 15), (18, 35)   # New York; copytrade asks for 18:15, mars reads ~18:35


def n_rows(name, text):
    """Rows as copytrade counts them (its parse_cboe_dir / parse_cboe_weeklys)."""
    rows = csv.reader(io.StringIO(text))
    if name == 'cboe_dir':
        return len({r[1].strip() for r in rows if len(r) >= 2 and r[0] != 'Company Name'
                    and TICKER_RE.fullmatch(r[1].strip())})
    return len({r[0].strip() for r in rows if r and TICKER_RE.fullmatch(r[0].strip())})


def rclone(*args, check=True):
    r = subprocess.run(['rclone', *args], capture_output=True, text=False)
    if check and r.returncode:
        raise RuntimeError(f'rclone {" ".join(args)}: exit {r.returncode}: '
                           f'{r.stderr.decode(errors="replace").strip()[-300:]}')
    return r


def log(msg):
    print(f'{datetime.now(NY):%Y-%m-%d %H:%M:%S %Z} {msg}', flush=True)


def fetch_one(name, remote_dir):
    url, head, min_rows = FILES[name]
    r = requests.get(url, headers={'User-Agent': UA}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f'{name}: HTTP {r.status_code}')
    body = r.content
    text = body.decode('latin-1')
    if not text.startswith(head):
        raise RuntimeError(f'{name}: unexpected start {text[:80]!r}')
    n = n_rows(name, text)
    if n < min_rows:
        raise RuntimeError(f'{name}: only {n} rows (expected {min_rows}+)')
    gz = gzip.compress(body, mtime=0)
    with tempfile.TemporaryDirectory() as td:
        local = Path(td) / f'{name}.csv.gz'
        local.write_bytes(gz)
        dest = f'{remote_dir}/{name}.csv.gz'
        rclone('copyto', str(local), dest)   # OneDrive shows the file only once uploaded
    back = rclone('cat', dest).stdout
    if back != gz:
        raise RuntimeError(f'{name}: uploaded copy differs ({len(back)} vs {len(gz)} bytes)')
    log(f'{name}: {len(body):,} bytes, {n:,} rows -> {dest}')


def prune(root, today):
    r = rclone('lsf', '--dirs-only', root + '/', check=False)
    if r.returncode:
        return
    for d in r.stdout.decode().split():
        d = d.rstrip('/')
        try:
            age = (today - date.fromisoformat(d)).days
        except ValueError:
            continue        # not a date folder: never ours to delete
        if age > KEEP_DAYS:
            rclone('purge', f'{root}/{d}')
            log(f'deleted {root}/{d} ({age} days old)')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--scheduled', action='store_true')
    a = ap.parse_args(argv)
    now = datetime.now(NY)
    today = now.date()
    root = onedrive_paths.path('cboe_relay')
    remote_dir = f'{root}/{today.isoformat()}'
    if a.scheduled:
        if now.weekday() >= 5 or not RUN_FROM <= (now.hour, now.minute) < RUN_UNTIL:
            return 0
        have = rclone('lsf', remote_dir + '/', check=False).stdout.decode().split()
        if all(f'{n}.csv.gz' in have for n in FILES):
            return 0
    failed = []
    for name in FILES:
        try:
            fetch_one(name, remote_dir)
        except Exception as e:     # one file failing doesn't stop the other
            log(f'FAILED {e}')
            failed.append(name)
    prune(root, today)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
