#!/usr/bin/env python3
"""ndm's request for an opening range breakout backtest on alphanume's
Next-Day Movers picks (~/repos/analysis/ndm/proposals/eodhd2-ndm-orb.md,
reply eodhd2-ndm-orb.reply.md).

In-sample (Ian, 2026-12-01, matching orb's hold-out): picks dated
2024-01-31 to 2024-10-30, i.e. trade days to 2024-10-31. Nothing dated
after CUTOFF is parsed, fetched or written, here or in the extract.

Steps, all into one local db (--db, e.g. ~/data/ndm.db):
  setup     in-sample picks and Risk Regime labels from alphanume.db (raw
            bodies, parsed here), each with its available time;
            ticker_aliases copied from a refdata.db snapshot
  bars      EODHD 5m and daily bars for the picked tickers and SPY, through
            ticker_aliases and SYMBOL_OVERRIDE; one 5m request per ticker
            (its whole span, under the 600-day limit) and one daily
  earnings  SEC EDGAR: each ticker's company (EDGAR's ticker search, then
            the company's filing index), and its 8-K filings with Item
            2.02 (results of operations), with their acceptance time
  build     the extract (--out) and the request's checks

  build_ndm_extract.py setup    --db ~/data/ndm.db --alphanume-db ~/data/alphanume.db \\
      --refdata-db refdata.<date>.extract-ndm.db
  build_ndm_extract.py bars     --db ~/data/ndm.db
  build_ndm_extract.py earnings --db ~/data/ndm.db
  build_ndm_extract.py build    --db ndm.<date>.db --refdata-db refdata.<date>.extract-ndm.db \\
      --alphanume-db ~/data/alphanume.db --out ndm_insample_<date>.db

The matched controls (request items 5a/5b) wait for ndm's matching rule
and come as an add-on.
"""
import argparse
import json
import logging
import math
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as ec
import pandas as pd
import requests
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from build_qgmi_extract import git_commit  # noqa: E402
from build_qgmi_otreplica import ig_rows, same_issuer  # noqa: E402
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

log = logging.getLogger("build_ndm_extract")

FIRST_PICK = "2024-01-31"
LAST_PICK = "2024-10-30"
CUTOFF = "2024-10-31"           # last in-sample trade day; hold-out from 2024-11-01
NEXT_UTC_DATE = "2024-11-01"    # UTC times up to midnight New York on CUTOFF
LOOKBACK_5M = 20                # sessions of 5m bars before each trade day
LOOKBACK_DAILY = 250            # sessions of daily bars before the first trade day
EARNINGS_FROM = "2023-01-01"
PICK_PUBLISHED = (15, 30)       # New York; trial captures saw picks by 15:53
REGIME_PUBLISHED = (10, 10)     # New York, during the labelled session
BENCHMARK = "SPY"
# A picked ticker whose 2024 series EODHD keeps under another symbol: (symbol, reason).
SYMBOL_OVERRIDE = {
    "WOLF": ("WOLF_old2", "EODHD's WOLF is the stock issued when Wolfspeed left Chapter 11 "
                          "(series from 2025-09-29); the 2024 series is WOLF_old2"),
    "SPWR": ("SPWR_old", "EODHD's SPWR is SunPower Inc. (formerly Complete Solaria, which "
                         "took the name); SunPower Corporation's series is SPWR_old"),
    "PARA": ("PARA_old2", "EODHD's PARA is Parabolic Technologies; Paramount Global class B "
                          "is PARA_old2"),
}
# EDGAR company for a ticker EDGAR's ticker index no longer lists, or lists for
# another company; each checked against the company's own filing index
# (name and former names, data.sec.gov/submissions) on 2026-12-01.
CIK_OVERRIDE = {
    "SPWR": (867773, "SunPower Corp; EDGAR's SPWR is now another company"),
    "PARA": (813828, "Paramount Global (formerly ViacomCBS); EDGAR's PARA is another company"),
    "FFIE": (1805521, "Faraday Future Intelligent Electric, now ticker FFAI"),
    "NYCB": (910073, "New York Community Bancorp, now Flagstar (FLG)"),
    "RDFN": (1382821, "Redfin Corp, delisted"),
    "SAVA": (1069530, "Cassava Sciences, now Filana Therapeutics (FLNA)"),
    "BITF": (1812477, "Bitfarms Ltd, now Keel Infrastructure; files 6-K/40-F as a foreign "
                      "issuer in this period, so no 8-K earnings dates"),
    "GE": (40545, "General Electric Co; EODHD's name is GE Aerospace, the same company"),
    # CHANGED: controls whose ticker EDGAR's search no longer lists, or lists for a
    # later company; CIKs from EDGAR full-text search of 2024 10-Qs (period ticker shown)
    # or the company's own submissions with periodic reports in the period.
    "AKTS": (1584754, "Akoustis Technologies; EDGAR's search lists AKTS for another company"),
    "LIFE": (1339970, "aTyr Pharma; EDGAR's search lists LIFE for another company"),
    "BIG": (768835, "Big Lots Inc"),
    "BYON": (1130713, "Beyond, Inc. (formerly Overstock.com)"),
    "GLT": (41719, "Glatfelter Corp"),
    "SAVE": (1498710, "Spirit Airlines, Inc."),
    "MNMD": (1813814, "Mind Medicine (MindMed) Inc."),
    "IRBT": (1159167, "iRobot Corp"),
    "AFMD": (1608390, "Affimed N.V.; files 20-F as a foreign issuer, so no 8-K earnings "
                      "dates"),
    "TELL": (61398, "Tellurian Inc"),
    "TUP": (1008654, "Tupperware Brands Corp"),
    "VERV": (1840574, "Verve Therapeutics"),
    "PLL": (1728205, "Piedmont Lithium Inc. (EODHD: Ltd ADR, its form before 2021)"),
    "LEG": (58492, "Leggett & Platt Inc"),
}
UA = "Mozilla/5.0 (X11; Linux x86_64) eodhd2-research"
NY = ZoneInfo("America/New_York")
CAL = ec.get_calendar("XNYS")

