#!/usr/bin/env python3
"""orb's 5m request (~/repos/analysis/orb/proposals/eodhd2-orb-5m.md): 5m and
daily bars for qgmi's ranks 1-40 and orb's two matched baskets, 48 monthly
rebalances 2020-11-02..2024-10-01. orb chose the lists
(proposals/eodhd2-orb-5m/tickers.csv); eodhd2 only fetches and checks.

In-sample only: nothing dated after CUTOFF (2024-10-31) is fetched into the
extract. orb's and qgmi's hold-outs start 2024-11-01.

Conventions follow ndm's extract (build_ndm_extract.py, doc/NDM_EXTRACT.md),
whose EDGAR code this reuses.

Steps, into one local work db (--db, e.g. ~/data/orb.db):
  setup     tickers.csv into `baskets`; ticker_aliases from a refdata.db snapshot
  bars      EODHD 5m bars for each ticker-month's in-force sessions and the
            LOOKBACK_5M sessions before (requests of under 600 days, only the
            needed sessions kept), daily bars from LOOKBACK_DAILY sessions
            before a code's first in-force session to CUTOFF; SPY 5m from
            2020-10-01 and daily; codes in SYMBOL_OVERRIDE under the symbol
            EODHD keeps the period's company under
  earnings  SEC EDGAR Item 2.02 8-Ks and periodic reports, as for ndm
  build     the extract (--out) and the request's checks

  build_orb_extract.py setup    --db ~/data/orb.db --tickers tickers.csv \\
      --refdata-db refdata.<date>.extract-orb.db
  build_orb_extract.py bars     --db ~/data/orb.db
  build_orb_extract.py earnings --db ~/data/orb.db
  build_orb_extract.py build    --db orb.<date>.db --tickers tickers.csv \\
      --refdata-db refdata.<date>.extract-orb.db \\
      --qgmi-extract qgmi_insample_2026-10-29.db --out orb_5m_<date>.db
"""
import argparse
import csv
import logging
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import build_ndm_extract as N  # noqa: E402
from build_qgmi_extract import git_commit  # noqa: E402
from build_qgmi_otreplica import create_resolved_view  # noqa: E402
from extract_source import add_origin_arg, source_info  # noqa: E402
from get_ig_margins import OUTPUT_COLUMNS as IG_COLUMNS  # noqa: E402

from eodhd_io import (  # noqa: E402
    Database,
    _fetch_daily_resolved,
    _fetch_intraday_resolved,
    _redact_token,
    add_local_time,
    pandas2sqlite,
)

log = logging.getLogger("build_orb_extract")

