#!/usr/bin/env python3
"""sf1's in-sample extract (sf1 proposals/eodhd2-sf1.md, 2026-12-30): daily
bars, 2006-01-01 to 2025-06-30, for Farmer's 20 stocks, benchmarks, and
(later steps) every US common stock in EODHD's current and delisted lists,
for a monthly top-1,000 pool by dollar volume.

Steps, into a work db (default ~/data/sf1.db):

    lists                 EODHD's US symbol lists, current and delisted (2 calls)
    bars   [--universe]   daily bars, one call per code (Farmer's 20 and the
                          benchmarks by default; --universe: every Common Stock)
    splits [--universe]   each code's splits (one call per code), to turn
                          EODHD's split-adjusted volume back into shares traded
    build-start           the first, small extract: Farmer's 20, SPY/QQQ/RSP,
                          securities, splits

Nothing outside the in-sample dates is fetched for bars: every request is
from=2006-01-01 to=2025-06-30, so no hold-out bar is ever on disk. Splits are
fetched to today, since EODHD's volume is adjusted for every split up to now
(including any after 2025-06-30); only in-sample splits go into an extract.

Bars are stored as EODHD serves them, without padding: op/hi/lo/cl as traded,
ac adjusted for splits and dividends, vo adjusted for splits (checked
2026-12-30: AAPL 2006-01-03 vo 807,234,400, about 28x the shares traded, the
2005-2020 splits' product).
"""
import argparse
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))
from extract_source import source_info  # noqa: E402

import eodhd_share  # noqa: E402

log = logging.getLogger("sf1")

START, END = "2006-01-01", "2025-06-30"
FARMER = ["AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "TSLA", "JPM", "V", "UNH",
          "HD", "PG", "KO", "MA", "LLY", "XOM", "CVX", "MRK", "PEP", "WMT"]
BENCHMARKS = ["SPY", "QQQ", "RSP"]
# The request's split checks: (ticker, date, ratio)
SPLIT_CHECKS = [("AAPL", "2020-08-31", 4), ("NVDA", "2024-06-10", 10),
                ("TSLA", "2022-08-25", 3), ("AMZN", "2022-06-06", 20),
                ("GOOGL", "2022-07-18", 20)]
FARMER_DAYS = 3175   # Farmer's run: 3,175 trading days from 2012-05-18
MAX_GAP = 5          # trading days