_DDL = """
CREATE TABLE IF NOT EXISTS picks (
    pick_date TEXT NOT NULL, ticker TEXT NOT NULL, code TEXT NOT NULL,
    trade_date TEXT NOT NULL, ret REAL, absolute_move REAL,
    pick_available_at TEXT NOT NULL, result_available_at TEXT NOT NULL,
    PRIMARY KEY (pick_date, ticker));
CREATE TABLE IF NOT EXISTS risk_regime (
    date TEXT PRIMARY KEY, risk_regime INTEGER, available_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fetch_status (
    code TEXT NOT NULL, interval TEXT NOT NULL, symbol TEXT NOT NULL,
    from_date TEXT, to_date TEXT, status TEXT NOT NULL, rows INTEGER,
    first_date TEXT, last_date TEXT, error TEXT, fetched_at TEXT,
    PRIMARY KEY (code, interval));
CREATE TABLE IF NOT EXISTS edgar_company (
    ticker TEXT PRIMARY KEY, cik INTEGER, entity TEXT, edgar_tickers TEXT,
    former_names TEXT, eodhd_name TEXT, status TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS earnings_8k (
    ticker TEXT NOT NULL, cik INTEGER NOT NULL, accession TEXT NOT NULL,
    form TEXT NOT NULL, items TEXT, filing_date TEXT, report_date TEXT,
    accepted_utc TEXT NOT NULL, accepted_ny TEXT NOT NULL, first_session_after TEXT,
    PRIMARY KEY (ticker, accession));
CREATE TABLE IF NOT EXISTS periodic_reports (
    ticker TEXT NOT NULL, cik INTEGER NOT NULL, accession TEXT NOT NULL,
    form TEXT NOT NULL, items TEXT, filing_date TEXT, report_date TEXT,
    accepted_utc TEXT NOT NULL, accepted_ny TEXT NOT NULL, first_session_after TEXT,
    PRIMARY KEY (ticker, accession));
"""
PERIODIC_FORMS = ("10-Q", "10-K", "20-F", "40-F")


def ny_utc(d: str, hm: tuple[int, int]) -> str:
    return (datetime.fromisoformat(d).replace(hour=hm[0], minute=hm[1], tzinfo=NY)
            .astimezone(timezone.utc).isoformat(timespec="seconds"))


def session_close_utc(d: str) -> str:
    return CAL.session_close(d).isoformat(timespec="seconds")