CUTOFF = "2024-10-31"
NEXT_UTC_DATE = "2024-11-01"
LOOKBACK_5M = 20
LOOKBACK_DAILY = 250
BENCHMARK = "SPY.US"
BENCHMARK_5M_FROM = "2020-10-01"
EARNINGS_FROM = "2020-09-01"
MAX_SPAN_DAYS = 590               # one 5m request (EODHD's limit is 600 days)
PRICE_FLAG = 0.5                  # % difference listed in the 5m-vs-daily check
# A code whose period series EODHD keeps under another symbol (qgmi_reuse_2026-12-01.db,
# reuse_span, and the 5m requests that came back empty): code -> (symbol, last
# day the override applies, reason, whether the plain symbol's daily bars, which
# orb selected on, were this company's).
SYMBOL_OVERRIDE = {
    "BBBY.US": ("BBBY_old.US", "2023-09-29",
                "EODHD's BBBY is a later security that took the symbol; Bed Bath & Beyond's "
                "series (to 2023-09-29) is BBBY_old", False),
    "SDC.US": ("SDC_old.US", CUTOFF, "SmileDirectClub; EODHD's SDC is now an ETF and serves "
                                     "nothing for the period", True),
    "SQ.US": ("XYZ.US", CUTOFF, "Square/Block, renamed XYZ in 2025; EODHD's SQ has daily bars "
                                "but no 5m for the period", True),
    "FISV.US": ("FISV_old.US", CUTOFF, "Fiserv; EODHD's FISV has no 5m for 2022-05..2023-03",
                True),
    "HFC.US": ("DINO.US", CUTOFF, "HollyFrontier, now HF Sinclair (DINO); EODHD's HFC has no "
                                  "5m for the period", True),
    # renamed inside an in-force month: the plain symbol's 5m stops or has holes
    "VIAC.US": ("PARA_old2.US", CUTOFF, "ViacomCBS, renamed Paramount Global (PARA) 2022-02-16; "
                                        "EODHD's VIAC has 5m only from 2022-01-19, and its "
                                        "PARA is now another company", True),
    "ANTM.US": ("ELV.US", CUTOFF, "Anthem, renamed Elevance Health (ELV) 2022-06-28; EODHD's "
                                  "ANTM 5m starts 2022-05-31 and stops at the rename", True),
    "GPS.US": ("GAP.US", CUTOFF, "Gap Inc, ticker changed to GAP 2024-08-22; EODHD's GPS 5m "
                                 "stops there and GAP's starts there (5m before it is GPS's)",
               True),
}
# 5m sessions before this date stay under the plain symbol (the successor's 5m
# starts at the change); daily is the override's throughout.
OVERRIDE_5M_FROM = {"GPS.US": "2024-08-22"}
# EDGAR's ticker search no longer lists these, or lists another company
# (added after the earnings step's first run; each checked against the
# company's own filing index).
CIK_OVERRIDE: dict[str, tuple[int, str]] = {
    # the name match found another company with the same first word
    "ABC": (1140859, "AmerisourceBergen Corp, now Cencora (COR)"),
    "BK": (1390777, "The Bank of New York Mellon Corp, now BNY"),
    "COUP": (1385867, "Coupa Software Inc, taken private 2023"),
    "DISH": (1001082, "DISH Network Corp (the listed parent, not its subsidiary DISH DBS)"),
    # EDGAR's ticker search gives a later holding company with no filings in the period
    "BLK": (1364742, "BlackRock, Inc. (now BlackRock Finance, Inc.); the listed company "
                     "until the 2024 reorganisation"),
    "QDEL": (353569, "Quidel Corp, before the 2022 Ortho merger formed QuidelOrtho"),
    "XOM": (34088, "Exxon Mobil Corp"),
    # EDGAR no longer lists the ticker
    "ADS": (1101215, "Alliance Data Systems, now Bread Financial (BFH)"),
    "ANTM": (1156039, "Anthem Inc, now Elevance Health (ELV)"),
    "BBBY": (886158, "Bed Bath & Beyond Inc (now 20230930-DK-Butterfly-1); EODHD's BBBY_old"),
    "COG": (858470, "Cabot Oil & Gas, now Coterra Energy (CTRA)"),
    "CREE": (895419, "Cree Inc, now Wolfspeed"),
    "EXAS": (1124140, "Exact Sciences Corp"),
    "HES": (4447, "Hess Corp (not Hess Midstream)"),
    "HFC": (48039, "HollyFrontier Corp"),
    "HZNP": (1492426, "Horizon Therapeutics plc (formerly Horizon Pharma)"),
    "MRO": (101778, "Marathon Oil Corp"),
    "OSTK": (1130713, "Overstock.com, later Beyond, Inc. and Bed Bath & Beyond, Inc."),
    "SDC": (1775625, "SmileDirectClub Inc; EODHD's current SDC name is an ETF"),
    "SEAS": (1564902, "SeaWorld Entertainment, now United Parks & Resorts (PRKS)"),
    "SKLZ": (1801661, "Skillz Inc (EDGAR full-text search of its 10-Ks)"),
    "SQ": (1512673, "Square, Inc., now Block, Inc. (XYZ)"),
    "SWN": (7332, "Southwestern Energy Co"),
    "X": (1163302, "United States Steel Corp"),
    "APHA": (1733418, "Aphria Inc; files 6-K as a foreign issuer, so no 8-K earnings dates"),
    "FTCH": (1740915, "Farfetch Ltd; files 6-K/20-F as a foreign issuer, so no 8-K earnings "
                      "dates"),
    "YNDX": (1513845, "Yandex N.V., now Nebius Group; files 6-K/20-F as a foreign issuer, so "
                      "no 8-K earnings dates"),
}