DDL = """
CREATE TABLE IF NOT EXISTS lists (listing TEXT PRIMARY KEY, body BLOB NOT NULL,
    fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS symbols (code TEXT PRIMARY KEY, ticker TEXT NOT NULL,
    name TEXT, exchange TEXT, type TEXT, isin TEXT, listing TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily (code TEXT NOT NULL, date TEXT NOT NULL,
    op REAL, hi REAL, lo REAL, cl REAL, ac REAL, vo INTEGER,
    PRIMARY KEY (code, date)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fetch_status (code TEXT PRIMARY KEY, status TEXT NOT NULL,
    rows INTEGER, first_date TEXT, last_date TEXT, error TEXT, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS splits (code TEXT NOT NULL, date TEXT NOT NULL,
    ratio REAL NOT NULL, raw TEXT NOT NULL, PRIMARY KEY (code, date));
CREATE TABLE IF NOT EXISTS splits_status (code TEXT PRIMARY KEY, status TEXT NOT NULL,
    n INTEGER, error TEXT, fetched_at TEXT NOT NULL);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def token():
    load_dotenv(REPO / ".env")
    return os.environ["EODHD_API_TOKEN"]


def connect(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(DDL)
    return db


def cmd_lists(a, db):
    tok = token()
    for listing, extra in (("current", {}), ("delisted", {"delisted": 1})):
        r = eodhd_share.get("https://eodhd.com/api/exchange-symbol-list/US",
                            params={"api_token": tok, "fmt": "json", **extra}, timeout=300)
        r.raise_for_status()
        rows = r.json()
        if len(rows) < 30000:
            sys.exit(f"{listing} list has only {len(rows)} rows")
        db.execute("INSERT OR REPLACE INTO lists VALUES (?,?,?)", (listing, r.content, now()))
        for x in rows:
            db.execute("INSERT OR REPLACE INTO symbols VALUES (?,?,?,?,?,?,?)",
                       (x["Code"] + ".US", x["Code"], x.get("Name"), x.get("Exchange"),
                        x.get("Type"), x.get("Isin"), listing))
        log.info("%s: %d symbols", listing, len(rows))
    db.commit()


def codes_for(a, db):
    if a.universe:
        return [c for (c,) in db.execute(
            "SELECT code FROM symbols WHERE type = 'Common Stock' ORDER BY code")]
    if a.codes:
        return [c if c.endswith(".US") else c + ".US" for c in a.codes]
    return [t + ".US" for t in FARMER + BENCHMARKS]


def cmd_bars(a, db):
    tok = token()
    done = {c for (c,) in db.execute("SELECT code FROM fetch_status WHERE status = 'ok'")}
    todo = [c for c in codes_for(a, db) if c not in done]
    log.info("bars: %d codes to fetch", len(todo))
    for i, code in enumerate(todo, 1):
        try:
            r = eodhd_share.get(f"https://eodhd.com/api/eod/{code}",
                                params={"api_token": tok, "fmt": "json",
                                        "from": START, "to": END}, timeout=120)
            if r.status_code == 404:
                rows = []
            else:
                r.raise_for_status()
                rows = r.json()
            rows = [x for x in rows if START <= x["date"] <= END]
            db.execute("DELETE FROM daily WHERE code = ?", (code,))
            db.executemany("INSERT INTO daily VALUES (?,?,?,?,?,?,?,?)",
                           [(code, x["date"], x["open"], x["high"], x["low"], x["close"],
                             x["adjusted_close"], x["volume"]) for x in rows])
            db.execute("INSERT OR REPLACE INTO fetch_status VALUES (?,?,?,?,?,?,?)",
                       (code, "ok", len(rows), rows[0]["date"] if rows else None,
                        rows[-1]["date"] if rows else None,
                        "404" if r.status_code == 404 else None, now()))
        except Exception as e:   # ReserveReached is a BaseException and stops the run
            log.warning("%s: %s", code, e)
            db.execute("INSERT OR REPLACE INTO fetch_status VALUES (?,?,?,?,?,?,?)",
                       (code, "error", None, None, None, str(e)[:300], now()))
        if i % 200 == 0 or i == len(todo):
            db.commit()
            log.info("bars: %d/%d", i, len(todo))


def parse_ratio(raw):
    num, den = raw.split("/")
    return float(num) / float(den)


def cmd_splits(a, db):
    tok = token()
    done = {c for (c,) in db.execute("SELECT code FROM splits_status WHERE status = 'ok'")}
    # Only codes with in-sample bars matter
    have = {c for (c,) in db.execute("SELECT code FROM fetch_status WHERE rows > 0")}
    todo = [c for c in codes_for(a, db) if c in have and c not in done]
    log.info("splits: %d codes to fetch", len(todo))
    for i, code in enumerate(todo, 1):
        try:
            r = eodhd_share.get(f"https://eodhd.com/api/splits/{code}",
                                params={"api_token": tok, "fmt": "json", "from": START},
                                timeout=120)
            r.raise_for_status()
            rows = r.json()
            db.execute("DELETE FROM splits WHERE code = ?", (code,))
            for x in rows:
                db.execute("INSERT OR REPLACE INTO splits VALUES (?,?,?,?)",
                           (code, x["date"], parse_ratio(x["split"]), x["split"]))
            db.execute("INSERT OR REPLACE INTO splits_status VALUES (?,?,?,?,?)",
                       (code, "ok", len(rows), None, now()))
        except Exception as e:
            log.warning("%s splits: %s", code, e)
            db.execute("INSERT OR REPLACE INTO splits_status VALUES (?,?,?,?,?)",
                       (code, "error", None, str(e)[:300], now()))
        if i % 200 == 0 or i == len(todo):
            db.commit()
            log.info("splits: %d/%d", i, len(todo))


def git_commit():
    sha = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--",
                            "scripts/build_sf1_extract.py"],
                           capture_output=True, text=True).stdout.strip()
    pushed = subprocess.run(["git", "-C", str(REPO), "branch", "-r", "--contains", sha],
                            capture_output=True, text=True).stdout.strip()
    if dirty or not pushed:
        sys.exit("commit and push build_sf1_extract.py before building")
    return sha


OUT_DDL = """
CREATE TABLE daily (code TEXT NOT NULL, date TEXT NOT NULL, op REAL, hi REAL, lo REAL,
    cl REAL, ac REAL, vo INTEGER, PRIMARY KEY (code, date)) WITHOUT ROWID;