def first_session_after(ts_utc: datetime) -> str:
    """The first session whose open is after ts (a filing at 07:00 applies to
    that day's session, one at 16:05 to the next)."""
    d = pd.Timestamp(ts_utc.astimezone(NY).date())
    s = CAL.date_to_session(d, direction="next")
    while CAL.session_open(s) <= ts_utc:
        s = CAL.next_session(s)
    return s.date().isoformat()


def alphanume_records(conn: sqlite3.Connection, job: str) -> list[dict]:
    out = []
    for (wid,) in conn.execute("SELECT id FROM windows WHERE job = ? AND capture = 'history' "
                               "AND NOT superseded", (job,)):
        for (body,) in conn.execute("SELECT body FROM raw_responses WHERE window_id = ? "
                                    "ORDER BY page", (wid,)):
            d = json.loads(body)
            out += d.get("data", d) if isinstance(d, dict) else d
    return out


def code_of(ticker: str) -> str:
    return f"{ticker}.US"


def symbol_of(ticker: str) -> str:
    return code_of(SYMBOL_OVERRIDE.get(ticker, (ticker,))[0])


# ---------------------------------------------------------------- setup
def step_setup(args) -> None:
    an = sqlite3.connect(f"file:{args.alphanume_db}?mode=ro", uri=True)
    picks = [r for r in alphanume_records(an, "ndm") if FIRST_PICK <= r["date"] <= LAST_PICK]
    regime = [r for r in alphanume_records(an, "risk_regime")
              if EARNINGS_FROM <= r["date"] <= CUTOFF]
    an.close()
    db = sqlite3.connect(args.db)
    db.executescript(_DDL)
    rows = []
    for r in picks:
        trade = CAL.next_session(r["date"]).date().isoformat()
        assert trade <= CUTOFF, r
        rows.append((r["date"], r["ticker"], code_of(r["ticker"]), trade, r["return"],
                     r["absolute_move"], ny_utc(r["date"], PICK_PUBLISHED),
                     session_close_utc(trade)))
    db.execute("DELETE FROM picks")
    db.executemany("INSERT INTO picks VALUES (?,?,?,?,?,?,?,?)", rows)
    db.execute("DELETE FROM risk_regime")
    db.executemany("INSERT INTO risk_regime VALUES (?,?,?)",
                   [(r["date"], r["risk_regime"], ny_utc(r["date"], REGIME_PUBLISHED))
                    for r in regime])
    db.execute("ATTACH DATABASE ? AS ref", (f"file:{args.refdata_db}?mode=ro",))
    db.execute("DROP TABLE IF EXISTS main.ticker_aliases")
    db.execute(db.execute("SELECT sql FROM ref.sqlite_master WHERE name = 'ticker_aliases'"
                          ).fetchone()[0])
    db.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
    db.commit()
    log.info("%d picks (%d dates, %d tickers), %d regime labels, %d aliases",
             len(rows), len({r[0] for r in rows}), len({r[1] for r in rows}), len(regime),
             db.execute("SELECT COUNT(*) FROM ticker_aliases").fetchone()[0])
    db.close()


# ---------------------------------------------------------------- bars
def windows(db: sqlite3.Connection) -> dict[str, set[str]]:
    """{code: sessions needed in 5m}: each trade day and the LOOKBACK_5M
    sessions before it; the benchmark gets every pick's window."""
    out: dict[str, set[str]] = {}
    for code, trade in db.execute("SELECT code, trade_date FROM picks"):
        days = {s.date().isoformat() for s in CAL.sessions_window(trade, -(LOOKBACK_5M + 1))}
        out.setdefault(code, set()).update(days)
        out.setdefault(code_of(BENCHMARK), set()).update(days)
    return out


def daily_start(db: sqlite3.Connection) -> str:
    first = db.execute("SELECT MIN(trade_date) FROM picks").fetchone()[0]
    return CAL.sessions_window(first, -(LOOKBACK_DAILY + 1))[0].date().isoformat()


def record(db: Database, code, interval, symbol, start, end, status, pdf=None, error=None):
    dcol = "local_date" if interval == "5m" else "date"
    first = last = None
    if pdf is not None and len(pdf):
        first, last = str(min(pdf[dcol])), str(max(pdf[dcol]))
    db.conn.execute("INSERT OR REPLACE INTO fetch_status VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (code, interval, symbol, start, end, status,
                     None if pdf is None else len(pdf), first, last, error,
                     datetime.now(timezone.utc).isoformat(timespec="seconds")))
    db.conn.commit()