# build_ndm_extract's EDGAR code reads its own module's constants
N.EARNINGS_FROM, N.CUTOFF = EARNINGS_FROM, CUTOFF
N.CIK_OVERRIDE.update(CIK_OVERRIDE)
CAL = N.CAL

_WORK_DDL = """
CREATE TABLE IF NOT EXISTS baskets (
    date TEXT NOT NULL, role TEXT NOT NULL, code TEXT NOT NULL, rank INTEGER,
    first_session TEXT NOT NULL, last_session TEXT NOT NULL, matched_code TEXT,
    match_rank INTEGER, distance REAL, PRIMARY KEY (date, role, code));
CREATE TABLE IF NOT EXISTS fetch_status (
    code TEXT NOT NULL, interval TEXT NOT NULL, from_date TEXT NOT NULL, to_date TEXT,
    symbol TEXT NOT NULL, status TEXT NOT NULL, rows INTEGER, first_date TEXT,
    last_date TEXT, error TEXT, fetched_at TEXT, PRIMARY KEY (code, interval, from_date));
"""


def read_tickers(path: Path) -> list[tuple]:
    def num(x, f):
        return f(float(x)) if x not in ("", None) else None
    rows = []
    with open(path) as fh:
        for r in csv.DictReader(fh):
            assert r["code"].endswith(".US") and r["last_session"] <= CUTOFF, r
            rows.append((r["date"], r["role"], r["code"], num(r["rank"], int),
                         r["first_session"], r["last_session"], r["matched_code"] or None,
                         num(r["match_rank"], int), num(r["distance"], float)))
    return rows


def symbol_for(code: str, last: str) -> str:
    o = SYMBOL_OVERRIDE.get(code)
    if o:
        assert last <= o[1], (code, last)
        return o[0]
    return code


def sessions(a: str, b: str) -> list[str]:
    return [s.date().isoformat() for s in CAL.sessions_in_range(a, b)]


def lookback_start(first_session: str, n: int) -> str:
    return CAL.sessions_window(first_session, -(n + 1))[0].date().isoformat()


def windows(db: sqlite3.Connection) -> tuple[dict, dict, dict]:
    """need5: {code: 5m sessions}; inforce: {code: in-force sessions};
    first: {code: first in-force session}."""
    need5, inforce, first = defaultdict(set), defaultdict(set), {}
    for code, fs, ls in db.execute("SELECT code, first_session, last_session FROM baskets"):
        need5[code].update(sessions(lookback_start(fs, LOOKBACK_5M), ls))
        inforce[code].update(sessions(fs, ls))
        first[code] = min(first.get(code, fs), fs)
    need5[BENCHMARK] |= set(sessions(BENCHMARK_5M_FROM, CUTOFF))
    first[BENCHMARK] = min(first.values())
    return need5, inforce, first


def chunks(days: list[str]) -> list[list[str]]:
    out = []
    for d in sorted(days):
        if out and (date.fromisoformat(d) - date.fromisoformat(out[-1][0])).days < MAX_SPAN_DAYS:
            out[-1].append(d)
        else:
            out.append([d])
    return out


# ---------------------------------------------------------------- setup
def step_setup(args) -> None:
    db = sqlite3.connect(args.db)
    db.executescript(_WORK_DDL)
    rows = read_tickers(args.tickers)
    db.execute("DELETE FROM baskets")
    db.executemany("INSERT INTO baskets VALUES (?,?,?,?,?,?,?,?,?)", rows)
    db.execute("ATTACH DATABASE ? AS ref", (f"file:{args.refdata_db}?mode=ro",))
    db.execute("DROP TABLE IF EXISTS main.ticker_aliases")
    db.execute(db.execute("SELECT sql FROM ref.sqlite_master WHERE name = 'ticker_aliases'"
                          ).fetchone()[0])
    db.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
    db.commit()
    log.info("%d basket rows, %d codes, %d aliases", len(rows), len({r[2] for r in rows}),
             db.execute("SELECT COUNT(*) FROM ticker_aliases").fetchone()[0])
    db.close()