CREATE TABLE splits (code TEXT NOT NULL, date TEXT NOT NULL, ratio REAL NOT NULL,
    PRIMARY KEY (code, date));
CREATE TABLE securities (code TEXT PRIMARY KEY, ticker TEXT NOT NULL, name TEXT,
    exchange TEXT, type TEXT, isin TEXT, listing TEXT, role TEXT NOT NULL,
    first_date TEXT, last_date TEXT, bars INTEGER, delisted INTEGER NOT NULL,
    delisting_date TEXT);
CREATE TABLE checks (check_name TEXT NOT NULL, subject TEXT, result TEXT NOT NULL,
    detail TEXT);
CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
"""


def cmd_build_start(a, db):
    sha = git_commit()
    codes = [t + ".US" for t in FARMER + BENCHMARKS]
    missing = [c for c in codes if not db.execute(
        "SELECT 1 FROM fetch_status WHERE code = ? AND status = 'ok' AND rows > 0", (c,)
    ).fetchone()]
    if missing:
        sys.exit(f"no bars yet for {missing}: run bars")
    out_path = Path(a.out).expanduser()
    if out_path.exists():
        sys.exit(f"{out_path} exists")
    out = sqlite3.connect(out_path)
    out.executescript(OUT_DDL)
    out.execute("ATTACH ? AS w", (str(Path(a.db_path).expanduser()),))
    q = ",".join("?" * len(codes))
    out.execute(f"INSERT INTO daily SELECT * FROM w.daily WHERE code IN ({q}) "
                "AND date BETWEEN ? AND ?", (*codes, START, END))
    out.execute(f"INSERT INTO splits SELECT code, date, ratio FROM w.splits "
                f"WHERE code IN ({q}) AND date BETWEEN ? AND ?", (*codes, START, END))
    for c in codes:
        s = out.execute("SELECT ticker, name, exchange, type, isin, listing "
                        "FROM w.symbols WHERE code = ?", (c,)).fetchone()
        if s is None:
            sys.exit(f"{c} not in EODHD's symbol lists")
        first, last, n = out.execute("SELECT min(date), max(date), count(*) FROM daily "
                              "WHERE code = ?", (c,)).fetchone()
        role = "farmer" if c[:-3] in FARMER else "benchmark"
        out.execute("INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (c, *s, role, first, last, n, int(s[5] == "delisted"), None))
    out.commit()
    out.execute("DETACH w")
    ok = run_start_checks(out)
    info = {"built_at": now(), "eodhd2_commit": sha, "request": "sf1 proposals/eodhd2-sf1.md",
            "part": "start: Farmer's 20, SPY/QQQ/RSP, securities (items 1, 6, 7)",
            "in_sample": f"{START}..{END}",
            "bars": "EODHD /api/eod as served, not padded; ac split- and dividend-adjusted; "
                    "vo split-adjusted (to the fetch date)",
            "lists_fetched_at": ";".join(f"{k}={v}" for k, v in db.execute(
                "SELECT listing, fetched_at FROM lists ORDER BY 1")),
            "bars_fetched": ";".join(db.execute(
                f"SELECT min(fetched_at) || '..' || max(fetched_at) FROM fetch_status "
                f"WHERE code IN ({q})", codes).fetchone()),
            **source_info("work_db", Path(a.db_path), "built by this script's lists/bars/"
                          "splits steps")}
    out.executemany("INSERT INTO extract_info VALUES (?,?)", sorted(info.items()))
    out.commit()
    out.execute("VACUUM")
    out.close()
    os.chmod(out_path, 0o444)
    print("checks:", "all passed" if ok else "FAILED (see checks table)")
    return 0 if ok else 1


def run_start_checks(out):
    rows, ok = [], True

    def add(name, subject, passed, detail):
        nonlocal ok
        ok &= passed
        rows.append((name, subject, "pass" if passed else "FAIL", detail))

    lo, hi = out.execute("SELECT min(date), max(date) FROM daily").fetchone()
    add("no hold-out dates", "daily", lo >= START and hi <= END, f"{lo}..{hi}")
    lo, hi = out.execute("SELECT min(date), max(date) FROM splits").fetchone()
    add("no hold-out dates", "splits", lo is None or (lo >= START and hi <= END), f"{lo}..{hi}")
    # trading days = AAPL's bars (it trades every session in range)
    days = [d for (d,) in out.execute("SELECT date FROM daily WHERE code='AAPL.US' ORDER BY 1")]
    idx = {d: i for i, d in enumerate(days)}
    expect_start = {"V": "2008-03-19", "MA": "2006-05-25", "META": "2012-05-18",
                    "TSLA": "2010-06-29"}   # listing dates
    for t in FARMER + BENCHMARKS:
        c = t + ".US"
        ds = [d for (d,) in out.execute("SELECT date FROM daily WHERE code=? ORDER BY 1", (c,))]
        first, last = ds[0], ds[-1]
        want = expect_start.get(t, "2006-01-03")
        gaps = [(x, y) for x, y in zip(ds, ds[1:]) if idx.get(y, 0) - idx.get(x, 0) > MAX_GAP]
        missing = [d for d in days if d >= first and d not in set(ds)]
        add("coverage", c, first <= want and last == END and not gaps,
            f"{first}..{last}, {len(ds)} bars, {len(missing)} sessions missing, "
            f"gaps>{MAX_GAP}: {gaps[:3]}")
    for t, d, ratio in SPLIT_CHECKS:
        c = t + ".US"
        prev = out.execute("SELECT cl, ac FROM daily WHERE code=? AND date<? ORDER BY date DESC "
                           "LIMIT 1", (c, d)).fetchone()
        cur = out.execute("SELECT cl, ac FROM daily WHERE code=? AND date=?", (c, d)).fetchone()
        cl_jump, ac_jump = prev[0] / cur[0], prev[1] / cur[1]
        add("split in cl, not ac", f"{c} {d} {ratio}:1",
            abs(cl_jump / ratio - 1) < 0.15 and abs(ac_jump - 1) < 0.15,
            f"cl {prev[0]}->{cur[0]} ({cl_jump:.2f}x), ac {prev[1]}->{cur[1]} ({ac_jump:.3f}x)")
    since = [d for d in days if d >= "2012-05-18"]
    nth = since[FARMER_DAYS - 1] if len(since) >= FARMER_DAYS else None
    add("Farmer's 3,175th day", "AAPL.US", nth is not None,
        f"{len(since)} AAPL bars 2012-05-18..{END}; day {FARMER_DAYS} is {nth}")
    out.executemany("INSERT INTO checks VALUES (?,?,?,?)", rows)
    for r in rows:
        print(*r, sep=" | ")
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["lists", "bars", "splits", "build-start"])
    ap.add_argument("--db-path", default=str(Path.home() / "data" / "sf1.db"))
    ap.add_argument("--universe", action="store_true")
    ap.add_argument("--codes", nargs="*")
    ap.add_argument("--out", default=str(Path.home() / "data" /
                                         f"sf1_start_{date.today().isoformat()}.db"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = connect(Path(a.db_path).expanduser())
    os.chmod(Path(a.db_path).expanduser(), 0o600)
    step = {"lists": cmd_lists, "bars": cmd_bars, "splits": cmd_splits,
            "build-start": cmd_build_start}[a.step]
    return step(a, db) or 0


if __name__ == "__main__":
    sys.exit(main())