def step_bars(args) -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    with Database(args.db) as db:
        need = windows(db.conn)
        dstart = daily_start(db.conn)
        tickers = {c: c[:-3] for c in need}
        for code in sorted(need):
            symbol = symbol_of(tickers[code])
            for interval in ("1d", "5m"):
                done = db.conn.execute("SELECT status FROM fetch_status WHERE code = ? AND "
                                       "interval = ?", (code, interval)).fetchone()
                if done and done[0] == "ok":
                    continue
                if interval == "1d":
                    start, end = dstart, CUTOFF
                else:
                    start, end = min(need[code]), max(need[code])
                try:
                    if interval == "1d":
                        pdf = _fetch_daily_resolved(db, symbol, token, date.fromisoformat(start),
                                                    date.fromisoformat(end))
                        pdf = pdf[pdf["date"] <= date.fromisoformat(CUTOFF)].copy()
                    else:
                        assert (date.fromisoformat(end) - date.fromisoformat(start)).days < 600
                        f = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
                                .timestamp())
                        t = int((datetime.fromisoformat(end) + timedelta(days=1))
                                .replace(tzinfo=timezone.utc).timestamp())
                        pdf = add_local_time(_fetch_intraday_resolved(db, symbol, token, "5m",
                                                                      f, t))
                        pdf = pdf[pdf["local_date"] <= date.fromisoformat(CUTOFF)].copy()
                    pdf["code"] = code  # an override's bars carry the picked ticker
                    pandas2sqlite(pdf, db.conn, "daily" if interval == "1d" else "intraday_5m")
                    record(db, code, interval, symbol, start, end, "ok", pdf=pdf)
                    log.info("%s %s: %d rows", code, interval, len(pdf))
                except Exception as e:  # recorded; the extract lists it
                    log.warning("%s %s: %s: %s", code, interval, type(e).__name__, e)
                    record(db, code, interval, symbol, start, end, "error",
                           error=_redact_token(f"{type(e).__name__}: {e}")[:500])
                time.sleep(0.05)


# ---------------------------------------------------------------- earnings
def _sec(url: str, params: dict | None = None) -> requests.Response:
    for attempt in range(4):
        r = requests.get(url, params=params, headers={"User-Agent": UA}, timeout=60)
        if r.status_code == 200:
            time.sleep(0.25)  # SEC asks for at most 10 requests a second
            return r
        log.warning("%s: HTTP %d", url, r.status_code)
        time.sleep(2 * (attempt + 1))
    r.raise_for_status()
    return r


def eodhd_names() -> dict[str, str]:
    """Names from EODHD's symbol lists (fetched 2026-11-29 into otreplica.db)."""
    out = {}
    p = Path.home() / "data" / "otreplica.db"
    if p.exists():
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        for listing, body in c.execute("SELECT listing, body FROM eodhd_lists "
                                       "ORDER BY listing = 'current'"):
            for r in json.loads(body):
                out[r["Code"]] = r.get("Name")
        c.close()
    return out


def filings(cik: int) -> tuple[dict, list[dict]]:
    sub = _sec(f"https://data.sec.gov/submissions/CIK{cik:010d}.json").json()
    blocks = [sub["filings"]["recent"]]
    for f in sub["filings"].get("files", []):
        if f["filingTo"] >= EARNINGS_FROM and f["filingFrom"] <= CUTOFF:
            blocks.append(_sec(f"https://data.sec.gov/submissions/{f['name']}").json())
    rows = []
    for b in blocks:
        for i in range(len(b["accessionNumber"])):
            rows.append({k: b[k][i] for k in ("accessionNumber", "form", "items", "filingDate",
                                               "reportDate", "acceptanceDateTime")})
    return sub, rows


def step_earnings(args) -> None:
    db = sqlite3.connect(args.db)
    db.executescript(_DDL)
    tickers = [t for (t,) in db.execute("SELECT DISTINCT ticker FROM picks ORDER BY ticker")]
    earnings_for(db, tickers, {t: s for t, (s, _) in SYMBOL_OVERRIDE.items()})
    db.close()