# ---------------------------------------------------------------- bars
def record(db, code, interval, start, end, symbol, status, pdf=None, error=None):
    dcol = "local_date" if interval == "5m" else "date"
    first = last = None
    if pdf is not None and len(pdf):
        first, last = str(min(pdf[dcol])), str(max(pdf[dcol]))
    db.conn.execute("INSERT OR REPLACE INTO fetch_status VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (code, interval, start, end, symbol, status,
                     None if pdf is None else len(pdf), first, last, error,
                     datetime.now(timezone.utc).isoformat(timespec="seconds")))
    db.conn.commit()


def step_bars(args) -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    with Database(args.db) as db:
        db.conn.executescript(_WORK_DDL)
        need5, _, first = windows(db.conn)
        jobs = []
        for code in sorted(need5):
            jobs.append((code, "1d", lookback_start(first[code], LOOKBACK_DAILY), CUTOFF, None))
            for ch in chunks(list(need5[code])):
                cut = OVERRIDE_5M_FROM.get(code)
                for part in ([d for d in ch if d < cut], [d for d in ch if d >= cut]) if cut \
                        else (ch,):
                    if part:
                        jobs.append((code, "5m", part[0], part[-1], set(part)))
        log.info("%d codes, %d requests (%d 5m)", len(need5), len(jobs),
                 sum(j[1] == "5m" for j in jobs))
        for k, (code, interval, start, end, keep) in enumerate(jobs, 1):
            done = db.conn.execute("SELECT status FROM fetch_status WHERE code = ? AND "
                                   "interval = ? AND from_date = ?",
                                   (code, interval, start)).fetchone()
            if done and done[0] == "ok":
                continue
            symbol = symbol_for(code, end if interval == "5m" else
                                max(s for s in need5[code]))
            if interval == "5m" and start < OVERRIDE_5M_FROM.get(code, start):
                symbol = code
            try:
                if interval == "1d":
                    pdf = _fetch_daily_resolved(db, symbol, token, date.fromisoformat(start),
                                                date.fromisoformat(end))
                    pdf = pdf[pdf["date"] <= date.fromisoformat(CUTOFF)].copy()
                    table = "daily"
                else:
                    f = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
                            .timestamp())
                    t = int((datetime.fromisoformat(end) + timedelta(days=1))
                            .replace(tzinfo=timezone.utc).timestamp())
                    pdf = add_local_time(_fetch_intraday_resolved(db, symbol, token, "5m", f, t))
                    pdf = pdf[pdf["local_date"].astype(str).isin(keep)].copy()
                    table = "intraday_5m"
                pdf["code"] = code  # an override's bars carry orb's code
                pandas2sqlite(pdf, db.conn, table)
                record(db, code, interval, start, end, symbol, "ok", pdf=pdf)
            except Exception as e:  # recorded; the extract lists it
                msg = _redact_token(f"{type(e).__name__}: {e}")
                log.warning("%s %s %s: %s", code, interval, start, msg[:200])
                record(db, code, interval, start, end, symbol, "error", error=msg[:500])
            time.sleep(0.05)
            if k % 100 == 0:
                log.info("%d/%d requests", k, len(jobs))


# ---------------------------------------------------------------- earnings
def step_earnings(args) -> None:
    db = sqlite3.connect(args.db)
    db.executescript(N._DDL)
    tickers = sorted({c[:-3] for (c,) in db.execute("SELECT DISTINCT code FROM baskets")})
    N.earnings_for(db, tickers, {c[:-3]: o[0][:-3] for c, o in SYMBOL_OVERRIDE.items()})
    db.close()


