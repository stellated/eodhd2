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
    rank                  item 4's pool: per code and month end, the median real
                          dollar volume over 60 sessions (dv_month), then the top
                          1,000 per month end (pool, pool_duplicates)
    pool                  the top 1,000 again from dv_month (after a rule change)
    map                   item 2: each index membership span (index_membership_
                          <date>.db) mapped to the EODHD code(s) in force, by
                          session (membership, map_spans)
    build                 the full in-sample extract (items 1-4, 6-9): bars for
                          every pool and member code, pool, membership, IG,
                          bar_gaps, securities, checks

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
POOL_SIZE = 1000
WINDOW = 60          # sessions for the median dollar volume
ADR_RE = r"\b(ADR|ADS|American Depositary|Depositary)\b"
# EODHD types some warrants, units, rights and preferred or debt lines as
# Common Stock, sometimes with the stock's own bars (WFC-WS). A dash suffix
# is kept only as a share class letter (BRK-B, BF-B, RDS-A).
CLASS_RE = r"^[A-Z0-9]+(-[A-H])?$"
NOT_STOCK_RE = (r"(?i)\b(warrants?|wt|wts|rights?|rts|units? each|preferred|pfd|when issued)\b")


def not_stock(ticker, name):
    """Why a 'Common Stock' code isn't one, or None."""
    import re
    base = ticker.split("_old")[0]
    if not re.match(CLASS_RE, base):
        return f"ticker suffix ({ticker})"
    m = re.search(NOT_STOCK_RE, name or "")
    if m and m.start() > 0:   # not a name's first word (Preferred Apartment Communities)
        return "name says " + m.group(0).lower()
    return None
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
CREATE TABLE IF NOT EXISTS dv_month (code TEXT NOT NULL, month_end TEXT NOT NULL,
    median_dv REAL NOT NULL, traded INTEGER NOT NULL, window_sum REAL NOT NULL,
    PRIMARY KEY (code, month_end)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pool (month_end TEXT NOT NULL, rank INTEGER NOT NULL,
    code TEXT NOT NULL, median_dv REAL NOT NULL, traded INTEGER NOT NULL,
    PRIMARY KEY (month_end, rank));
CREATE TABLE IF NOT EXISTS membership (idx TEXT NOT NULL, member_id INTEGER NOT NULL,
    code TEXT NOT NULL, from_date TEXT NOT NULL, to_date TEXT NOT NULL, sessions INTEGER,
    basis TEXT NOT NULL, PRIMARY KEY (idx, member_id, from_date));
CREATE TABLE IF NOT EXISTS map_spans (idx TEXT NOT NULL, member_id INTEGER NOT NULL,
    ticker_now TEXT, name_now TEXT, from_date TEXT NOT NULL, to_date TEXT NOT NULL,
    sessions INTEGER NOT NULL, mapped INTEGER NOT NULL, codes TEXT, candidates TEXT,
    PRIMARY KEY (idx, member_id));
CREATE TABLE IF NOT EXISTS pool_excluded (code TEXT PRIMARY KEY, reason TEXT NOT NULL,
    months INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pool_duplicates (month_end TEXT NOT NULL, code TEXT NOT NULL,
    same_as TEXT NOT NULL, median_dv REAL NOT NULL, PRIMARY KEY (month_end, code));
CREATE TABLE IF NOT EXISTS split_volume (code TEXT NOT NULL, date TEXT NOT NULL,
    ratio REAL NOT NULL, bars_before INTEGER NOT NULL, bars_after INTEGER NOT NULL,
    step REAL, applied INTEGER NOT NULL, basis TEXT NOT NULL, PRIMARY KEY (code, date));
CREATE TABLE IF NOT EXISTS pool_implausible (month_end TEXT NOT NULL, code TEXT NOT NULL,
    median_dv REAL NOT NULL, ceiling REAL NOT NULL, PRIMARY KEY (month_end, code));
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


def sessions(db):
    """NYSE sessions in-sample: SPY's bar dates (SPY trades every session)."""
    return [d for (d,) in db.execute(
        "SELECT date FROM daily WHERE code = 'SPY.US' ORDER BY date")]


def month_ends(days):
    """Last session of each month with WINDOW sessions behind it (from 2006-03-31)."""
    ends = [d for d, nxt in zip(days, days[1:] + ["9999"]) if d[:7] != nxt[:7]]
    return [d for d in ends if days.index(d) >= WINDOW - 1]


def split_factors(dates, splits):
    """For each bar date, the product of split ratios dated after it (EODHD's
    split date is the ex-date, whose bar is already post-split)."""
    import numpy as np
    f = np.ones(len(dates))
    for sd, ratio in splits:
        if ratio > 0:
            f[np.asarray(dates) < sd] *= ratio
    return f


# Is EODHD's vo adjusted for a split? Not always (sf1's follow-up, 2027-01-02:
# SONG's 2012 vo is shares as traded despite four later reverse splits; so is
# E*TRADE's before its 2010 1-for-10). Across a split, cl steps by 1/ratio
# whatever vo does, so cl x vo (median of the STEP_BARS traded bars each side)
# keeps its level if vo is as traded, and steps by 1/ratio if vo is adjusted:
# step = log(after/before) / log(1/ratio), ~0 as traded, ~1 adjusted. Trading
# itself moves that median by tens of percent, and by more at the events that
# come with splits, so:
# - forward splits are always applied: EODHD adjusts them (AAPL, NVDA, BRK-B,
#   and NFLX/BKNG/KLAC/NOW after 2025-06-30, checked), and the liquid ones the
#   test calls as traded are trading surges after the split (BRK-B 0.43) or ADR
#   ratio changes. Wrongly applied, a forward split only lowers a code's figure;
# - reverse splits under TEST_MIN_RATIO are applied untested;
# - larger reverse splits are tested, and applied only if step >= STEP_ADJUSTED;
#   untestable ones (after 2025-06-30, or under STEP_MIN_BARS traded bars on a
#   side) are applied, as EODHD did for listed stocks after 2025-06-30 (LCID,
#   AMCR, checked);
# - then the ceiling: a reverse split is dropped while applying it puts the code
#   above the largest S&P 500 member's median_dv in a month while not itself an
#   index member (ceiling_guard). A code-month still above it is set aside from
#   the pool (pool_implausible): EODHD's prices are wrong there (prices at its
#   1,000,000 cap, a dead company's code carrying another price scale).
STEP_BARS, STEP_MIN_BARS = 20, 10
TEST_MIN_RATIO = 4
STEP_ADJUSTED = 0.5


def split_verdict(ratio, before, after):
    """(step, applied, basis) for one split; before/after: [(cl, vo)] traded bars."""
    import math
    import statistics as st
    step = None
    if ratio == 1:
        return None, 1, "ratio 1: no effect"
    if len(before) >= STEP_MIN_BARS and len(after) >= STEP_MIN_BARS:
        dvb = st.median(c * v for c, v in before)
        dva = st.median(c * v for c, v in after)
        step = math.log(dva / dvb) / math.log(1 / ratio)
    if ratio > 1:
        return step, 1, "forward: applied"
    if 1 / ratio < TEST_MIN_RATIO:
        return step, 1, "small reverse: applied untested"
    if step is None:
        return None, 1, "reverse, untestable: applied"
    return (step, 1, "reverse, tested: adjusted") if step >= STEP_ADJUSTED else \
        (step, 0, "reverse, tested: as traded")


def cmd_split_volume(db):
    """split_volume: every split of every code with bars, and whether to divide by it."""
    db.execute("DELETE FROM split_volume")
    spl = db.execute("SELECT s.code, s.date, s.ratio FROM splits s "
                     "WHERE s.ratio > 0 "
                     "AND s.code IN (SELECT code FROM fetch_status WHERE rows > 0) "
                     "ORDER BY s.code, s.date").fetchall()
    out = []
    for code, sd, r in spl:
        before = db.execute("SELECT cl, vo FROM daily WHERE code = ? AND date < ? AND vo > 0 "
                            "AND cl > 0 ORDER BY date DESC LIMIT ?",
                            (code, sd, STEP_BARS)).fetchall()
        after = db.execute("SELECT cl, vo FROM daily WHERE code = ? AND date >= ? AND vo > 0 "
                           "AND cl > 0 ORDER BY date LIMIT ?", (code, sd, STEP_BARS)).fetchall()
        step, applied, basis = split_verdict(r, before, after)
        out.append((code, sd, r, len(before), len(after), step, applied, basis))
    db.executemany("INSERT INTO split_volume VALUES (?,?,?,?,?,?,?,?)", out)
    db.commit()


def code_dv(db, code, days, pos, ends, end_pos):
    """[(code, month_end, median_dv, traded, window_sum)] with the applied splits."""
    import numpy as np
    import pandas as pd
    bars = db.execute("SELECT date, cl, vo FROM daily WHERE code = ? ORDER BY date",
                      (code,)).fetchall()
    spl = db.execute("SELECT date, ratio FROM split_volume WHERE code = ? AND applied = 1",
                     (code,)).fetchall()
    dates = [b[0] for b in bars]
    cl = np.array([b[1] or 0.0 for b in bars], dtype=float)
    vo = np.array([b[2] or 0 for b in bars], dtype=float)
    dv = cl * vo / split_factors(dates, spl)
    idx = pos.get_indexer(dates)
    full = np.zeros(len(days))
    full[idx[idx >= 0]] = dv[idx >= 0]
    s = pd.Series(full)
    med = s.rolling(WINDOW).median().to_numpy()[end_pos]
    traded = (s > 0).astype(int).rolling(WINDOW).sum().to_numpy()[end_pos]
    tot = s.rolling(WINDOW).sum().to_numpy()[end_pos]
    return [(code, e, float(m), int(t), float(w))
            for e, m, t, w in zip(ends, med, traded, tot) if m > 0], int((idx < 0).sum())


def ceiling(db):
    """({month_end: the largest S&P 500 member's median_dv}, {(code, month_end)} of
    index members). A member may exceed the ceiling (TSLA out-traded every S&P 500
    member in 2020, in the Nasdaq-100 only); nothing else may."""
    ceil = dict(db.execute(
        "SELECT d.month_end, max(d.median_dv) FROM dv_month d JOIN membership m "
        "ON m.code = d.code AND m.idx = 'spx' AND d.month_end BETWEEN m.from_date "
        "AND m.to_date GROUP BY d.month_end"))
    members = set(db.execute(
        "SELECT DISTINCT d.code, d.month_end FROM dv_month d JOIN membership m "
        "ON m.code = d.code AND d.month_end BETWEEN m.from_date AND m.to_date"))
    return ceil, members


def above(ceil, members, code, e, m):
    return m > ceil.get(e, float("inf")) and (code, e) not in members


def ceiling_guard(db, days, pos, ends, end_pos):
    """Drop applied reverse splits, smallest ratio first, while a code has a month
    above the ceiling; the ceiling is recomputed until nothing changes."""
    for _ in range(5):
        ceil, members = ceiling(db)
        if not ceil:
            log.warning("ceiling: no membership in the work db (run map): not applied")
            return
        over = sorted({c for c, e, m in db.execute(
            "SELECT code, month_end, median_dv FROM dv_month") if above(ceil, members, c, e, m)})
        if not over:
            return
        changed = 0
        for code in over:
            while True:
                bad = [e for c, e, m, t, w in code_dv(db, code, days, pos, ends, end_pos)[0]
                       if above(ceil, members, c, e, m)]
                if not bad:
                    break
                cand = db.execute("SELECT date, ratio FROM split_volume WHERE code = ? "
                                  "AND applied = 1 AND ratio < 1 AND date > ? "
                                  "ORDER BY ratio, date LIMIT 1",
                                  (code, min(bad))).fetchone()
                if not cand:
                    log.info("ceiling: %s above it in %d months with no reverse split left "
                             "to drop", code, len(bad))
                    break
                db.execute("UPDATE split_volume SET applied = 0, basis = basis || "
                           "'; dropped: above the ceiling' WHERE code = ? AND date = ?",
                           (code, cand[0]))
                changed += 1
            db.execute("DELETE FROM dv_month WHERE code = ?", (code,))
            db.executemany("INSERT INTO dv_month VALUES (?,?,?,?,?)",
                           code_dv(db, code, days, pos, ends, end_pos)[0])
        db.commit()
        log.info("ceiling: %d codes above it, %d reverse splits dropped", len(over), changed)
        if not changed:
            return


def cmd_rank(a, db):
    """Median real dollar volume (cl x vo / later split ratios: price and shares
    as traded) over the WINDOW sessions to each month end, a session without a
    bar counting as zero; then the top POOL_SIZE Common Stocks per month end."""
    import pandas as pd
    days = sessions(db)
    ends = month_ends(days)
    pos = pd.Index(days)
    end_pos = pos.get_indexer(ends)
    codes = [c for (c,) in db.execute(
        "SELECT f.code FROM fetch_status f JOIN symbols s ON s.code = f.code "
        "WHERE f.rows > 0 AND s.type = 'Common Stock' ORDER BY f.code")]
    unsplit = [c for (c,) in db.execute(
        "SELECT code FROM splits_status WHERE status != 'ok'")]
    log.info("rank: %d codes, %d month ends %s..%s; no splits record for %s",
             len(codes), len(ends), ends[0], ends[-1], unsplit)
    cmd_split_volume(db)
    db.execute("DELETE FROM dv_month")
    off_calendar = 0
    for i, code in enumerate(codes, 1):
        rows, off = code_dv(db, code, days, pos, ends, end_pos)
        off_calendar += off
        db.executemany("INSERT INTO dv_month VALUES (?,?,?,?,?)", rows)
        if i % 2000 == 0 or i == len(codes):
            db.commit()
            log.info("rank: %d/%d codes", i, len(codes))
    log.info("rank: %d bars on dates that aren't SPY sessions (ignored)", off_calendar)
    ceiling_guard(db, days, pos, ends, end_pos)
    for basis, n in db.execute("SELECT basis, count(*) FROM split_volume GROUP BY 1 ORDER BY 1"):
        log.info("split_volume: %s: %d", basis, n)
    # The pool. One company under two codes (identical bars) is ranked once:
    # the current listing over a delisted one, a plain code over an _old one.
    pool_select(db, ends)


def pool_select(db, ends):
    db.execute("DELETE FROM pool")
    db.execute("DELETE FROM pool_duplicates")
    db.execute("DELETE FROM pool_excluded")
    db.execute("DELETE FROM pool_implausible")
    ceil, members = ceiling(db)
    listing = dict(db.execute("SELECT code, listing FROM symbols"))
    why = {c: not_stock(t, n) for c, t, n in db.execute("SELECT code, ticker, name FROM symbols")}
    excluded = {}
    for e in ends:
        cand = []
        for c, m, t, w in db.execute("SELECT code, median_dv, traded, window_sum FROM dv_month "
                                     "WHERE month_end = ? ORDER BY median_dv DESC", (e,)):
            if why.get(c):
                excluded[c] = excluded.get(c, 0) + 1
                continue
            if above(ceil, members, c, e, m):
                db.execute("INSERT INTO pool_implausible VALUES (?,?,?,?)", (e, c, m, ceil[e]))
                continue
            cand.append((c, m, t, w))
            if len(cand) >= POOL_SIZE + 200:
                break
        groups = {}
        for c, m, t, w in cand:
            groups.setdefault((round(m, 2), t, round(w)), []).append(c)
        keep = []
        for c, m, t, w in cand:
            g = groups[(round(m, 2), t, round(w))]
            best = min(g, key=lambda x: (listing.get(x) != "current", "_old" in x, x))
            if c == best:
                keep.append((c, m, t))
            else:
                db.execute("INSERT INTO pool_duplicates VALUES (?,?,?,?)", (e, c, best, m))
        if len(keep) < POOL_SIZE:
            sys.exit(f"{e}: only {len(keep)} codes ranked")
        db.executemany("INSERT INTO pool VALUES (?,?,?,?,?)",
                       [(e, r, c, m, t) for r, (c, m, t) in enumerate(keep[:POOL_SIZE], 1)])
    db.executemany("INSERT INTO pool_excluded VALUES (?,?,?)",
                   [(c, why[c], k) for c, k in sorted(excluded.items())])
    db.commit()
    n, codes_ever = db.execute("SELECT count(*), count(DISTINCT code) FROM pool").fetchone()
    nd = db.execute("SELECT count(*) FROM pool_duplicates").fetchone()[0]
    ni, ci = db.execute("SELECT count(*), count(DISTINCT code) FROM pool_implausible").fetchone()
    log.info("pool: %d rows, %d codes ever ranked, %d duplicate rows set aside, %d rows "
             "(%d codes) above the ceiling set aside", n, codes_ever, nd, ni, ci)


NAME_DROP = {"inc", "corp", "corporation", "co", "company", "companies", "cos", "ltd",
             "plc", "the", "group", "holdings", "holding", "sa", "nv", "llc", "lp", "de",
             "class", "a", "b", "c", "new", "limited", "incorporated", "trust"}


def name_words(name):
    """A company name's significant words: lowercased, accents and dots gone
    (C.R. Bard Inc -> cr, bard; Estée -> estee)."""
    import re
    import unicodedata
    if not name:
        return []
    n = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    n = re.sub(r"[.'\u2019]", "", n.replace("&", " and "))
    return [w for w in re.split(r"[^a-z0-9]+", n) if w and w not in NAME_DROP]


def name_key(name):
    return tuple(name_words(name)[:2])


def names_match(a, b):
    """Strict: the first two significant words agree (one, if either name has one)."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return False
    if len(ka) == 1 or len(kb) == 1:
        return ka[0] == kb[0]
    return ka == kb


def names_exact(a, b):
    """For a code found by name alone: every significant word agrees
    (Gap = The Gap, Inc.; Goodrich Corporation != Goodrich Petroleum Corp)."""
    wa, wb = name_words(a), name_words(b)
    return bool(wa) and wa == wb


def names_close(a, b):
    """Looser, for a code under one of the span's own tickers: compacted names
    share a 5-letter start (D. R. Horton, Amazon.com), the names share a word of
    4+ letters (Marsh McLennan), or one is the other's initials (IBM)."""
    wa, wb = name_words(a), name_words(b)
    if not wa or not wb:
        return False
    ca, cb = "".join(wa), "".join(wb)
    k = min(5, len(ca), len(cb))
    if ca[:k] == cb[:k] and (k >= 4 or ca == cb):
        return True
    if {w for w in wa if len(w) >= 4} & {w for w in wb if len(w) >= 4}:
        return True
    ia, ib = "".join(w[0] for w in wa), "".join(w[0] for w in wb)
    return ca == ib or cb == ia or (len(ia) >= 3 and ia == ib)


GAP_FILL_MIN = 10   # sessions

# Spans whose EODHD codes the name rules can't confirm, or confirm wrongly,
# checked by hand (2026-12-31): (index, ticker_now[, name_now]) -> the only
# codes used.
MAP_OVERRIDE = {
    ("spx", "AIV"): ["AIV.US"],        # Aimco = Apartment Investment and Management
    ("spx", "TSS"): ["TSS.US"],        # TSYS = Total System Services
    ("spx", "PCG"): ["PCG.US"],        # PG&E Corp
    ("spx", "CNX"): ["CNX.US"],        # Consol Energy, renamed CNX Resources 2017
    ("ndx", "MYL"): ["MYL.US"],        # Mylan's bars (EODHD names the code Viatris)
    ("spx", "ATI"): ["ATI.US"],        # Allegheny Technologies, now ATI Inc.
    ("spx", "BEAM"): ["FO.US", "BEAM_old.US"],   # Fortune Brands, renamed Beam 2011-10-04
    ("spx", "JCP"): ["JCP.US"],
    ("spx", "WAB"): ["WAB.US"],        # Wabtec = Westinghouse Air Brake Technologies
    ("spx", "ODP"): ["ODP.US"],        # Office Depot, now ODP Corp
    ("spx", "KFT"): ["KFT.US"],        # not KRFT, the 2012 spin-off
    ("spx", "SAI"): ["LDOS.US"],       # old SAIC, renamed Leidos 2013-09
    ("spx", "WB"): ["WB_old1.US"],     # Wachovia's series (EODHD names it First Union)
    ("spx", "FRE"): ["FMCC.US"],       # Freddie Mac
    ("ndx", "UAUA"): ["UAL.US"],       # UAL Corp from its 2006 emergence
    ("ndx", "ARM"): ["ARM.US"],        # the ADS
    ("spx", "SE"): ["SE_old.US"],      # Spectra Energy Corp, not SEP (its partnership)
    ("spx", "ABS"): ["ABS_old.US"],    # the old Albertsons, to its 2006 break-up
    ("ndx", "MSTR"): ["MSTR.US"],      # the common, not MCSAP
    ("ndx", "NLTI"): ["NTLI.US", "VMED.US"],   # NTL (Wikipedia: NLTI), renamed Virgin Media 2007
    ("spx", "NYX"): ["NYX_old.US", "NYX.US"],   # NYX_old is NYSE Euronext's full series
    # No change-table rows for MeadWestvaco -> WestRock (2015) -> Smurfit
    # WestRock (2024): the span stands for the line
    ("spx", "SW"): ["MWV.US", "WRK.US", "SW.US"],
    ("spx", "MWW"): ["MWW.US"],        # Monster Worldwide (MNST was its ticker to 2008)
    ("spx", "CTX"): ["CTX_old2.US"],   # Centex, not PulteGroup (its 2009 acquirer)
    ("spx", "RDC"): ["RDC.US"],        # Rowan, not Valaris (Ensco's line)
    ("spx", "TFCFA"): ["TFCFA.US"],
    ("spx", "DV"): ["CVSA.US"],        # DeVry's full series (now Covista)
    ("ndx", "RIMM"): ["BB.US"],        # Research in Motion, renamed BlackBerry
    ("ndx", "HANS"): ["MNST.US"],      # Hansen Natural, renamed Monster Beverage
    ("spx", "WFR"): ["SUNE_old.US"],   # MEMC, renamed SunEdison
    ("spx", "Q", "QuintilesIMS"): ["IQV.US"],   # renamed IQVIA
    ("spx", "DWDP"): ["DWDP.US"],      # DowDuPont
    ("ndx", "DISCK"): ["DISCK.US"],    # class C only, from its 2008 issue
    # News Corp class A to 2013, then 21st Century Fox class A, then Fox Corp
    ("ndx", "FOXA"): ["TFCFA.US", "FOXA.US"],
}


def cmd_map(a, db):
    """Each span's sessions, 2006-01-03..2025-06-30, assigned to an EODHD code
    whose name matches the span's and which has a bar that session.
    Candidates: the span's tickers (today's, as added, as removed; a class dot
    as EODHD's dash), their _old series, the tickers of other spans for the
    same Wikipedia article, and codes whose name matches. A session no
    candidate has a bar for stays unmapped (bar_gaps at build)."""
    import re

    import numpy as np
    days = sessions(db)
    pos = {d: i for i, d in enumerate(days)}
    db.execute("ATTACH ? AS m", (str(Path(a.membership_db).expanduser()),))
    spans = db.execute(
        "SELECT idx, member_id, ticker_now, name_now, article, added_as, added_name, "
        "removed_as, removed_name, coalesce(start_date, '0'), coalesce(end_date, '9') "
        "FROM m.spans WHERE coalesce(start_date, '0') <= ? AND coalesce(end_date, '9') > ? "
        "ORDER BY idx, member_id", (END, START)).fetchall()
    by_article = {}
    for r in db.execute("SELECT article, ticker_now, added_as, removed_as FROM m.spans"):
        by_article.setdefault(r[0], set()).update(t for t in r[1:] if t)
    fetched = {c for (c,) in db.execute("SELECT code FROM fetch_status WHERE rows > 0")}
    names = {c: n for c, n in db.execute("SELECT code, name FROM symbols") if c in fetched}
    by_key = {}
    for c, n in names.items():
        by_key.setdefault(name_key(n)[:1], []).append(c)
    bar_cache = {}

    def bars_of(code):
        if code not in bar_cache:
            v = np.zeros(len(days), dtype=bool)
            for (d,) in db.execute("SELECT date FROM daily WHERE code = ?", (code,)):
                if d in pos:
                    v[pos[d]] = True
            bar_cache[code] = v
        return bar_cache[code]

    db.execute("DELETE FROM membership")
    db.execute("DELETE FROM map_spans")
    for (idx, mid, tnow, nnow, article, aas, aname, ras, rname, sd, ed) in spans:
        span_names = [n for n in (nnow, aname, rname, article) if n]
        lo = next(i for i, d in enumerate(days) if d >= max(sd, START))
        hi = next((i for i, d in enumerate(days) if d >= ed), len(days))   # exclusive
        if hi <= lo:
            continue
        tickers = {t.strip(" |") for t in (tnow, aas, ras) if t} | by_article.get(article, set())
        cands = set()
        for t in tickers:
            base = t.strip(" |").replace(".", "-")
            cands.update(c for c in fetched
                         if re.fullmatch(re.escape(base) + r"(\d+|_old\d*)?\.US", c))
        for n in span_names:
            cands.update(c for c in by_key.get(name_key(n)[:1], []) if names_exact(names[c], n))
        own = {t.strip(" |").replace(".", "-") for t in (tnow, aas, ras) if t}

        def is_own(c):   # a span ticker, its _old series, or EODHD's GAS1/LIFE2 form
            root = c.split(".")[0].split("_old")[0]
            return any(re.fullmatch(re.escape(t) + r"\d*", root) for t in own)

        def fits(c):
            m = names_close if is_own(c) else names_exact
            # Another ticker of the article must match the span's own names, not
            # just the article's title (a redirect can lead to an acquirer)
            names_for = (span_names if is_own(c) or m is names_exact
                         else [n for n in (nnow, aname, rname) if n])
            return c in (forced or ()) or any(m(names.get(c), n) for n in names_for)
        forced = MAP_OVERRIDE.get((idx, tnow, nnow), MAP_OVERRIDE.get((idx, tnow)))
        if forced:
            cands = set(forced)
        good = sorted((c for c in cands if fits(c)),
                      key=lambda c: (not is_own(c), -int(bars_of(c)[lo:hi].sum()),
                                     "_old" in c, c))
        owner = np.full(hi - lo, -1)

        def fill_between():
            # A session without a bar between two of one code's bars is that
            # code's (a halt or a missing day, not a change of code)
            last = -1
            for i in range(hi - lo):
                if owner[i] >= 0:
                    if last >= 0 and owner[last] == owner[i]:
                        owner[last + 1:i] = owner[i]
                    last = i

        # Tier 0: the span's own tickers (and hand-checked codes)
        for k, c in enumerate(good):
            if forced or is_own(c):
                owner[(owner < 0) & bars_of(c)[lo:hi]] = k
        fill_between()
        # Tier 1 (other tickers of the article, codes found by name): only runs
        # of more than GAP_FILL_MIN unmapped sessions, so never the days between
        # a delisting and the index removal
        runs = np.zeros(hi - lo, dtype=bool)
        i = 0
        while i < hi - lo:
            if owner[i] < 0:
                j = i
                while j < hi - lo and owner[j] < 0:
                    j += 1
                runs[i:j] = (j - i) > GAP_FILL_MIN
                i = j
            else:
                i += 1
        for k, c in enumerate(good):
            if not (forced or is_own(c)):
                owner[runs & (owner < 0) & bars_of(c)[lo:hi]] = k
        fill_between()
        segs, start = [], 0
        for i in range(1, hi - lo + 1):
            if i == hi - lo or owner[i] != owner[start]:
                if owner[start] >= 0:
                    c = good[owner[start]]
                    basis = ("hand-checked" if c in (forced or ())
                             else "_old series" if "_old" in c
                             else "ticker" if is_own(c) else "name")
                    segs.append((idx, mid, c, days[lo + start],
                                 days[lo + i] if lo + i < len(days) else "2025-07-01",
                                 i - start, basis))
                start = i
        db.executemany("INSERT INTO membership VALUES (?,?,?,?,?,?,?)", segs)
        mapped = int((owner >= 0).sum())
        db.execute("INSERT INTO map_spans VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (idx, mid, tnow, nnow, days[lo], days[hi] if hi < len(days) else "2025-07-01",
                    hi - lo, mapped, ",".join(sorted({s[2] for s in segs})),
                    ",".join(sorted(cands))))
    db.commit()
    n, full, sess, mapped = db.execute(
        "SELECT count(*), sum(mapped = sessions), sum(sessions), sum(mapped) FROM map_spans"
    ).fetchone()
    log.info("map: %d spans, %d fully mapped; %d of %d span-sessions mapped",
             n, full, mapped, sess)


FULL_DDL = """
CREATE TABLE daily (code TEXT NOT NULL, date TEXT NOT NULL, op REAL, hi REAL, lo REAL,
    cl REAL, ac REAL, vo INTEGER, PRIMARY KEY (code, date)) WITHOUT ROWID;
CREATE TABLE splits (code TEXT NOT NULL, date TEXT NOT NULL, ratio REAL NOT NULL,
    PRIMARY KEY (code, date));
CREATE TABLE securities (code TEXT PRIMARY KEY, ticker TEXT NOT NULL, name TEXT,
    exchange TEXT, type TEXT, isin TEXT, listing TEXT, roles TEXT NOT NULL,
    first_date TEXT, last_date TEXT, bars INTEGER, delisted INTEGER NOT NULL,
    delisting_date TEXT, adr INTEGER NOT NULL, ac_capped INTEGER NOT NULL,
    price_jumps INTEGER NOT NULL);
CREATE TABLE pool (month_end TEXT NOT NULL, rank INTEGER NOT NULL, code TEXT NOT NULL,
    median_dv REAL NOT NULL, traded INTEGER NOT NULL, PRIMARY KEY (month_end, rank));
CREATE TABLE split_volume (code TEXT NOT NULL, date TEXT NOT NULL, ratio REAL NOT NULL,
    bars_before INTEGER NOT NULL, bars_after INTEGER NOT NULL, step REAL,
    applied INTEGER NOT NULL, basis TEXT NOT NULL, PRIMARY KEY (code, date));
CREATE TABLE pool_implausible (month_end TEXT NOT NULL, code TEXT NOT NULL,
    median_dv REAL NOT NULL, ceiling REAL NOT NULL, PRIMARY KEY (month_end, code));
CREATE TABLE pool_duplicates (month_end TEXT NOT NULL, code TEXT NOT NULL,
    same_as TEXT NOT NULL, median_dv REAL NOT NULL, PRIMARY KEY (month_end, code));
CREATE TABLE pool_excluded (code TEXT PRIMARY KEY, reason TEXT NOT NULL,
    months INTEGER NOT NULL);
CREATE TABLE membership (idx TEXT NOT NULL, member_id INTEGER NOT NULL, code TEXT NOT NULL,
    from_date TEXT NOT NULL, to_date TEXT NOT NULL, sessions INTEGER NOT NULL,
    basis TEXT NOT NULL, reliable INTEGER NOT NULL, PRIMARY KEY (idx, member_id, from_date));
CREATE TABLE membership_spans (idx TEXT NOT NULL, member_id INTEGER NOT NULL,
    ticker_now TEXT, name_now TEXT, article TEXT, added_as TEXT, added_name TEXT,
    removed_as TEXT, removed_name TEXT, start_basis TEXT, end_basis TEXT,
    from_date TEXT NOT NULL, to_date TEXT NOT NULL, sessions INTEGER NOT NULL,
    mapped INTEGER NOT NULL, codes TEXT, PRIMARY KEY (idx, member_id));
CREATE TABLE membership_coverage (idx TEXT PRIMARY KEY, table_starts TEXT,
    reliable_from TEXT, basis TEXT);
CREATE TABLE bar_gaps (source TEXT NOT NULL, member_id INTEGER, code TEXT, month_end TEXT,
    from_date TEXT NOT NULL, to_date TEXT NOT NULL, sessions INTEGER NOT NULL,
    reason TEXT NOT NULL);
CREATE TABLE ig (code TEXT NOT NULL, ig_code TEXT NOT NULL, renamed_on TEXT,
    download_date TEXT NOT NULL, source_modified TEXT, description TEXT,
    new_positions TEXT, shortable TEXT, guaranteed_stop_premium TEXT, borrow_rate TEXT,
    tier1_limit INTEGER, tier1_rate REAL, PRIMARY KEY (code, download_date));
CREATE TABLE checks (check_name TEXT NOT NULL, subject TEXT, result TEXT NOT NULL,
    detail TEXT);
CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
"""


def cmd_build(a, db):
    """The full extract. Everything in it is dated 2006-01-01..2025-06-30
    (membership to_date is inclusive); later dates appear only as metadata
    (extract_info, and ig.renamed_on, an alias's effective date)."""
    import re
    sha = git_commit()
    out_path = Path(a.out).expanduser()
    if out_path.exists():
        sys.exit(f"{out_path} exists")
    days = sessions(db)
    pos = {d: i for i, d in enumerate(days)}
    mdb = Path(a.membership_db).expanduser()
    rdb = Path(a.refdata_db).expanduser()
    db.execute("ATTACH ? AS m", (str(mdb),))
    base = [t + ".US" for t in FARMER + BENCHMARKS]
    pool_codes = {c for (c,) in db.execute("SELECT DISTINCT code FROM pool")}
    mem_codes = {c for (c,) in db.execute("SELECT DISTINCT code FROM membership")}
    codes = sorted(set(base) | pool_codes | mem_codes)
    out = sqlite3.connect(out_path)
    out.executescript(FULL_DDL)
    out.execute("ATTACH ? AS w", (str(Path(a.db_path).expanduser()),))
    out.execute("CREATE TEMP TABLE want (code TEXT PRIMARY KEY)")
    out.executemany("INSERT INTO want VALUES (?)", [(c,) for c in codes])
    out.execute("INSERT INTO daily SELECT d.* FROM w.daily d JOIN want USING (code) "
                "WHERE d.date BETWEEN ? AND ?", (START, END))
    out.execute("INSERT INTO splits SELECT s.code, s.date, s.ratio FROM w.splits s "
                "JOIN want USING (code) WHERE s.date BETWEEN ? AND ?", (START, END))
    out.execute("INSERT INTO pool SELECT * FROM w.pool")
    out.execute("INSERT INTO pool_duplicates SELECT * FROM w.pool_duplicates")
    out.execute("INSERT INTO pool_excluded SELECT * FROM w.pool_excluded")
    out.execute("INSERT INTO pool_implausible SELECT * FROM w.pool_implausible")
    # in-sample splits only; later splits' verdicts stay in the work db
    out.execute("INSERT INTO split_volume SELECT v.* FROM w.split_volume v JOIN want USING "
                "(code) WHERE v.date BETWEEN ? AND ?", (START, END))
    # membership: inclusive end, split at each index's reliable-from date
    reliable = dict(db.execute("SELECT idx, reliable_from FROM m.coverage"))
    prev_day = {d: days[i - 1] for i, d in enumerate(days) if i}
    for idx, mid, code, f, t, n, basis in db.execute(
            "SELECT idx, member_id, code, from_date, to_date, sessions, basis "
            "FROM membership ORDER BY idx, member_id, from_date"):
        last = prev_day.get(t, days[-1]) if t != "2025-07-01" else days[-1]
        r = reliable[idx]
        parts = [(f, last)] if not (f < r <= last) else [(f, prev_day[min(d for d in days
                                                                          if d >= r)]),
                                                         (min(d for d in days if d >= r), last)]
        for pf, pl in parts:
            out.execute("INSERT INTO membership VALUES (?,?,?,?,?,?,?,?)",
                        (idx, mid, code, pf, pl, pos[pl] - pos[pf] + 1, basis,
                         int(pf >= r)))
    for row in db.execute(
            "SELECT s.idx, s.member_id, s.ticker_now, s.name_now, s.article, s.added_as, "
            "s.added_name, s.removed_as, s.removed_name, s.start_basis, s.end_basis, "
            "ms.from_date, ms.to_date, ms.sessions, ms.mapped, ms.codes "
            "FROM map_spans ms JOIN m.spans s USING (idx, member_id) ORDER BY 1, 2"):
        row = list(row)
        row[12] = prev_day.get(row[12], days[-1]) if row[12] != "2025-07-01" else days[-1]
        out.execute("INSERT INTO membership_spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    row)
    out.executemany("INSERT INTO membership_coverage VALUES (?,?,?,?)", db.execute(
        "SELECT idx, table_starts, reliable_from, basis FROM m.coverage"))
    build_bar_gaps(out, db, days, pos)
    # securities
    roles = {}
    for c in base:
        roles.setdefault(c, set()).add("farmer" if c[:-3] in FARMER else "benchmark")
    for c in pool_codes:
        roles.setdefault(c, set()).add("pool")
    for idx, c in db.execute("SELECT DISTINCT idx, code FROM membership"):
        roles.setdefault(c, set()).add(idx)
    for c in codes:
        s = db.execute("SELECT ticker, name, exchange, type, isin, listing FROM symbols "
                       "WHERE code = ?", (c,)).fetchone()
        first, last, n = out.execute("SELECT min(date), max(date), count(*) FROM daily "
                                     "WHERE code = ?", (c,)).fetchone()
        adr = int(bool(s[1] and re.search(ADR_RE, s[1], re.I)))
        capped = out.execute("SELECT count(*) FROM daily WHERE code = ? AND ac >= ?",
                             (c, AC_CAP)).fetchone()[0]
        out.execute("INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (c, *s, ",".join(sorted(roles[c])), first, last, n,
                     int(s[5] == "delisted"), None, adr, capped, price_jumps(out, c)))
    # IG: snapshots generated and downloaded on or before END
    out.execute("ATTACH ? AS r", (str(rdb),))
    out.execute("INSERT INTO ig SELECT g.code, g.ig_code, g.renamed_on, g.download_date, "
                "g.source_modified, g.description, g.new_positions, g.shortable, "
                "g.guaranteed_stop_premium, g.borrow_rate, g.tier1_limit, g.tier1_rate "
                "FROM r.ig_margins_resolved g JOIN want USING (code) "
                "WHERE g.download_date <= ? AND g.source_modified <= ? "
                # a row found through an alias only if the alias is a pure rename: a
                # merger alias would give another company's row (AMWD's for MBC)
                "AND (g.renamed_on IS NULL OR EXISTS (SELECT 1 FROM r.ticker_aliases a "
                "WHERE a.ratio = 1 AND a.cash_price IS NULL AND ((a.old_code = g.ig_code AND "
                "a.new_code = g.code) OR (a.old_code = g.code AND a.new_code = g.ig_code))))",
                (END, END))
    out.commit()
    out.execute("DETACH r")
    out.execute("DETACH w")
    ok = run_start_checks(out) & run_full_checks(out, days)
    info = {"built_at": now(), "eodhd2_commit": sha, "request": "sf1 proposals/eodhd2-sf1.md",
            "part": "full in-sample: items 1-4, 6-9 (item 5, market cap, isn't on our plan); "
                    "pool rebuilt for the follow-up of 2027-01-02 (dollar volume)",
            "in_sample": f"{START}..{END}",
            "bars": "EODHD /api/eod as served, not padded; ac split- and dividend-adjusted; "
                    "vo split-adjusted (to the fetch date)",
            "pool_rule": f"each month end from 2006-03-31: top {POOL_SIZE} EODHD Common Stocks "
                         f"(current and delisted lists, any exchange; warrants, units, rights, "
                         f"preferred lines out, see pool_excluded) by median real dollar volume "
                         f"over {WINDOW} sessions, a session without a bar counting as zero; "
                         "real dollar volume = cl x vo / product of the later split ratios "
                         "EODHD's vo is adjusted for (split_volume: forward splits always; "
                         "reverse splits of 4:1 or more only if the volume steps across them, "
                         "and not if that puts the code above the largest S&P 500 member's "
                         "figure while not an index member itself); a code-month still above "
                         "that is set aside (pool_implausible); identical series ranked once "
                         "(pool_duplicates)",
            "sessions": "SPY's bar dates (4,903 sessions 2006-01-03..2025-06-30)",
            "lists_fetched_at": ";".join(f"{k}={v}" for k, v in db.execute(
                "SELECT listing, fetched_at FROM lists ORDER BY 1")),
            "bars_fetched": db.execute("SELECT min(fetched_at) || '..' || max(fetched_at) "
                                       "FROM fetch_status").fetchone()[0],
            "splits_fetched": db.execute("SELECT min(fetched_at) || '..' || max(fetched_at) "
                                         "FROM splits_status").fetchone()[0],
            "splits_missing": ",".join(c for (c,) in db.execute(
                "SELECT code FROM splits_status WHERE status != 'ok'")) + " (EODHD 404; "
                "taken as no splits)",
            **source_info("work_db", Path(a.db_path), "built by this script's lists/bars/"
                          "splits/rank/map steps"),
            **source_info("membership_db", mdb, "scripts/build_index_membership.py, "
                          "delivered 2026-12-28"),
            **source_info("refdata_db", rdb, a.refdata_origin)}
    out.executemany("INSERT INTO extract_info VALUES (?,?)", sorted(info.items()))
    out.commit()
    out.execute("VACUUM")
    out.close()
    os.chmod(out_path, 0o444)
    print("checks:", "all passed" if ok else "FAILED (see checks table)")
    return 0 if ok else 1


AC_CAP = 999999.9999   # EODHD's largest ac: an adjustment that overflowed
JUMP = 10              # a one-day close move this size either way, not a split


def price_jumps(out, code):
    """One-day close moves of JUMP x or more either way that no split on that date
    explains: a price-scale change in EODHD's series, or a split it didn't record."""
    spl = dict(out.execute("SELECT date, ratio FROM splits WHERE code = ?", (code,)))
    n, prev = 0, None
    for d, cl in out.execute("SELECT date, cl FROM daily WHERE code = ? AND cl > 0 "
                             "ORDER BY date", (code,)):
        if prev is not None:
            f = prev / cl / spl.get(d, 1)
            n += f >= JUMP or f <= 1 / JUMP
        prev = cl
    return n


def build_bar_gaps(out, db, days, pos):
    """Item 9: runs of sessions where a member or pool code has no bar."""
    import numpy as np
    bar_cache = {}

    def bars_of(code):
        if code not in bar_cache:
            v = np.zeros(len(days), dtype=bool)
            for (d,) in out.execute("SELECT date FROM daily WHERE code = ?", (code,)):
                v[pos[d]] = True
            bar_cache[code] = v
        return bar_cache[code]

    def runs(mask, lo):
        i, n = 0, len(mask)
        while i < n:
            if mask[i]:
                j = i
                while j < n and mask[j]:
                    j += 1
                yield lo + i, lo + j - 1
                i = j
            else:
                i += 1

    rows = []
    for idx, mid, f, t, n in out.execute(
            "SELECT idx, member_id, from_date, to_date, sessions FROM membership_spans"):
        lo, hi = pos[f], pos[t]
        mapped = np.zeros(hi - lo + 1, dtype=bool)
        segs = out.execute("SELECT code, from_date, to_date FROM membership WHERE idx = ? "
                           "AND member_id = ?", (idx, mid)).fetchall()
        for code, sf, st in segs:
            a, b = pos[sf] - lo, pos[st] - lo
            mapped[a:b + 1] = True
            nobar = ~bars_of(code)[pos[sf]:pos[st] + 1]
            for r0, r1 in runs(nobar, pos[sf]):
                if r1 - r0 + 1 > MAX_GAP:
                    rows.append((idx, mid, code, None, days[r0], days[r1], r1 - r0 + 1,
                                 f"no bar for more than {MAX_GAP} sessions"))
        first = min((pos[s[1]] for s in segs), default=None)
        last = max((pos[s[2]] for s in segs), default=None)
        for r0, r1 in runs(~mapped, lo):
            why = ("no EODHD series found for the member" if first is None
                   else "before the member's first EODHD bar" if r1 < first
                   else "after the member's last EODHD bar" if r0 > last
                   else "no EODHD series found for these sessions")
            rows.append((idx, mid, None, None, days[r0], days[r1], r1 - r0 + 1, why))
    for me, code in out.execute("SELECT month_end, code FROM pool"):
        e = pos[me]
        lastbar = np.flatnonzero(bars_of(code)[:e + 1])
        if not len(lastbar) or e - lastbar[-1] >= MAX_GAP:
            lb = days[lastbar[-1]] if len(lastbar) else None
            rows.append(("pool", None, code, me, lb or me, me,
                         int(e - (lastbar[-1] if len(lastbar) else e)),
                         f"no bar in the last {MAX_GAP} sessions to the month end"))
    out.executemany("INSERT INTO bar_gaps VALUES (?,?,?,?,?,?,?,?)", rows)


def run_full_checks(out, days):
    rows, ok = [], True

    def add(name, subject, passed, detail):
        nonlocal ok
        ok &= bool(passed)
        rows.append((name, subject, "pass" if passed else "FAIL", detail))

    # No hold-out: every date column of every table
    date_cols = {"daily": ["date"], "splits": ["date"], "pool": ["month_end"],
                 "split_volume": ["date"], "pool_implausible": ["month_end"],
                 "pool_duplicates": ["month_end"], "membership": ["from_date", "to_date"],
                 "membership_spans": ["from_date", "to_date"],
                 "bar_gaps": ["month_end", "from_date", "to_date"],
                 "securities": ["first_date", "last_date"],
                 "ig": ["download_date", "source_modified"]}
    for t, cols in date_cols.items():
        for c in cols:
            lo, hi = out.execute(f"SELECT min({c}), max({c}) FROM {t}").fetchone()
            add("no hold-out dates", f"{t}.{c}",
                lo is None or (lo >= START and hi <= END), f"{lo}..{hi}")
    lo, hi, n = out.execute("SELECT min(renamed_on), max(renamed_on), count(DISTINCT "
                            "renamed_on) FROM ig").fetchone()
    late = [d for (d,) in out.execute("SELECT DISTINCT renamed_on FROM ig WHERE renamed_on "
                                      "> ? ORDER BY 1", (END,))]
    add("metadata dates outside in-sample", "ig.renamed_on (alias effective dates)", True,
        f"{n} dates {lo}..{hi}; after {END}: {', '.join(late) or 'none'}")
    # No API token or URL with a key in any text column
    for (t,) in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for col in [r[1] for r in out.execute(f"PRAGMA table_info({t})") if r[2] == "TEXT"]:
            bad = out.execute(f"SELECT count(*) FROM {t} WHERE {col} LIKE '%api_token%'"
                              ).fetchone()[0]
            if bad:
                add("no API token", f"{t}.{col}", False, f"{bad} rows")
    # Pool: 1,000 a month end
    counts = out.execute("SELECT month_end, count(*), count(DISTINCT code) FROM pool "
                         "GROUP BY 1").fetchall()
    add("pool size", "pool", all(n == POOL_SIZE == d for _, n, d in counts),
        f"{len(counts)} month ends {counts[0][0]}..{counts[-1][0]}, all {POOL_SIZE}: "
        f"{all(n == POOL_SIZE for _, n, _ in counts)}")
    # sf1's follow-up (2027-01-02): no pool figure above the largest index member's.
    # Ceilings computed once in Python (membership has no index on code).
    mem = {}
    for idx, code, f, t in out.execute("SELECT idx, code, from_date, to_date FROM membership"):
        mem.setdefault(code, []).append((idx, f, t))
    pool_rows = out.execute("SELECT month_end, code, median_dv FROM pool").fetchall()
    ceil = {"spx": {}, "ndx": {}}
    for e, c, m in pool_rows:
        for idx, f, t in mem.get(c, ()):
            if f <= e <= t and m > ceil[idx].get(e, 0):
                ceil[idx][e] = m
    is_mem = {(c, e) for e, c, _ in pool_rows for _, f, t in mem.get(c, ()) if f <= e <= t}
    over = [(e, c) for e, c, m in pool_rows
            if m > ceil["spx"].get(e, float("inf")) and (c, e) not in is_mem]
    add("no pool median_dv above the largest S&P 500 member's, except index members", "pool",
        not over, f"{len(over)} rows" + (": " + ", ".join(f"{e} {c}" for e, c in over[:10])
                                          if over else ""))
    over_spx = {}
    for e, c, m in pool_rows:
        if m > ceil["spx"].get(e, float("inf")):
            over_spx.setdefault(c, []).append(e)
    add("pool median_dv above the largest S&P 500 member's (information)", "pool", True,
        "; ".join(f"{c}: {len(v)} months {min(v)}..{max(v)}" for c, v in sorted(
            over_spx.items())) or "none")
    r = out.execute("SELECT rank FROM pool WHERE code = 'AAPL.US' AND month_end "
                    "LIKE '2012-04%'").fetchone()
    add("AAPL in the top 5, April 2012", "pool", r is not None and r[0] <= 5,
        f"rank {r[0] if r else None}")
    names = {c: (n, x) for c, n, x in out.execute("SELECT code, name, exchange FROM securities")}
    top = sorted(((m / ceil["spx"][e], e, c) for e, c, m in pool_rows if e in ceil["spx"]),
                 reverse=True)[:20]
    add("20 largest median_dv / largest S&P 500 member's (information)", "pool", True,
        "; ".join(f"{e} {c} {q:.2f} ({names[c][0]}, {names[c][1]})" for q, e, c in top))
    # Membership counts on each month's first session, and every member has a bar
    firsts = [d for p, d in zip(["0000-00"] + [x[:7] for x in days], days) if p != d[:7]]
    for idx, lo_n, hi_n, frm in (("spx", 500, 505, "2011-01-01"), ("ndx", 100, 107,
                                                                   "2007-01-01")):
        bad, unmapped, worst, near = [], 0, (999, 0), 0
        for d in firsts:
            i = days.index(d)
            d0, d1 = days[max(0, i - MAX_GAP)], days[min(len(days) - 1, i + MAX_GAP)]
            n_mem = out.execute("SELECT count(*) FROM membership_spans WHERE idx = ? AND "
                                "from_date <= ? AND to_date >= ?", (idx, d, d)).fetchone()[0]
            if d >= frm:
                worst = (min(worst[0], n_mem), max(worst[1], n_mem))
                if not lo_n <= n_mem <= hi_n:
                    bad.append(f"{d}:{n_mem}")
            # a bar that day or within MAX_GAP sessions either side (the request's
            # "no bar within 5 trading days"), else a bar_gaps row
            q = ("SELECT count(*) FROM membership_spans s WHERE s.idx = ? AND s.from_date <= ? "
                 "AND s.to_date >= ? AND NOT EXISTS (SELECT 1 FROM membership m JOIN daily dd "
                 "ON dd.code = m.code AND dd.date BETWEEN ? AND ? WHERE m.idx = s.idx AND "
                 "m.member_id = s.member_id AND m.from_date <= ? AND m.to_date >= ?)")
            gap = (" AND NOT EXISTS (SELECT 1 FROM bar_gaps g WHERE g.source = s.idx AND "
                   "g.member_id = s.member_id AND g.from_date <= ? AND g.to_date >= ?)")
            unmapped += out.execute(q + gap, (idx, d, d, d0, d1, d, d, d, d)).fetchone()[0]
            near += (out.execute(q + gap, (idx, d, d, d, d, d, d, d, d)).fetchone()[0])
        add("members per month", idx, not bad,
            f"first sessions from {frm}: {worst[0]}-{worst[1]} members"
            + (f"; outside {lo_n}-{hi_n}: {', '.join(bad[:12])}" if bad else ""))
        add("member has a bar or a bar_gaps row", idx, unmapped == 0,
            f"{unmapped} member-dates without either, over {len(firsts)} first sessions; "
            f"{near} with no bar that day but one within {MAX_GAP} sessions")
    # Information, not pass/fail: member series that are thin at EODHD (under
    # 95% of the segment's sessions have a bar, or over 5% of bars have no volume)
    thin = out.execute(
        "SELECT m.idx, m.code, sum(m.sessions), (SELECT count(*) FROM daily d WHERE d.code = "
        "m.code AND d.date BETWEEN min(m.from_date) AND max(m.to_date)), (SELECT count(*) "
        "FROM daily d WHERE d.code = m.code AND d.vo = 0 AND d.date BETWEEN min(m.from_date) "
        "AND max(m.to_date)) FROM membership m GROUP BY m.idx, m.member_id, m.code").fetchall()
    thin = [f"{i} {c}: {b} bars/{n} sessions, {z} without volume" for i, c, n, b, z in thin
            if b < 0.95 * n or z > 0.05 * b]
    add("thin member series (information)", "membership", True, "; ".join(thin) or "none")
    out.executemany("INSERT INTO checks VALUES (?,?,?,?)", rows)
    for r in rows:
        print(*r, sep=" | ")
    return ok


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
    ap.add_argument("step", choices=["lists", "bars", "splits", "build-start", "rank", "pool",
                                     "map", "build"])
    ap.add_argument("--db-path", default=str(Path.home() / "data" / "sf1.db"))
    ap.add_argument("--universe", action="store_true")
    ap.add_argument("--membership-db", default=str(Path.home() / "data" /
                                                   "index_membership_2026-12-28.db"))
    ap.add_argument("--codes", nargs="*")
    ap.add_argument("--refdata-db", default=str(Path.home() / "data" /
                                                "refdata.2026-12-31.extract-sf1.db"))
    ap.add_argument("--refdata-origin", default="onedrive:Data/StockDataAnalytics/mars/"
                    "refdata.2026-12-31.extract-sf1.db, a server-side copy of refdata.db "
                    "taken 2026-12-31")
    ap.add_argument("--out", default=str(Path.home() / "data" /
                                         f"sf1_start_{date.today().isoformat()}.db"))
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db = connect(Path(a.db_path).expanduser())
    os.chmod(Path(a.db_path).expanduser(), 0o600)
    step = {"lists": cmd_lists, "bars": cmd_bars, "splits": cmd_splits,
            "build-start": cmd_build_start, "rank": cmd_rank,
            "pool": lambda a, db: pool_select(db, month_ends(sessions(db))),
            "map": cmd_map, "build": cmd_build}[a.step]
    return step(a, db) or 0


if __name__ == "__main__":
    sys.exit(main())