def cik_by_name(eodhd_name: str | None, ticker_hits: list[dict]) -> int | str | None:
    """CHANGED: the CIK for a ticker EDGAR's search no longer lists (delisted, taken
    over, renamed): among EDGAR entities found by the ticker or by EODHD's name
    whose name starts with the same word, the one that filed a periodic report
    (10-Q/10-K/20-F/40-F) in EARNINGS_FROM..CUTOFF. Returns the CIK if exactly
    one does, else a note saying why not (None without a name)."""
    if not eodhd_name:
        return None
    query = re.sub(r"[^\w\s&-]", " ", eodhd_name)
    hits = ticker_hits + _sec("https://efts.sec.gov/LATEST/search-index",
                              {"keysTyped": query}).json()["hits"]["hits"]
    ciks = []
    for h in hits:
        if same_issuer(h["_source"].get("entity"), eodhd_name) and int(h["_id"]) not in ciks:
            ciks.append(int(h["_id"]))
    filers = []
    for cik in ciks[:6]:
        _, rows = filings(cik)
        if any(r["form"] in PERIODIC_FORMS and EARNINGS_FROM <= r["filingDate"] <= CUTOFF
               for r in rows):
            filers.append(cik)
    if len(filers) == 1:
        return filers[0]
    return (f"name search: {len(filers)} same-named filers with periodic reports"
            + (f" (CIKs {', '.join(map(str, filers))})" if filers else ""))


def earnings_for(db: sqlite3.Connection, tickers: list[str], symbols: dict[str, str]) -> None:
    """EDGAR company and Item 2.02 8-Ks for each ticker into db's edgar_company,
    earnings_8k and periodic_reports. symbols: {ticker: EODHD symbol} where
    EODHD keeps the period's company under another symbol (for its name)."""
    names = eodhd_names()
    for t in tickers:
        if db.execute("SELECT 1 FROM edgar_company WHERE ticker = ?", (t,)).fetchone():
            continue
        eodhd_name = names.get(symbols.get(t, t))
        by_name = None
        if t in CIK_OVERRIDE:
            match = [{"_id": CIK_OVERRIDE[t][0]}]
        else:
            hits = _sec("https://efts.sec.gov/LATEST/search-index",
                        {"keysTyped": t}).json()["hits"]["hits"]
            match = [h for h in hits if t in [x.strip() for x in
                                              (h["_source"].get("tickers") or "").split(",")]]
            if not match:  # CHANGED: EDGAR drops a ticker once it stops trading under it
                by_name = cik_by_name(eodhd_name, hits)
                if isinstance(by_name, int):
                    match = [{"_id": by_name}]
        if not match:
            note = "no EDGAR company lists this ticker now" + (f"; {by_name}" if by_name else "")
            db.execute("INSERT INTO edgar_company (ticker, eodhd_name, status, note) "
                       "VALUES (?,?,?,?)", (t, eodhd_name, "unmapped", note))
            db.commit()
            log.warning("%s: no EDGAR company (%s)", t, by_name or "no name match")
            continue
        cik = int(match[0]["_id"])
        sub, rows = filings(cik)
        former = "; ".join(f"{f['name']} (to {f['to'][:10]})" for f in sub.get("formerNames", []))
        names_ok = same_issuer(sub["name"], eodhd_name) or any(
            same_issuer(f["name"], eodhd_name) for f in sub.get("formerNames", []))
        status = "ok" if names_ok or t in CIK_OVERRIDE else "check_name"
        note = CIK_OVERRIDE.get(t, (None, None))[1]
        if by_name is not None:  # CHANGED
            status = "ok_by_name" if names_ok else "check_name"
            note = ("matched by EODHD's name: EDGAR no longer lists the ticker, and this is "
                    "the only same-named filer with periodic reports in the period")
        db.execute("INSERT INTO edgar_company VALUES (?,?,?,?,?,?,?,?)",
                   (t, cik, sub["name"], ",".join(sub.get("tickers", [])), former,
                    eodhd_name, status, note))
        n = 0
        for f in rows:
            if f["form"] in ("8-K", "8-K/A") and "2.02" in (f["items"] or ""):
                table = "earnings_8k"
            elif f["form"] in PERIODIC_FORMS:
                table = "periodic_reports"
            else:
                continue
            acc = datetime.fromisoformat(f["acceptanceDateTime"].replace("Z", "+00:00"))
            acc_ny = acc.astimezone(NY)
            if not (EARNINGS_FROM <= acc_ny.date().isoformat() <= CUTOFF):
                continue
            fs = first_session_after(acc)
            db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (t, cik, f["accessionNumber"], f["form"], f["items"], f["filingDate"],
                        f["reportDate"], acc.isoformat(timespec="seconds"),
                        acc_ny.isoformat(timespec="seconds"), fs if fs <= CUTOFF else None))
            n += table == "earnings_8k"
        db.commit()
        log.info("%s: CIK %d %s (%s), %d 8-K 2.02 filings", t, cik, sub["name"], status, n)