# ---------------------------------------------------------------- build
_OUT_DDL = """
CREATE TABLE baskets (date TEXT, role TEXT, code TEXT, rank INTEGER, first_session TEXT,
    last_session TEXT, matched_code TEXT, match_rank INTEGER, distance REAL,
    PRIMARY KEY (date, role, code));
CREATE TABLE sessions (date TEXT PRIMARY KEY, open_utc TEXT, close_utc TEXT,
    early_close INTEGER, last_bar_ny TEXT);
CREATE TABLE splits (code TEXT, date TEXT, factor REAL, cl_ratio REAL, ac_ratio REAL,
    PRIMARY KEY (code, date));
CREATE TABLE volume_ratio (code TEXT, date TEXT, vo_5m INTEGER, vo_daily INTEGER,
    ratio REAL, bars INTEGER, bars_with_volume INTEGER, PRIMARY KEY (code, date));
CREATE TABLE ig (date TEXT, code TEXT, ig_code TEXT, renamed_on TEXT,
    snapshot_age_days INTEGER, {ig_cols}, PRIMARY KEY (date, code));
CREATE TABLE price_check (code TEXT, date TEXT, open_diff REAL, high_diff REAL,
    low_diff REAL, close_diff REAL, PRIMARY KEY (code, date));
CREATE TABLE selection_check (code TEXT, date TEXT, cl_extract REAL, cl_now REAL,
    ac_extract REAL, ac_now REAL, PRIMARY KEY (code, date));
CREATE TABLE coverage_gaps (code TEXT, date TEXT, kind TEXT, reason TEXT);
CREATE TABLE symbol_override (code TEXT PRIMARY KEY, eodhd_symbol TEXT, applies_to TEXT,
    reason TEXT);
CREATE TABLE reuse_flags (date TEXT, role TEXT, code TEXT, eodhd_symbol TEXT, note TEXT,
    PRIMARY KEY (date, role, code));
CREATE TABLE edgar_company (ticker TEXT PRIMARY KEY, cik INTEGER, entity_at_cutoff TEXT,
    earnings_8k INTEGER, periodic_reports INTEGER);
CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
"""


def ig_by_session(ref_path: Path, pairs: dict[str, list[str]]) -> list[tuple]:
    """IG rows for {session: [codes]}: the latest file IG generated before
    the session's date (IG generates a day's file about 23:00 UTC, after
    the close), else the earliest file (a negative age); resolved through
    ticker_aliases. Rows: (session, code, ig_code, renamed_on, age, ...)."""
    ig = sqlite3.connect(":memory:")
    ig.execute("ATTACH DATABASE ? AS ref", (f"file:{ref_path}?mode=ro",))
    snaps = ig.execute("SELECT download_date, source_modified FROM ref.ig_margins "
                       "GROUP BY download_date ORDER BY source_modified, download_date").fetchall()
    choice = {}
    for s in pairs:
        before = [x for x in snaps if x[1] < s]
        choice[s] = before[-1] if before else snaps[0]
    for name in ("ig_margins", "ticker_aliases"):
        ig.execute(ig.execute("SELECT sql FROM ref.sqlite_master WHERE name = ?", (name,)
                              ).fetchone()[0].replace("IF NOT EXISTS ", ""))
    ig.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
    for dl in sorted({c[0] for c in choice.values()}):
        ig.execute("INSERT INTO main.ig_margins SELECT * FROM ref.ig_margins "
                   "WHERE download_date = ?", (dl,))
    ig.commit()
    ig.execute("DETACH DATABASE ref")
    create_resolved_view(ig)
    ig.execute("CREATE TEMP TABLE resolved AS SELECT * FROM ig_margins_resolved")
    ig.execute("CREATE INDEX temp.resolved_ix ON resolved (download_date, code)")
    cols = [c for c in IG_COLUMNS if c != "code"]
    out = []
    for s, (dl, modified) in choice.items():
        age = (date.fromisoformat(s) - date.fromisoformat(modified)).days
        for code in pairs[s]:
            row = ig.execute("SELECT code, ig_code, renamed_on, " + ", ".join(cols)
                             + " FROM resolved WHERE download_date = ? AND code = ?",
                             (dl, code)).fetchone()
            if row:
                out.append((s, row[0], row[1], row[2], age, *row[3:]))
    ig.close()
    return out


def pct(a, b):
    return None if a is None or b is None or not b else round((a / b - 1) * 100, 4)