# ---------------------------------------------------------------- build
def name_at_cutoff(current: str, former: str | None) -> str:
    """The company's EDGAR name on CUTOFF: the former name whose end date is
    the first after CUTOFF, else the current name (nothing later leaks)."""
    names = re.findall(r"(.+?) \(to (\d{4}-\d{2}-\d{2})\)(?:; |$)", former or "")
    later = sorted((to, n) for n, to in names if to > CUTOFF)
    return later[0][1] if later else current


_OUT_DDL = """
CREATE TABLE picks (pick_date TEXT, ticker TEXT, code TEXT, trade_date TEXT, ret REAL,
    absolute_move REAL, pick_available_at TEXT, result_available_at TEXT,
    earnings_8k_session INTEGER, PRIMARY KEY (pick_date, ticker));
CREATE TABLE sessions (date TEXT PRIMARY KEY, open_utc TEXT, close_utc TEXT,
    early_close INTEGER);
CREATE TABLE splits (code TEXT, date TEXT, factor REAL, cl_ratio REAL, ac_ratio REAL,
    PRIMARY KEY (code, date));
CREATE TABLE volume_ratio (code TEXT, date TEXT, vo_5m INTEGER, vo_daily INTEGER,
    ratio REAL, bars INTEGER, bars_with_volume INTEGER, PRIMARY KEY (code, date));
CREATE TABLE ig (trade_date TEXT, code TEXT, ig_code TEXT, renamed_on TEXT,
    snapshot_age_days INTEGER, {ig_cols}, PRIMARY KEY (trade_date, code));
CREATE TABLE return_check (pick_date TEXT, ticker TEXT, ndm_return REAL,
    eodhd_return REAL, diff REAL, PRIMARY KEY (pick_date, ticker));
CREATE TABLE coverage_gaps (pick_date TEXT, ticker TEXT, trade_date TEXT, reason TEXT);
CREATE TABLE symbol_override (ticker TEXT PRIMARY KEY, eodhd_symbol TEXT, reason TEXT);
CREATE TABLE edgar_company (ticker TEXT PRIMARY KEY, cik INTEGER, entity_at_cutoff TEXT,
    earnings_8k INTEGER, periodic_reports INTEGER);
CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
"""


def step_build(args) -> None:
    sources = {**source_info("ndm_db", args.db, args.ndm_db_origin),
               **source_info("alphanume_db", args.alphanume_db, args.alphanume_db_origin),
               **source_info("refdata_db", args.refdata_db, args.refdata_db_origin)}
    if args.out.exists():
        sys.exit(f"{args.out} exists")
    src = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    out = sqlite3.connect(args.out)
    ig_cols = [c for c in IG_COLUMNS if c != "code"]
    out.executescript(_OUT_DDL.replace("{ig_cols}", ", ".join(ig_cols)))
    for t in ("intraday_5m", "daily", "fetch_status", "risk_regime",
              "earnings_8k", "periodic_reports"):
        out.execute(src.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)
                                ).fetchone()[0].replace("IF NOT EXISTS ", ""))
    out.execute("ATTACH DATABASE ? AS src", (f"file:{args.db}?mode=ro",))

    need = windows(src)
    picks = src.execute("SELECT * FROM picks ORDER BY pick_date, ticker").fetchall()
    earn = {(t, s) for t, s in src.execute("SELECT ticker, first_session_after FROM earnings_8k")}
    # NULL, not 0, where the company files no Item 2.02 8-Ks at all (foreign issuers)
    mapped = {t for (t,) in src.execute("SELECT DISTINCT e.ticker FROM edgar_company e JOIN "
                                        "earnings_8k k USING (ticker) WHERE e.status = 'ok'")}
    out.executemany("INSERT INTO picks VALUES (?,?,?,?,?,?,?,?,?)",
                    [(*p, (1 if (p[1], p[3]) in earn else 0) if p[1] in mapped else None)
                     for p in picks])

    # 5m: each code's windows only
    out.execute("CREATE TEMP TABLE want (code TEXT, d TEXT, PRIMARY KEY (code, d))")
    out.executemany("INSERT INTO want VALUES (?,?)", [(c, d) for c, ds in need.items() for d in ds])
    out.execute("INSERT INTO intraday_5m SELECT i.* FROM src.intraday_5m i JOIN want w "
                "ON i.code = w.code AND i.local_date = w.d")
    out.execute("INSERT INTO daily SELECT * FROM src.daily WHERE date <= ?", (CUTOFF,))
    for t, cik, entity, former in src.execute(
            "SELECT ticker, cik, entity, former_names FROM edgar_company"):
        out.execute("INSERT INTO edgar_company VALUES (?,?,?,?,?)", (
            t, cik, name_at_cutoff(entity, former),
            src.execute("SELECT COUNT(*) FROM earnings_8k WHERE ticker = ?", (t,)).fetchone()[0],
            src.execute("SELECT COUNT(*) FROM periodic_reports WHERE ticker = ?", (t,)
                        ).fetchone()[0]))
    for t in ("fetch_status", "earnings_8k", "periodic_reports"):
        out.execute(f"INSERT INTO {t} SELECT * FROM src.{t}")
    out.execute("INSERT INTO risk_regime SELECT * FROM src.risk_regime WHERE date <= ?", (CUTOFF,))
    out.executemany("INSERT INTO symbol_override VALUES (?,?,?)",
                    [(t, s + ".US", "EODHD keeps this company's series for the period under "
                      "this symbol; the plain symbol is another security there now")
                     for t, (s, _) in SYMBOL_OVERRIDE.items()])

    lo = min(min(v) for v in need.values())
    out.executemany("INSERT INTO sessions VALUES (?,?,?,?)", [
        (s.date().isoformat(), CAL.session_open(s).isoformat(), CAL.session_close(s).isoformat(),
         int(CAL.session_close(s).tz_convert(NY).hour < 16))
        for s in CAL.sessions_in_range(lo, CUTOFF)])

    # splits, from daily ac against cl (as eodhd_io._splits_after)
    dd = pd.read_sql("SELECT code, date, cl, ac FROM daily ORDER BY code, date", out)
    srows = []
    for code, g in dd.groupby("code"):
        rc, ra = g["cl"] / g["cl"].shift(), g["ac"] / g["ac"].shift()
        for d, c, a in zip(g["date"], rc, ra):
            if pd.notna(c) and pd.notna(a) and c > 0 and a > 0:
                f = a / c
                if (f > 1.25 or f < 0.8) and abs(math.log(c)) > abs(math.log(a)):
                    srows.append((code, d, round(f, 4), round(c, 4), round(a, 4)))
    out.executemany("INSERT INTO splits VALUES (?,?,?,?,?)", srows)

    out.execute("""INSERT INTO volume_ratio
        SELECT i.code, i.local_date, SUM(i.vo), d.vo,
               CASE WHEN d.vo > 0 THEN ROUND(1.0 * SUM(i.vo) / d.vo, 4) END,
               COUNT(*), SUM(i.vo > 0)
        FROM intraday_5m i LEFT JOIN daily d ON d.code = i.code AND d.date = i.local_date
        GROUP BY i.code, i.local_date""")

    # IG: the latest file IG generated before the trade day (the trade day's own
    # file is generated about 23:00 UTC, after the close)
    keyed: dict[str, list[str]] = {}
    back = {}
    for p in picks:
        k = (date.fromisoformat(p[3]) - timedelta(days=1)).isoformat()
        keyed.setdefault(k, []).append(p[2])
        back[k] = p[3]
    rows = ig_rows(args.refdata_db, {k: sorted(set(v)) for k, v in keyed.items()})
    out.executemany(f"INSERT OR REPLACE INTO ig VALUES ({','.join('?' * (5 + len(ig_cols)))})",
                    [(back[r[0]], r[1], r[2], r[3], r[4] + 1, *r[5:]) for r in rows])

    # checks
    ac = {(c, d): a for c, d, a in out.execute("SELECT code, date, ac FROM daily")}
    sess = {}
    for p in picks:
        pick, tick, code, trade, ret = p[0], p[1], p[2], p[3], p[4]
        a0, a1 = ac.get((code, pick)), ac.get((code, trade))
        er = round((a1 / a0 - 1) * 100, 2) if a0 and a1 else None
        out.execute("INSERT INTO return_check VALUES (?,?,?,?,?)",
                    (pick, tick, ret, er, None if er is None or ret is None
                     else round(ret - er, 2)))
        bars = sess.setdefault(code, {d: v for d, v in out.execute(
            "SELECT local_date, SUM(vo > 0) FROM intraday_5m WHERE code = ? GROUP BY local_date",
            (code,))})
        if trade not in bars:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pick, tick, trade, "no 5m bars on the trade day"))
        elif not bars[trade]:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pick, tick, trade, "5m bars on the trade day, none with volume"))
        missing = [d for d in CAL.sessions_window(trade, -(LOOKBACK_5M + 1))
                   if d.date().isoformat() not in bars]
        if missing:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pick, tick, trade, f"{len(missing)} lookback sessions with no 5m bars"))
        if (code, trade) not in ac:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pick, tick, trade, "no daily bar on the trade day"))

    info = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "eodhd2_commit": git_commit(), "request": "ndm/proposals/eodhd2-ndm-orb.md",
            "in_sample": f"picks {FIRST_PICK}..{LAST_PICK}, trade days to {CUTOFF}",
            "holdout": "picks dated 2024-10-31 onward (trade days from 2024-11-01); "
                       "Ian 2026-12-01", "lookback_5m_sessions": str(LOOKBACK_5M),
            "lookback_daily_sessions": str(LOOKBACK_DAILY), **sources}
    out.executemany("INSERT INTO extract_info VALUES (?,?)", sorted(info.items()))
    out.commit()

    # hold-out: no date after CUTOFF in any table (date and time columns alike;
    # result_available_at is the trade day's close, at most CUTOFF's)
    bad = []
    for (t,) in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if t == "extract_info":
            continue
        for col in [r[1] for r in out.execute(f"PRAGMA table_info({t})")]:
            if col == "fetched_at":  # when eodhd2 fetched, not market data
                continue
            if any(k in col for k in ("date", "_at", "_utc", "_ny", "renamed_on",
                                      "session", "source_modified")):
                mx = out.execute(f"SELECT MAX(substr({col}, 1, 10)) FROM {t} "
                                 f"WHERE typeof({col}) = 'text' "
                                 f"AND {col} GLOB '[12][0-9][0-9][0-9]-*'"
                                 ).fetchone()[0]
                # a UTC time on the cut-off's evening in New York is the next UTC date
                limit = NEXT_UTC_DATE if col.endswith(("_utc", "_at")) else CUTOFF
                if mx and mx > limit:
                    bad.append((t, col, mx))
    if out.execute("SELECT MAX(substr(accepted_ny, 1, 10)) FROM earnings_8k").fetchone()[0] \
            > CUTOFF:
        bad.append(("earnings_8k", "accepted_ny", "after cut-off"))
    if (out.execute("SELECT MAX(substr(accepted_ny, 1, 10)) FROM periodic_reports").fetchone()[0]
            or "") > CUTOFF:
        bad.append(("periodic_reports", "accepted_ny", "after cut-off"))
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
    lines = []
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
        lines.append(f"{t}: {c.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")
    lines.append("return_check |diff| > 0.5: " + str(c.execute(
        "SELECT COUNT(*) FROM return_check WHERE ABS(diff) > 0.5").fetchone()[0]))
    lines.append("return_check no EODHD return: " + str(c.execute(
        "SELECT COUNT(*) FROM return_check WHERE eodhd_return IS NULL").fetchone()[0]))
    return lines


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["setup", "bars", "earnings", "build"])
    p.add_argument("--db", required=True, type=Path)
    p.add_argument("--alphanume-db", type=Path)
    p.add_argument("--refdata-db", type=Path)
    p.add_argument("--out", type=Path)
    for name in ("ndm-db", "alphanume-db", "refdata-db"):
        add_origin_arg(p, name)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    {"setup": step_setup, "bars": step_bars, "earnings": step_earnings,
     "build": step_build}[args.step](args)


if __name__ == "__main__":
    main()