def step_build(args) -> None:
    sources = {**source_info("orb_db", args.db, args.orb_db_origin),
               **source_info("tickers_csv", args.tickers, args.tickers_csv_origin),
               **source_info("refdata_db", args.refdata_db, args.refdata_db_origin),
               **source_info("qgmi_extract", args.qgmi_extract, args.qgmi_extract_origin)}
    if args.out.exists():
        sys.exit(f"{args.out} exists")
    src = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    assert sorted(src.execute("SELECT * FROM baskets")) == sorted(read_tickers(args.tickers))
    out = sqlite3.connect(args.out)
    ig_cols = [c for c in IG_COLUMNS if c != "code"]
    out.executescript(_OUT_DDL.replace("{ig_cols}", ", ".join(ig_cols)))
    for t in ("intraday_5m", "daily", "fetch_status", "earnings_8k", "periodic_reports"):
        out.execute(src.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)
                                ).fetchone()[0].replace("IF NOT EXISTS ", ""))
    out.execute("ATTACH DATABASE ? AS src", (f"file:{args.db}?mode=ro",))
    need5, inforce, first = windows(src)

    out.execute("INSERT INTO baskets SELECT * FROM src.baskets")
    out.execute("CREATE TEMP TABLE want (code TEXT, d TEXT, PRIMARY KEY (code, d))")
    out.executemany("INSERT INTO want VALUES (?,?)",
                    [(c, d) for c, ds in need5.items() for d in ds])
    out.execute("INSERT INTO intraday_5m SELECT i.* FROM src.intraday_5m i JOIN want w "
                "ON i.code = w.code AND i.local_date = w.d")
    out.execute("INSERT INTO daily SELECT * FROM src.daily WHERE date <= ?", (CUTOFF,))
    out.execute("INSERT INTO fetch_status SELECT * FROM src.fetch_status")
    # a filing accepted on CUTOFF's evening carries EDGAR's next-day filing_date;
    # its first session is in the hold-out, so it's left out
    for t in ("earnings_8k", "periodic_reports"):
        out.execute(f"INSERT INTO {t} SELECT * FROM src.{t} WHERE filing_date <= ?", (CUTOFF,))
    for t, cik, entity, former in src.execute(
            "SELECT ticker, cik, entity, former_names FROM edgar_company"):
        out.execute("INSERT INTO edgar_company VALUES (?,?,?,?,?)", (
            t, cik, N.name_at_cutoff(entity, former) if entity else None,
            out.execute("SELECT COUNT(*) FROM earnings_8k WHERE ticker = ?", (t,)).fetchone()[0],
            out.execute("SELECT COUNT(*) FROM periodic_reports WHERE ticker = ?", (t,)
                        ).fetchone()[0]))
    out.executemany("INSERT INTO symbol_override VALUES (?,?,?,?)",
                    [(c, s, (f"5m from {OVERRIDE_5M_FROM[c]}, daily throughout"
                              if c in OVERRIDE_5M_FROM else f"sessions to {last}"),
                      "EODHD keeps this company's series for the period under this symbol")
                     for c, (s, last, *_) in SYMBOL_OVERRIDE.items()])

    lo = min(min(v) for v in need5.values())
    srows = []
    for s in CAL.sessions_in_range(lo, CUTOFF):
        close = CAL.session_close(s)
        srows.append((s.date().isoformat(), CAL.session_open(s).isoformat(), close.isoformat(),
                      int(close.tz_convert(N.NY).hour < 16),
                      (close - timedelta(minutes=5)).tz_convert(N.NY).strftime("%H:%M")))
    out.executemany("INSERT INTO sessions VALUES (?,?,?,?,?)", srows)
    close_ny = {r[0]: r[4] for r in srows}

    # splits, from daily ac against cl (as build_ndm_extract)
    dd = pd.read_sql("SELECT code, date, cl, ac FROM daily ORDER BY code, date", out)
    sp = []
    for code, g in dd.groupby("code"):
        rc, ra = g["cl"] / g["cl"].shift(), g["ac"] / g["ac"].shift()
        for d, c, a in zip(g["date"], rc, ra):
            if pd.notna(c) and pd.notna(a) and c > 0 and a > 0:
                f = a / c
                if (f > 1.25 or f < 0.8) and abs(math.log(c)) > abs(math.log(a)):
                    sp.append((code, d, round(f, 4), round(c, 4), round(a, 4)))
    out.executemany("INSERT INTO splits VALUES (?,?,?,?,?)", sp)

    out.execute("""INSERT INTO volume_ratio
        SELECT i.code, i.local_date, SUM(i.vo), d.vo,
               CASE WHEN d.vo > 0 THEN ROUND(1.0 * SUM(i.vo) / d.vo, 4) END,
               COUNT(*), SUM(i.vo > 0)
        FROM intraday_5m i LEFT JOIN daily d ON d.code = i.code AND d.date = i.local_date
        GROUP BY i.code, i.local_date""")

    pairs = defaultdict(list)
    for code, ds in inforce.items():
        for d in ds:
            pairs[d].append(code)
    ig = ig_by_session(args.refdata_db, {d: sorted(v) for d, v in pairs.items()})
    out.executemany(f"INSERT INTO ig VALUES ({','.join('?' * (5 + len(ig_cols)))})", ig)

    # 5m against daily, and coverage, over each code's in-force sessions
    daily = {(c, d): (o, h, lw, cl, a, v) for c, d, o, h, lw, cl, a, v in out.execute(
        "SELECT code, date, op, hi, lo, cl, ac, vo FROM daily")}
    pc, gaps = [], []
    for code in sorted(inforce):
        bars = pd.read_sql("SELECT local_date, local_time, op, hi, lo, cl, vo FROM intraday_5m "
                           "WHERE code = ?", out, params=(code,))
        byday = {d: g for d, g in bars.groupby("local_date")}
        for d in sorted(need5[code]):
            if d not in byday:
                gaps.append((code, d, "lookback" if d not in inforce[code] else "in_force",
                             "no 5m bars"))
                continue
            g = byday[d]
            reg = g[(g.local_time < close_ny[d] + ":01") & (g.vo > 0)]
            if reg.empty:
                gaps.append((code, d, "lookback" if d not in inforce[code] else "in_force",
                             "5m bars, none with volume"))
                continue
            if d in inforce[code]:
                dly = daily.get((code, d))
                if not dly or not dly[5]:
                    gaps.append((code, d, "in_force", "no daily bar with volume"))
                    continue
                reg = reg.sort_values("local_time")
                pc.append((code, d, pct(reg.op.iloc[0], dly[0]), pct(reg.hi.max(), dly[1]),
                           pct(reg.lo.min(), dly[2]), pct(reg.cl.iloc[-1], dly[3])))
    out.executemany("INSERT INTO price_check VALUES (?,?,?,?,?,?)", pc)
    out.executemany("INSERT INTO coverage_gaps VALUES (?,?,?,?)", gaps)

    # the bars against the extract orb chose them from
    qx = sqlite3.connect(f"file:{args.qgmi_extract}?mode=ro", uri=True)
    sel = []
    for code in sorted(c for c in inforce if c != BENCHMARK):
        ext = {d: (cl, a) for d, cl, a in qx.execute(
            "SELECT date, cl, ac FROM daily WHERE code = ? AND vo > 0", (code,))}
        for d in sorted(inforce[code]):
            now = daily.get((code, d))
            e = ext.get(d)
            if e and now and now[5]:
                sel.append((code, d, e[0], now[3], e[1], now[4]))
    qx.close()
    out.executemany("INSERT INTO selection_check VALUES (?,?,?,?,?,?)", sel)

    for d, role, code in out.execute("SELECT date, role, code FROM baskets").fetchall():
        if code in SYMBOL_OVERRIDE:
            sym, _, _, same = SYMBOL_OVERRIDE[code]
            out.execute("INSERT INTO reuse_flags VALUES (?,?,?,?,?)", (
                d, role, code, sym, "bars fetched under the override; the plain symbol's "
                "daily bars orb selected on are the same company's" if same else
                "bars fetched under the override; orb's rank or match was computed on the "
                "plain symbol's daily bars, which are another security's on these dates"))

    info = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "eodhd2_commit": git_commit(), "request": "orb/proposals/eodhd2-orb-5m.md",
            "in_sample": f"rebalances 2020-11-02..2024-10-01, sessions to {CUTOFF}",
            "holdout": "from 2024-11-01 (orb and qgmi)",
            "lookback_5m_sessions": str(LOOKBACK_5M),
            "lookback_daily_sessions": str(LOOKBACK_DAILY),
            "earnings_from": EARNINGS_FROM, **sources}
    out.executemany("INSERT INTO extract_info VALUES (?,?)", sorted(info.items()))
    out.commit()

    # hold-out: every text value that starts with a date, in every column
    bad = []
    for (t,) in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if t == "extract_info":
            continue
        for col in [r[1] for r in out.execute(f"PRAGMA table_info({t})")]:
            if col == "fetched_at":
                continue
            mx = out.execute(f"SELECT MAX(substr({col}, 1, 10)) FROM {t} "
                             f"WHERE typeof({col}) = 'text' "
                             f"AND {col} GLOB '[12][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]*'"
                             ).fetchone()[0]
            limit = NEXT_UTC_DATE if col.endswith(("_utc", "_at")) else CUTOFF
            if mx and mx > limit:
                bad.append((t, col, mx))
    for t in ("earnings_8k", "periodic_reports"):
        mx = out.execute(f"SELECT MAX(substr(accepted_ny, 1, 10)) FROM {t}").fetchone()[0]
        if mx and mx > CUTOFF:
            bad.append((t, "accepted_ny", mx))
    for t, col, mx in bad:
        log.error("hold-out: %s.%s reaches %s", t, col, mx)
    out.execute("DETACH DATABASE src")
    out.execute("VACUUM")
    out.close()
    if bad:
        sys.exit("hold-out check failed")
    for line in summary(args.out):
        print(line)


def summary(path: Path) -> list[str]:
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    q = lambda s: c.execute(s).fetchone()  # noqa: E731
    lines = [f"{t}: {q(f'SELECT COUNT(*) FROM {t}')[0]}" for (t,) in c.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()]
    lines.append("fetch errors: %s" % q("SELECT COUNT(*) FROM fetch_status "
                                        "WHERE status != 'ok'")[0])
    for k in ("open", "high", "low", "close"):
        med = q(f"SELECT {k}_diff FROM price_check WHERE {k}_diff IS NOT NULL "
                f"ORDER BY ABS({k}_diff) LIMIT 1 OFFSET (SELECT COUNT(*) / 2 FROM price_check)")
        n = q(f"SELECT COUNT(*) FROM price_check WHERE ABS({k}_diff) > {PRICE_FLAG}")[0]
        lines.append(f"price_check {k}: median |diff| {med and abs(med[0])}%, "
                     f"{n} over {PRICE_FLAG}%")
    lines.append("selection_check cl differs > 0.5%%: %s of %s" % (
        q("SELECT COUNT(*) FROM selection_check WHERE ABS(cl_now / cl_extract - 1) > 0.005")[0],
        q("SELECT COUNT(*) FROM selection_check")[0]))
    lines.append("coverage_gaps by kind/reason: %s" % c.execute(
        "SELECT kind, reason, COUNT(*) FROM coverage_gaps GROUP BY 1, 2").fetchall())
    return lines


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["setup", "bars", "earnings", "build"])
    p.add_argument("--db", required=True, type=Path)
    p.add_argument("--tickers", type=Path)
    p.add_argument("--refdata-db", type=Path)
    p.add_argument("--qgmi-extract", type=Path)
    p.add_argument("--out", type=Path)
    for name in ("orb-db", "tickers-csv", "refdata-db", "qgmi-extract"):
        add_origin_arg(p, name)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    {"setup": step_setup, "bars": step_bars, "earnings": step_earnings,
     "build": step_build}[args.step](args)


if __name__ == "__main__":
    main()
