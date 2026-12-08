#!/usr/bin/env python3
"""qgmi's hold-out extract (~/repos/analysis/qgmi/proposals/eodhd2-holdout.md):
the months its in-sample extract left out, built after qgmi froze its
strategy (tag `qgmi-frozen`, Ian, 2026-12-03 AEDT).

Same contract as qgmi_insample_2026-10-29.db and qgmi_otreplica_2026-11-30.db
(build_qgmi_extract.py, build_qgmi_otreplica.py), in one file, with the
reused-symbol fix of build_qgmi_reuse.py applied and marked (Ian,
2026-12-02: build it with the fix and a marker column):
- `daily` holds the corrected bars; `reuse_fix` = 1 marks a bar taken from
  an earlier holder's `<symbol>_old*` series, `eodhd_symbol` says which;
- `daily_replaced` holds the plain-symbol bars those replaced, so the
  extract can also be run exactly as the in-sample one was built.

Dates:
- rebalances: QGMI's pick dates from FIRST_HOLDOUT to the last Alphanume has;
- the replica also covers each later month's first session up to
  REPLICA_THROUGH, its lists from the daily capture where it exists;
- bars from LOOKBACK_DAYS before a code's first hold-out date (never
  before FIRST_HOLDOUT - LOOKBACK_DAYS) to BARS_THROUGH, the session after
  REPLICA_THROUGH.

Steps, into one local work db (--db, e.g. ~/data/qgmi_holdout.db):
  names   the in-sample archive's list names (--otreplica-db), so an index
          option listed by symbol alone is still read as one
  lists   Wayback captures of the weeklys lists from LISTS_FROM on, the
          daily capture's raw lists (--optionable-raw), EODHD's symbol lists
  bars    every code's daily bars, plain symbol, through ticker_aliases
          (copied from --refdata-db); refuses until SPY has a BARS_THROUGH bar
  old     the raw daily CSV of every `_old` variant of those codes
  build   the extract (--out) and the request's acceptance checks

  build_qgmi_holdout.py lists --db ~/data/qgmi_holdout.db \\
      --optionable-raw ~/data/optionable_raw
  build_qgmi_holdout.py bars --db ~/data/qgmi_holdout.db \\
      --alphanume-db alphanume.db --refdata-db refdata.db --optionable-db optionable.db
  build_qgmi_holdout.py old --db ~/data/qgmi_holdout.db --alphanume-db alphanume.db \\
      --optionable-db optionable.db
  build_qgmi_holdout.py build --db qgmi_holdout.<date>.db --alphanume-db alphanume.db \\
      --refdata-db refdata.db --optionable-db optionable.db --out qgmi_holdout_<date>.db
"""
import argparse
import csv
import gzip
import io
import json
import logging
import os
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import build_qgmi_reuse as R  # noqa: E402
from build_qgmi_extract import (  # noqa: E402
    NOTIONAL_MIN,
    PRICE_MISMATCH,
    SECTOR_ETF,
    classify_bar,
    git_commit,
    history_rows,
    price_ratio,
)
from build_qgmi_otreplica import (  # noqa: E402
    CDX,
    EODHD_LIST,
    MAX_LIST_AGE_DAYS,
    MIN_LIST_ROWS,
    SCHEMA,
    SOURCES,
    WAYBACK,
    _get,
    ig_rows,
    list_date,
    lists_in_force,
    occ_names_now,
    parse_capture,
    replica_rows,
)
from extract_source import add_origin_arg, source_info  # noqa: E402
from get_ig_margins import OUTPUT_COLUMNS as IG_COLUMNS  # noqa: E402
from get_optionable import parse_occ_weeklys  # noqa: E402
from get_universe_daily import (  # noqa: E402
    _DDL_STATUS,
    BENCHMARKS,
    LOOKBACK_DAYS,
    eodhd_code,
    record,
)

import eodhd_share  # noqa: E402
from eodhd_io import (  # noqa: E402
    Database,
    _fetch_daily_resolved,
    _get_calendar,
    _redact_token,
    pandas2sqlite,
)

FIRST_HOLDOUT = date(2024, 11, 1)
REPLICA_THROUGH = date(2026, 12, 1)
BARS_THROUGH = date(2026, 12, 2)     # the session after REPLICA_THROUGH
LISTS_FROM = "20240501"              # Wayback captures in force on FIRST_HOLDOUT, and after
FETCH_FROM = FIRST_HOLDOUT - timedelta(days=LOOKBACK_DAYS)
# the daily capture's raw files (get_optionable.py) and the Wayback source
# each matches (same URL and format)
DAILY_RAW = {"cboe_weeklys.csv.gz": "cboe_csv", "occ_weeklys.csv.gz": "occ_csv",
             "nyse_arca_weeklys.html.gz": "nyse_arca",
             "nyse_american_weeklys.html.gz": "nyse_american"}
DAILY_RAW_TIME = "183000"            # the capture runs at 18:30 New York

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    force=True)
log = logging.getLogger("build_qgmi_holdout")


# ---- dates ------------------------------------------------------------------

def next_month(d: date) -> date:
    """The first calendar day of the month after d's."""
    return date(d.year + d.month // 12, d.month % 12 + 1, 1)


def month_firsts(start: date, end: date) -> list[str]:
    """First NYSE session of each month from start's month to end's."""
    cal = _get_calendar("US")
    sessions = cal.sessions_in_range(start.isoformat(), end.isoformat())
    out, seen = [], set()
    for s in sessions:
        if (s.year, s.month) not in seen:
            seen.add((s.year, s.month))
            out.append(s.date().isoformat())
    return out


def holdout_rebalances(alpha: sqlite3.Connection) -> list[str]:
    return sorted({r["date"] for r in history_rows(alpha, "qgmi")
                   if r["date"] >= FIRST_HOLDOUT.isoformat()})


def replica_dates(rebalances: list[str]) -> list[str]:
    last = date.fromisoformat(rebalances[-1])
    later = [d for d in month_firsts(next_month(last), REPLICA_THROUGH)
             if d > rebalances[-1]]
    return rebalances + later


# ---- lists ------------------------------------------------------------------

def store_capture(db, source, ts, url, body) -> None:
    as_of, rows = parse_capture(source, body)
    err = None if len(rows) >= MIN_LIST_ROWS else f"only {len(rows)} tickers"
    db.execute("INSERT INTO wb_captures VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (source, ts, url, body, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                len(rows), as_of, err))
    db.executemany("INSERT INTO wb_rows VALUES (?, ?, ?, ?)",
                   ((source, ts, t, n) for t, n in rows.items()))
    if source == "occ_csv":
        raw = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
        eff = parse_occ_weeklys(raw.decode("utf-8", errors="replace"))[2]
        db.executemany("INSERT INTO wb_effective VALUES (?, ?, ?, ?)",
                       ((source, ts, t, e) for t, e in eff.items()))
    db.commit()
    log.info("  %s %s: %d tickers%s", source, ts, len(rows), f" ({err})" if err else "")


def step_lists(args) -> None:
    db = sqlite3.connect(args.db)
    db.executescript(SCHEMA)
    to = REPLICA_THROUGH.strftime("%Y%m%d")
    for source, (url, _since) in SOURCES.items():
        r = _get(CDX, {"url": url, "from": LISTS_FROM, "to": to, "filter": "statuscode:200",
                       "collapse": "timestamp:8", "fl": "timestamp,original"})
        caps = [ln.split() for ln in r.text.splitlines() if ln.strip()]
        log.info("%s: %d captures", source, len(caps))
        for ts, original in caps:
            if ts[:8] >= to or db.execute("SELECT 1 FROM wb_captures WHERE source = ? "
                                          "AND ts = ?", (source, ts)).fetchone():
                continue
            body = _get(WAYBACK.format(ts=ts, url=original)).content
            store_capture(db, source, ts, original, body)
            time.sleep(2)
    # the daily capture (get_optionable.py) from 2026-11-26, stored like a capture
    for day in sorted(p for p in args.optionable_raw.iterdir() if p.is_dir()):
        if day.name >= REPLICA_THROUGH.isoformat():
            continue
        for fname, source in DAILY_RAW.items():
            f = day / fname
            ts = day.name.replace("-", "") + DAILY_RAW_TIME
            if not f.exists() or db.execute("SELECT 1 FROM wb_captures WHERE source = ? "
                                            "AND ts = ?", (source, ts)).fetchone():
                continue
            store_capture(db, source, ts, f"optionable_raw/{day.name}/{fname}", f.read_bytes())
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    for listing, extra in (("current", {}), ("delisted", {"delisted": 1})):
        if db.execute("SELECT 1 FROM eodhd_lists WHERE listing = ?", (listing,)).fetchone():
            continue
        body = _get(EODHD_LIST, {"api_token": token, "fmt": "json", **extra}).content
        if len(json.loads(body)) < 10000:
            raise RuntimeError(f"EODHD {listing} list too short")
        db.execute("INSERT INTO eodhd_lists VALUES (?, ?, ?)", (listing, body,
                   datetime.now(timezone.utc).isoformat(timespec="seconds")))
        db.commit()
    db.close()


# ---- the codes --------------------------------------------------------------

def membership(alpha: sqlite3.Connection, work: sqlite3.Connection, optionable_db: Path):
    """(rebalances, replica dates, picks rows, snapshot rows, replica rows,
    {code: (ticker, first hold-out date)})."""
    rebs = holdout_rebalances(alpha)
    rdates = replica_dates(rebs)
    lo = FIRST_HOLDOUT.isoformat()
    picks = [r for r in history_rows(alpha, "qgmi") if r["date"] >= lo]
    snap = [r for r in history_rows(alpha, "optionable") if r["date"] >= lo]
    rep = replica_rows(work, rdates, occ_names_now(optionable_db))
    first: dict[str, tuple[str, str]] = {}

    def add(code, ticker, d):
        if code not in first or d < first[code][1]:
            first[code] = (ticker, d)
    for r in picks + snap:
        add(eodhd_code(r["ticker"]), r["ticker"], r["date"])
    for r in rep:
        if r["member"]:
            add(r["code"], r["ticker"], r["date"])
    for t in BENCHMARKS:
        add(eodhd_code(t), t, lo)
    return rebs, rdates, picks, snap, rep, first


def fetch_start(first_date: str) -> date:
    return max(FETCH_FROM, date.fromisoformat(first_date) - timedelta(days=LOOKBACK_DAYS))


def step_names(args) -> None:
    """Copy the in-sample archive's list names (otreplica.db, captures to
    2024-09) into `prior_names`, so the replica reads a ticker as an index
    option or ADR from any list, as it did in-sample."""
    src = sqlite3.connect(f"file:{args.otreplica_db}?mode=ro", uri=True)
    rows = src.execute("SELECT DISTINCT ticker, name FROM wb_rows WHERE name IS NOT NULL "
                       "AND name != ''").fetchall()
    last = src.execute("SELECT MAX(ts) FROM wb_captures").fetchone()[0]
    src.close()
    if last[:8] >= FIRST_HOLDOUT.strftime("%Y%m%d"):
        raise SystemExit(f"{args.otreplica_db} has captures from {last}, in the hold-out")
    db = sqlite3.connect(args.db)
    db.execute("DROP TABLE IF EXISTS prior_names")
    db.execute("CREATE TABLE prior_names (ticker TEXT NOT NULL, name TEXT NOT NULL, "
               "PRIMARY KEY (ticker, name))")
    db.executemany("INSERT INTO prior_names VALUES (?, ?)", rows)
    db.commit()
    log.info("prior_names: %d (ticker, name) pairs, captures to %s", len(rows), last)


# ---- bars -------------------------------------------------------------------

def load_holdout_aliases(conn: sqlite3.Connection, path: Path | None) -> int:
    """Hold-out-only aliases, from a CSV outside the repo (so no hold-out code
    is committed): old_code, new_code, effective_date, ratio, cash_price,
    reason. Used where EODHD has moved a renamed stock's whole history to the
    new symbol, so effective_date is the fetch start, and `reason` gives the
    real rename date and the company's filing."""
    if path is None:
        return 0
    with open(path, newline="") as f:
        rows = [(r["old_code"], r["new_code"] or None, r["effective_date"],
                 float(r["ratio"] or 1.0), float(r["cash_price"]) if r["cash_price"] else None,
                 r["reason"]) for r in csv.DictReader(f)]
    conn.executemany("INSERT OR REPLACE INTO main.ticker_aliases (old_code, new_code, "
                     "effective_date, ratio, cash_price, reason) VALUES (?, ?, ?, ?, ?, ?)", rows)
    log.info("%d hold-out aliases from %s", len(rows), path)
    return len(rows)


def step_bars(args) -> None:
    alpha = sqlite3.connect(f"file:{args.alphanume_db}?mode=ro", uri=True)
    work = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    first = membership(alpha, work, args.optionable_db)[5]
    alpha.close()
    work.close()
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    with Database(args.db) as db:
        spy = _fetch_daily_resolved(db, "SPY.US", token, BARS_THROUGH - timedelta(days=10),
                                    BARS_THROUGH)
        if not ((spy["date"].astype(str) == BARS_THROUGH.isoformat()) & (spy["vo"] > 0)).any():
            raise SystemExit(f"EODHD has no SPY bar for {BARS_THROUGH} yet; run later")
        db.conn.execute(_DDL_STATUS)
        db.conn.execute("ATTACH DATABASE ? AS ref", (f"file:{args.refdata_db}?mode=ro",))
        db.conn.execute("DROP TABLE IF EXISTS main.ticker_aliases")
        db.conn.execute(db.conn.execute("SELECT sql FROM ref.sqlite_master "
                                        "WHERE name = 'ticker_aliases'").fetchone()[0])
        db.conn.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
        load_holdout_aliases(db.conn, args.holdout_aliases)
        db.conn.commit()
        db.conn.execute("DETACH DATABASE ref")
        todo = [(c, t, d) for c, (t, d) in sorted(first.items()) if not db.conn.execute(
            "SELECT 1 FROM fetch_status WHERE code = ? AND status = 'ok'", (c,)).fetchone()]
        log.info("%d codes, %d to fetch", len(first), len(todo))
        for i, (code, ticker, d) in enumerate(todo, 1):
            start = fetch_start(d)
            try:
                pdf = _fetch_daily_resolved(db, code, token, start, BARS_THROUGH)
                pandas2sqlite(pdf, db.conn, "daily")
                record(db, ticker, code, start, BARS_THROUGH, "ok", pdf=pdf)
            except Exception as e:  # recorded; the extract lists it as a gap
                log.warning("%s: %s", code, _redact_token(f"{type(e).__name__}: {e}")[:200])
                record(db, ticker, code, start, BARS_THROUGH, "error",
                       error=_redact_token(f"{type(e).__name__}: {e}")[:500])
            if i % 250 == 0:
                log.info("%d/%d", i, len(todo))
            time.sleep(0.05)
        log.info("fetch_status: %s", db.conn.execute(
            "SELECT status, COUNT(*) FROM fetch_status GROUP BY 1").fetchall())


def step_old(args) -> None:
    alpha = sqlite3.connect(f"file:{args.alphanume_db}?mode=ro", uri=True)
    work = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    first = membership(alpha, work, args.optionable_db)[5]
    alpha.close()
    work.close()
    olds = R.old_variants(args.db)
    bases = {c[:-3] for c in first if c.endswith(".US")}
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    db = sqlite3.connect(args.db)
    db.execute(R._DDL)
    done = {s for (s,) in db.execute("SELECT symbol FROM old_csv")}
    todo = [(b, *o) for b in sorted(bases & olds.keys()) for o in olds[b] if o[0] not in done]
    log.info("%d codes have _old variants; %d variants to fetch", len(bases & olds.keys()),
             len(todo))

    def get(item):
        base, sym, name, listing = item
        try:
            r = eodhd_share.get(f"https://eodhd.com/api/eod/{sym}.US",
                             params={"api_token": token, "fmt": "csv", "period": "d",
                                     "from": FETCH_FROM.isoformat(),
                                     "to": BARS_THROUGH.isoformat()},
                             headers=R.UA, timeout=60)
            if r.status_code != 200:
                return item, f"http {r.status_code}", None
            if not r.text.startswith("Date,"):
                return item, "no data", None
            return item, "ok", r.text
        except Exception as e:  # recorded, rerun retries it
            return item, R._redact(f"error {type(e).__name__}: {e}", token)[:300], None

    with ThreadPoolExecutor(8) as ex:
        for i, ((base, sym, name, listing), status, body) in enumerate(ex.map(get, todo), 1):
            if status.startswith("error"):
                log.warning("%s: %s", sym, status)
                continue
            db.execute("INSERT OR REPLACE INTO old_csv VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (sym, base, name, listing, status, body,
                        datetime.now(timezone.utc).isoformat(timespec="seconds")))
            db.commit()
            if i % 100 == 0:
                log.info("%d/%d", i, len(todo))
    log.info("old_csv: %s", db.execute("SELECT status, COUNT(*) FROM old_csv GROUP BY 1"
                                       ).fetchall())


# ---- the reused-symbol fix ----------------------------------------------------

def implied_prices(alpha: sqlite3.Connection, tickers: set[str]) -> dict:
    """ticker (EODHD form, no suffix) -> (sorted dates, implied prices)."""
    acc = defaultdict(dict)
    for row in history_rows(alpha, "market_cap"):
        t = row["ticker"].strip().upper().replace(".", "-")
        if t in tickers and row.get("market_cap") and row.get("shares_outstanding"):
            acc[t][row["date"]] = row["market_cap"] / row["shares_outstanding"]
    return {t: (sorted(v), [v[d] for d in sorted(v)]) for t, v in acc.items()}


def reuse_fix(work, alpha, dates_of: dict, snap_of, weekly_of, rep_of, picks_of):
    """build_qgmi_reuse.py's rule over the hold-out dates. dates_of: {base:
    sorted hold-out dates}. Returns (spans, rows by code, reb_rows,
    ambiguous, jumps)."""
    by_base = defaultdict(list)
    fetched_at = {}
    for sym, base, name, status, body, f in work.execute(
            "SELECT symbol, base, name, status, body, fetched_at FROM old_csv"):
        fetched_at[sym] = f
        if status == "ok":
            by_base[base].append((sym, name, body))
    spans, rows, reb_rows, ambiguous, jumps = [], defaultdict(list), [], [], []
    hi = BARS_THROUGH.isoformat()
    for base in sorted(by_base):
        dates = dates_of.get(base)
        if not dates:
            continue
        lo = fetch_start(dates[0]).isoformat()
        code = base + ".US"
        # an alias in force from the window's start: the whole window was
        # fetched under the successor symbol, which EODHD gives the company's
        # full history, so an _old series can only be another holder
        if work.execute("SELECT 1 FROM ticker_aliases WHERE old_code = ? AND new_code IS NOT "
                        "NULL AND effective_date <= ?", (code, lo)).fetchone():
            continue
        series = {}
        for sym, name, body in by_base[base]:
            pdf = R.csv2pandas_daily(f"{sym}.US", io.StringIO(body))
            pdf = pdf[(pdf["date"].astype(str) >= lo) & (pdf["date"].astype(str) <= hi)]
            segs = R.segments(pdf.reset_index(drop=True))
            if segs:
                series[sym] = (name, segs)
        if not series:
            continue
        syms = sorted(series, key=lambda s: series[s][1][0][0])
        extent = {s: (series[s][1][0][0], series[s][1][-1][1]) for s in syms}
        overlap = [(a, b) for i, a in enumerate(syms) for b in syms[i + 1:]
                   if extent[a][0] <= extent[b][1] and extent[b][0] <= extent[a][1]]
        u = dict(work.execute("SELECT date, cl FROM daily WHERE code = ? AND vo > 0 "
                              "AND date BETWEEN ? AND ?", (code, lo, hi)))

        def corrects(closes):
            return [d for d in dates if d in closes
                    and (d not in u or abs(u[d] / closes[d] - 1) > R.DIFF_TOL)]

        used = [(s, seg) for s in syms for seg in series[s][1] if corrects(seg[3])]
        if not used:
            continue
        if overlap:
            ambiguous.append((code, ", ".join(syms), len(dates), len(weekly_of[base]),
                              len(picks_of[base])))
            continue
        for s, (first, last, seg, closes) in used:
            in_span = [d for d in dates if first <= d <= last]
            spans.append(dict(
                code=code, eodhd_symbol=f"{s}.US", eodhd_name=series[s][0],
                replace_from=first, replace_to=last, days_with_volume=len(closes),
                days_missing=sum(d not in u for d in closes),
                days_differ=sum(d in u and abs(u[d] / c - 1) > R.DIFF_TOL
                                for d, c in closes.items()),
                rebalances=len(in_span),
                weekly_rebalances=sum(d in weekly_of[base] or d in rep_of[base] for d in in_span),
                picks=sum(d in picks_of[base] for d in in_span), fetched_at=fetched_at[s]))
            rows[code] += [(code, int(r.timestamp), str(r.datetime), str(r.date), r.op, r.hi,
                            r.lo, r.cl, r.ac, int(r.vo), f"{s}.US", 1) for r in seg.itertuples()]
            prev = None
            for r in seg[seg["vo"] > 0].itertuples():
                if prev is not None and prev.ac and r.ac and not 0.5 <= r.ac / prev.ac <= 2:
                    jumps.append((code, f"{s}.US", str(prev.date), str(r.date), prev.cl, r.cl,
                                  round(r.ac / prev.ac, 4)))
                prev = r
            for d in in_span:
                reb_rows.append(dict(code=code, date=d, eodhd_symbol=f"{s}.US",
                                     in_snapshot=int(d in snap_of[base]),
                                     in_replica=int(d in rep_of[base]),
                                     has_weeklies=int(d in weekly_of[base] or d in rep_of[base]),
                                     is_pick=int(d in picks_of[base]),
                                     extract_cl=u.get(d), corrected_cl=closes.get(d)))
    imp = implied_prices(alpha, {r["code"][:-3] for r in reb_rows})
    for r in reb_rows:
        p, pd_ = R.implied_on(imp, r["code"][:-3], r["date"])
        r["implied_price"], r["implied_date"] = p, pd_
        ce, cc = r["extract_cl"], r["corrected_cl"]
        r["status"] = ("missing" if ce is None and cc is not None else
                       "no_bar" if cc is None else
                       "same" if abs(ce / cc - 1) <= R.DIFF_TOL else "differs")
        r["implied_check"] = (None if p is None or r["status"] in ("same", "no_bar") else
                              "both" if R.fits(ce, p) and R.fits(cc, p) else
                              "extract" if R.fits(ce, p) else
                              "corrected" if R.fits(cc, p) else "neither")
    return spans, rows, reb_rows, ambiguous, jumps


# ---- build --------------------------------------------------------------------

def step_build(args) -> None:
    sources = {**source_info("holdout_work_db", args.db, args.holdout_work_db_origin),
               **source_info("alphanume_db", args.alphanume_db, args.alphanume_db_origin),
               **source_info("refdata_db", args.refdata_db, args.refdata_db_origin),
               **source_info("optionable_db", args.optionable_db, args.optionable_db_origin)}
    if args.out.exists():
        raise SystemExit(f"{args.out} exists; remove it first")
    alpha = sqlite3.connect(f"file:{args.alphanume_db}?mode=ro", uri=True)
    work = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rebs, rdates, picks, snap, rep, first = membership(alpha, work, args.optionable_db)
    out = sqlite3.connect(args.out)
    through = BARS_THROUGH.isoformat()

    # 1-2. picks and snapshots
    out.execute("CREATE TABLE qgmi_picks (date TEXT NOT NULL, ticker TEXT NOT NULL, "
                "code TEXT NOT NULL, rank INTEGER NOT NULL, PRIMARY KEY (date, rank))")
    out.executemany("INSERT INTO qgmi_picks VALUES (?, ?, ?, ?)",
                    ((r["date"], r["ticker"], eodhd_code(r["ticker"]), int(r["rank"]))
                     for r in picks))
    out.execute("CREATE TABLE optionable (date TEXT NOT NULL, ticker TEXT NOT NULL, "
                "code TEXT NOT NULL, has_weeklies INTEGER, avg_days_between REAL, "
                "PRIMARY KEY (date, ticker))")
    out.executemany("INSERT INTO optionable VALUES (?, ?, ?, ?, ?)",
                    ((r["date"], r["ticker"], eodhd_code(r["ticker"]), r["has_weeklies"],
                      r["avg_days_between"]) for r in snap))

    # 5. the replica
    out.execute("CREATE TABLE ot_replica (date TEXT NOT NULL, ticker TEXT NOT NULL, "
                "code TEXT NOT NULL, has_weeklies INTEGER NOT NULL, member INTEGER NOT NULL, "
                "lists TEXT NOT NULL, list_captures TEXT NOT NULL, "
                "list_date TEXT NOT NULL, list_age_days INTEGER NOT NULL, list_name TEXT, "
                "occ_effective TEXT, via_effective INTEGER NOT NULL, "
                "eodhd_listing TEXT, eodhd_type TEXT, "
                "reused_symbol INTEGER, adr INTEGER, index_option INTEGER, "
                "PRIMARY KEY (date, ticker))")
    out.executemany("INSERT INTO ot_replica VALUES (:date, :ticker, :code, 1, :member, "
                    ":lists, :list_captures, :list_date, :list_age_days, :list_name, "
                    ":occ_effective, :via_effective, :eodhd_listing, :eodhd_type, "
                    ":reused_symbol, :adr, :index_option)", rep)
    dup = out.execute("SELECT date, code, COUNT(*) FROM ot_replica WHERE member = 1 "
                      "GROUP BY date, code HAVING COUNT(*) > 1").fetchall()
    if dup:
        raise SystemExit(f"a code twice on one date: {dup[:5]}")
    out.execute("CREATE TABLE lists_in_force (date TEXT NOT NULL, family TEXT NOT NULL, "
                "list_source TEXT NOT NULL, list_capture TEXT NOT NULL, list_date TEXT NOT NULL, "
                "age_days INTEGER NOT NULL, PRIMARY KEY (date, family))")
    used = set()
    for reb, fams in lists_in_force(work, rdates).items():
        for fam, (ld, s_, ts) in fams.items():
            used.add((s_, ts))
            out.execute("INSERT INTO lists_in_force VALUES (?, ?, ?, ?, ?, ?)",
                        (reb, fam, s_, ts, ld,
                         (date.fromisoformat(reb) - date.fromisoformat(ld)).days))
    out.execute("CREATE TABLE replica_lists (list_source TEXT, list_capture TEXT, "
                "url TEXT, list_date TEXT, as_of TEXT, n_tickers INTEGER, "
                "PRIMARY KEY (list_source, list_capture))")
    for s, ts in sorted(used):
        url, as_of, n = work.execute("SELECT url, as_of, n_rows FROM wb_captures "
                                     "WHERE source = ? AND ts = ?", (s, ts)).fetchone()
        if not url.startswith("optionable_raw/"):   # a daily capture: the archive path
            url = f"https://web.archive.org/web/{ts}/{url}"
        out.execute("INSERT INTO replica_lists VALUES (?, ?, ?, ?, ?, ?)",
                    (s, ts, url, list_date(ts, as_of), as_of, n))
    out.commit()

    # 3. bars, with the reused-symbol fix
    out.execute("CREATE TEMP TABLE codes (code TEXT PRIMARY KEY, first_date TEXT)")
    out.executemany("INSERT INTO codes VALUES (?, ?)", ((c, v[1]) for c, v in first.items()))
    out.execute("ATTACH DATABASE ? AS w", (f"file:{args.db}?mode=ro",))
    cols = "code, timestamp, datetime, date, op, hi, lo, cl, ac, vo"
    out.execute("CREATE TABLE daily (code TEXT NOT NULL, timestamp INTEGER NOT NULL, "
                "datetime TEXT NOT NULL, date TEXT NOT NULL, op REAL, hi REAL, lo REAL, "
                "cl REAL, ac REAL, vo INTEGER, eodhd_symbol TEXT NOT NULL, "
                "reuse_fix INTEGER NOT NULL, PRIMARY KEY (code, timestamp))")
    out.execute("CREATE TABLE daily_replaced (code TEXT NOT NULL, timestamp INTEGER NOT NULL, "
                "datetime TEXT NOT NULL, date TEXT NOT NULL, op REAL, hi REAL, lo REAL, "
                "cl REAL, ac REAL, vo INTEGER, PRIMARY KEY (code, timestamp))")
    out.execute(f"INSERT INTO daily SELECT {', '.join('d.' + c for c in cols.split(', '))}, "
                "d.code, 0 FROM w.daily d JOIN codes c ON c.code = d.code WHERE d.date <= ?",
                (through,))
    out.commit()

    def norm_t(t):
        return t.strip().upper().replace(".", "-")
    snap_of, weekly_of, picks_of, rep_of = (defaultdict(set) for _ in range(4))
    for r in snap:
        snap_of[norm_t(r["ticker"])].add(r["date"])
        if r.get("has_weeklies") in (1, True, "1", "true", "True"):
            weekly_of[norm_t(r["ticker"])].add(r["date"])
    for r in picks:
        picks_of[norm_t(r["ticker"])].add(r["date"])
    for r in rep:
        if r["member"]:
            rep_of[r["code"][:-3]].add(r["date"])
    dates_of = {b: sorted(snap_of[b] | picks_of[b] | rep_of[b])
                for b in set(snap_of) | set(picks_of) | set(rep_of)}
    spans, fix_rows, reb_rows, ambiguous, jumps = reuse_fix(
        work, alpha, dates_of, snap_of, weekly_of, rep_of, picks_of)
    against = [r for r in reb_rows if r["implied_check"] == "extract"]
    if against:
        raise SystemExit(f"implied price favours the plain symbol over the _old series on "
                         f"{len(against)} rows, e.g. {against[:3]}")
    for sp in spans:
        args_ = (sp["code"], sp["replace_from"], sp["replace_to"])
        out.execute(f"INSERT INTO daily_replaced SELECT {cols} FROM daily WHERE code = ? "
                    "AND date BETWEEN ? AND ?", args_)
        out.execute("DELETE FROM daily WHERE code = ? AND date BETWEEN ? AND ?", args_)
    for code, rows_ in fix_rows.items():
        # a fix row on a timestamp the plain series has outside the span
        # can't happen (spans cover their rows), but INSERT would say so
        out.executemany("INSERT INTO daily VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows_)
    out.execute("CREATE INDEX daily_date ON daily (date, code)")
    out.executescript("""
    CREATE TABLE reuse_span (code TEXT NOT NULL, eodhd_symbol TEXT NOT NULL, eodhd_name TEXT,
        replace_from TEXT NOT NULL, replace_to TEXT NOT NULL, days_with_volume INTEGER,
        days_missing INTEGER, days_differ INTEGER, rebalances INTEGER,
        weekly_rebalances INTEGER, picks INTEGER, fetched_at TEXT,
        PRIMARY KEY (code, replace_from));
    CREATE TABLE reuse_rebalance (code TEXT NOT NULL, date TEXT NOT NULL,
        eodhd_symbol TEXT NOT NULL, in_snapshot INTEGER, in_replica INTEGER,
        has_weeklies INTEGER, is_pick INTEGER, extract_cl REAL, corrected_cl REAL,
        status TEXT, implied_price REAL, implied_date TEXT, implied_check TEXT,
        PRIMARY KEY (code, date));
    CREATE TABLE ambiguous (code TEXT PRIMARY KEY, eodhd_symbols TEXT,
        rebalances INTEGER, weekly_rebalances INTEGER, picks INTEGER);
    CREATE TABLE jumps (code TEXT NOT NULL, eodhd_symbol TEXT NOT NULL, prev_date TEXT,
        date TEXT NOT NULL, prev_cl REAL, cl REAL, ac_ratio REAL, PRIMARY KEY (code, date));
    """)
    scols = ["code", "eodhd_symbol", "eodhd_name", "replace_from", "replace_to",
             "days_with_volume", "days_missing", "days_differ", "rebalances",
             "weekly_rebalances", "picks", "fetched_at"]
    out.executemany(f"INSERT INTO reuse_span VALUES ({','.join('?' * len(scols))})",
                    [tuple(s[c] for c in scols) for s in spans])
    rcols = ["code", "date", "eodhd_symbol", "in_snapshot", "in_replica", "has_weeklies",
             "is_pick", "extract_cl", "corrected_cl", "status", "implied_price",
             "implied_date", "implied_check"]
    out.executemany(f"INSERT INTO reuse_rebalance VALUES ({','.join('?' * len(rcols))})",
                    [tuple(r[c] for c in rcols) for r in reb_rows])
    out.executemany("INSERT INTO ambiguous VALUES (?,?,?,?,?)", ambiguous)
    out.executemany("INSERT INTO jumps VALUES (?,?,?,?,?,?,?)", jumps)

    # fetch_status (the plain-symbol fetch) and ticker_aliases
    for name in ("fetch_status", "ticker_aliases"):
        out.execute(out.execute("SELECT sql FROM w.sqlite_master WHERE name = ?",
                                (name,)).fetchone()[0])
    out.execute("INSERT INTO main.fetch_status SELECT f.* FROM w.fetch_status f "
                "JOIN codes c ON c.code = f.code")
    out.execute("INSERT INTO main.ticker_aliases SELECT * FROM w.ticker_aliases")
    for code, err in out.execute("SELECT code, error FROM main.fetch_status "
                                 "WHERE error LIKE '%api_token=%'").fetchall():
        out.execute("UPDATE main.fetch_status SET error = ? WHERE code = ?",
                    (_redact_token(err), code))
    out.commit()
    log.info("daily: %d rows (%d fixed), %d replaced",
             out.execute("SELECT COUNT(*) FROM daily").fetchone()[0],
             out.execute("SELECT COUNT(*) FROM daily WHERE reuse_fix = 1").fetchone()[0],
             out.execute("SELECT COUNT(*) FROM daily_replaced").fetchone()[0])

    # 4. market cap on each rebalance date (latest row on or before it), for
    # that month's snapshot and picks, as in-sample
    months_of: dict[str, set[str]] = defaultdict(set)
    for d, t in out.execute("SELECT date, ticker FROM optionable UNION "
                            "SELECT date, ticker FROM qgmi_picks"):
        months_of[t].add(d)
    out.execute("CREATE TABLE market_cap (rebalance_date TEXT NOT NULL, ticker TEXT NOT NULL, "
                "code TEXT NOT NULL, date TEXT NOT NULL, market_cap REAL, "
                "shares_outstanding REAL, PRIMARY KEY (rebalance_date, ticker))")
    for (t,) in alpha.execute(
            "SELECT json_extract(params, '$.ticker') FROM windows WHERE job = 'market_cap' "
            "AND capture = 'history' AND completed_at IS NOT NULL AND superseded = 0"
            ).fetchall():
        if t not in months_of:
            continue
        rows_ = sorted((r["date"], r["market_cap"], r["shares_outstanding"])
                       for r in history_rows(alpha, "market_cap", t) if r["date"] <= rebs[-1])
        i, best = 0, None
        for reb in sorted(months_of[t]):
            while i < len(rows_) and rows_[i][0] <= reb:
                best = rows_[i]
                i += 1
            if best is not None:
                out.execute("INSERT INTO market_cap VALUES (?, ?, ?, ?, ?, ?)",
                            (reb, t, eodhd_code(t), *best))
    # Ticker Classification and the sector -> ETF map, as in-sample
    out.execute("CREATE TABLE sector_etf_map (alphanume_sector TEXT PRIMARY KEY, etf TEXT)")
    out.executemany("INSERT INTO sector_etf_map VALUES (?, ?)", SECTOR_ETF.items())
    out.execute("CREATE TABLE ticker_classification (ticker TEXT PRIMARY KEY, code TEXT, "
                "alphanume_sector TEXT, alphanume_industry TEXT, sector_etf TEXT)")
    out.executemany("INSERT INTO ticker_classification VALUES (?, ?, ?, ?, ?)", (
        (r["ticker"], eodhd_code(r["ticker"]), r["alphanume_sector"],
         r["alphanume_industry"], SECTOR_ETF.get(r["alphanume_sector"]))
        for r in history_rows(alpha, "ticker_classification") if r["ticker"] in months_of))
    out.commit()

    # 6. IG, for picks, snapshot and replica members on every date
    pairs: dict[str, set] = defaultdict(set)
    for d, c in out.execute("SELECT date, code FROM optionable UNION SELECT date, code FROM "
                            "qgmi_picks UNION SELECT date, code FROM ot_replica WHERE member = 1"):
        pairs[d].add(c)
    ig_cols = [c for c in IG_COLUMNS if c != "code"]
    out.execute("CREATE TABLE ig_margins (rebalance_date TEXT NOT NULL, code TEXT NOT NULL, "
                "ig_code TEXT, renamed_on TEXT, age_days INTEGER, " + ", ".join(ig_cols)
                + ", PRIMARY KEY (rebalance_date, code))")
    out.executemany(f"INSERT INTO ig_margins VALUES ({', '.join('?' * (len(ig_cols) + 5))})",
                    ig_rows(args.refdata_db, {d: sorted(c) for d, c in pairs.items()}))
    out.commit()

    # bar gaps, for every pick, snapshot and replica member, on the corrected bars
    status = {}
    for code, st, f_, l_ in out.execute("SELECT code, status, first_date, last_date "
                                        "FROM fetch_status"):
        status[code] = (st, f_, l_)
    for code, f_, l_ in out.execute("SELECT code, MIN(date), MAX(date) FROM daily "
                                    "WHERE vo > 0 GROUP BY code"):
        status[code] = ("ok", f_, l_)    # the corrected series' own extent
    out.execute("CREATE TABLE bar_gaps (rebalance_date TEXT NOT NULL, code TEXT NOT NULL, "
                "ticker TEXT, in_picks INTEGER, in_snapshot INTEGER, in_replica INTEGER, "
                "reason TEXT NOT NULL, detail TEXT, PRIMARY KEY (rebalance_date, code))")
    out.execute("CREATE TABLE universe_counts (date TEXT PRIMARY KEY, snapshot INTEGER, "
                "has_weeklies INTEGER, weeklies_with_bar INTEGER, weeklies_50m INTEGER, "
                "all_50m INTEGER)")

    def bar(code, d):
        return out.execute("SELECT vo, cl, hi, lo FROM daily WHERE code = ? AND date = ?",
                           (code, d)).fetchone()
    for d in rdates:
        members: dict[str, list] = {}
        for code, ticker, w in out.execute("SELECT code, ticker, has_weeklies FROM optionable "
                                           "WHERE date = ?", (d,)):
            members[code] = [ticker, 0, 1, 0, w]
        for code, ticker in out.execute("SELECT code, ticker FROM qgmi_picks WHERE date = ?",
                                        (d,)):
            members.setdefault(code, [ticker, 0, 0, 0, None])[1] = 1
        for code, ticker in out.execute("SELECT code, ticker FROM ot_replica WHERE date = ? "
                                        "AND member = 1", (d,)):
            members.setdefault(code, [ticker, 0, 0, 0, None])[3] = 1
        n_week = n_week_bar = n_week_50 = n_all_50 = 0
        for code, (ticker, in_p, in_s, in_r, weeklies) in members.items():
            b = bar(code, d)
            reason = classify_bar(d, b[:2] if b else None, status.get(code))
            detail = None
            if reason is None:
                mc = out.execute("SELECT date, market_cap, shares_outstanding FROM market_cap "
                                 "WHERE rebalance_date = ? AND code = ?", (d, code)).fetchone()
                if mc and mc[0] == d:
                    ratio = price_ratio(b[1], mc[1], mc[2])
                    if ratio is not None and not PRICE_MISMATCH[0] <= ratio <= PRICE_MISMATCH[1]:
                        reason, detail = "price_mismatch", f"close/implied {ratio:.3f}"
            elif status.get(code) and status[code][1]:
                detail = f"bars {status[code][1]}..{status[code][2]}"
            if reason:
                out.execute("INSERT INTO bar_gaps VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (d, code, ticker, in_p, in_s, in_r, reason, detail))
            if d in rebs and in_s:
                ok50 = bool(b and b[0] > 0 and (b[1] + b[2] + b[3]) / 3 * b[0] >= NOTIONAL_MIN)
                n_all_50 += ok50
                if weeklies == 1:
                    n_week += 1
                    n_week_bar += bool(b and b[0] > 0)
                    n_week_50 += ok50
        if d in rebs:
            n_snap = out.execute("SELECT COUNT(*) FROM optionable WHERE date = ?",
                                 (d,)).fetchone()[0]
            out.execute("INSERT INTO universe_counts VALUES (?, ?, ?, ?, ?, ?)",
                        (d, n_snap, n_week, n_week_bar, n_week_50, n_all_50))
    out.commit()

    # the replica's overlap with OT (has_weeklies = 1), raw and after $50m
    def notional_ok(code, d):
        b = bar(code, d)
        return bool(b and b[0] and (b[1] + b[2] + b[3]) / 3 * b[0] >= NOTIONAL_MIN)

    def jac(a, b):
        return round(len(a & b) / len(a | b), 4) if a | b else None
    out.execute("CREATE TABLE overlap (date TEXT PRIMARY KEY, list_age_days INTEGER, "
                "ot INTEGER, replica INTEGER, both_ INTEGER, jaccard REAL, "
                "ot_50m INTEGER, replica_50m INTEGER, both_50m INTEGER, jaccard_50m REAL, "
                "replica_ex_adr INTEGER, jaccard_ex_adr REAL, "
                "jaccard_50m_ex_adr REAL)")
    for d in rebs:
        ot = {c for (c,) in out.execute("SELECT code FROM optionable WHERE date = ? "
                                        "AND has_weeklies = 1", (d,))}
        rp = {c for (c,) in out.execute("SELECT code FROM ot_replica WHERE date = ? "
                                        "AND member = 1", (d,))}
        rpx = {c for (c,) in out.execute("SELECT code FROM ot_replica WHERE date = ? "
                                         "AND member = 1 AND adr = 0", (d,))}
        ot50 = {c for c in ot if notional_ok(c, d)}
        rp50 = {c for c in rp if notional_ok(c, d)}
        rpx50 = {c for c in rpx if notional_ok(c, d)}
        age = out.execute("SELECT MIN(age_days) FROM lists_in_force WHERE date = ?",
                          (d,)).fetchone()[0]
        out.execute("INSERT INTO overlap VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (d, age, len(ot), len(rp), len(ot & rp), jac(ot, rp), len(ot50), len(rp50),
                     len(ot50 & rp50), jac(ot50, rp50), len(rpx), jac(ot, rpx),
                     jac(ot50, rpx50)))
    out.commit()

    # acceptance checks (the request's), hard
    problems = []
    expect = month_firsts(FIRST_HOLDOUT, date.fromisoformat(rebs[-1]))
    if rebs != expect:
        problems.append(f"rebalances {sorted(set(rebs) ^ set(expect))} differ from month firsts")
    if out.execute("SELECT COUNT(DISTINCT date) FROM optionable").fetchone()[0] != len(rebs):
        problems.append("a rebalance without a snapshot, or a snapshot without picks")
    bad = out.execute("SELECT date FROM qgmi_picks GROUP BY date HAVING COUNT(*) != 10 "
                      "OR COUNT(DISTINCT rank) != 10").fetchall()
    if bad:
        problems.append(f"dates without exactly 10 picks: {bad}")
    lo = FIRST_HOLDOUT.isoformat()
    for t, col in (("qgmi_picks", "date"), ("optionable", "date"), ("ot_replica", "date"),
                   ("market_cap", "rebalance_date"), ("ig_margins", "rebalance_date"),
                   ("bar_gaps", "rebalance_date")):
        n = out.execute(f"SELECT COUNT(*) FROM {t} WHERE {col} < ?", (lo,)).fetchone()[0]
        if n:
            problems.append(f"{t}: {n} rows before {lo}")
    if out.execute("SELECT MAX(date) FROM daily").fetchone()[0] > through:
        problems.append(f"a bar after {through}")
    if [d for (d,) in out.execute("SELECT DISTINCT date FROM ot_replica ORDER BY 1")] != rdates:
        problems.append("ot_replica dates differ from the replica dates")
    if out.execute("SELECT COUNT(*) FROM lists_in_force WHERE list_date >= date").fetchone()[0]:
        problems.append("a list not strictly before its date")
    uncovered = out.execute(
        "SELECT m.date, m.code FROM (SELECT date, code FROM optionable UNION SELECT date, code "
        "FROM qgmi_picks UNION SELECT date, code FROM ot_replica WHERE member = 1) m "
        "WHERE NOT EXISTS (SELECT 1 FROM daily d WHERE d.code = m.code AND d.date = m.date "
        "AND d.vo > 0) AND NOT EXISTS (SELECT 1 FROM bar_gaps g WHERE g.code = m.code "
        "AND g.rebalance_date = m.date)").fetchall()
    if uncovered:
        problems.append(f"{len(uncovered)} members with no bar and no bar_gaps row: "
                        f"{uncovered[:5]}")
    spy_dates = [d for (d,) in out.execute("SELECT date FROM daily WHERE code = 'SPY.US' "
                                           "AND vo > 0 AND date > ? ORDER BY date LIMIT 2",
                                           (rdates[-1],))]
    if not spy_dates or spy_dates[0] != through:
        problems.append(f"SPY has no bar on {through}, the session after {rdates[-1]}")
    nxt = month_firsts(next_month(date.fromisoformat(rebs[-1])), REPLICA_THROUGH)[0]
    exit_ = out.execute("SELECT MIN(date) FROM daily WHERE code = 'SPY.US' AND vo > 0 "
                        "AND date > ?", (nxt,)).fetchone()[0]
    if not exit_:
        problems.append(f"no SPY bar after {nxt} (the last month's exit)")
    if problems:
        raise SystemExit("; ".join(problems))

    out.execute("CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT)")
    counts = {t: out.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
        "qgmi_picks", "optionable", "ot_replica", "daily", "daily_replaced", "fetch_status",
        "bar_gaps", "market_cap", "ig_margins", "reuse_span", "reuse_rebalance", "ambiguous",
        "jumps")}
    info = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "eodhd2_commit": git_commit(),
        **sources,
        "rebalances": f"{rebs[0]}..{rebs[-1]} ({len(rebs)})",
        "replica_dates": f"{rdates[0]}..{rdates[-1]} ({len(rdates)})",
        "bars": f"{FETCH_FROM}..{through}",
        "last_month_exit": exit_,
        "alphanume_last_date": max(r["date"] for r in picks),
        "ig_snapshots_by_age": "the latest IG file generated on or before each date",
        "notional_min": str(NOTIONAL_MIN),
        "price_mismatch_band": f"{PRICE_MISMATCH[0]}..{PRICE_MISMATCH[1]}",
        "reuse_rule": "build_qgmi_reuse.py's: an _old segment replaces the plain symbol's bars "
                      "where it trades on a hold-out date (snapshot, pick or replica member) "
                      f"and the plain bar is missing or more than {R.DIFF_TOL:.0%} away; "
                      f"segments break at >{R.GAP_SESSIONS} sessions without volume and at a "
                      "shell jump; reuse_fix = 1 marks those bars, daily_replaced holds "
                      "the plain bars they replaced",
        "replica_rule": "the 2026-11-30 rule (qgmi_otreplica_2026-11-30.db): any weeklys list "
                        f"in force, each family's newest before the date, at most "
                        f"{MAX_LIST_AGE_DAYS} days old (the freshest always), or via a later "
                        "OCC list's effective date (via_effective = 1); EODHD Common Stock, "
                        "not an index option; ADRs kept with adr = 1; the daily capture's "
                        "lists from 2026-11-26",
        **{f"rows_{k}": str(v) for k, v in counts.items()},
    }
    out.executemany("INSERT INTO extract_info VALUES (?, ?)", sorted(info.items()))
    out.commit()
    out.execute("DETACH DATABASE w")
    out.execute("VACUUM")
    out.close()
    args.out.chmod(0o444)
    log.info("wrote %s: %s", args.out, counts)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["lists", "names", "bars", "old", "build"])
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--alphanume-db", type=Path)
    ap.add_argument("--refdata-db", type=Path)
    ap.add_argument("--optionable-db", type=Path)
    ap.add_argument("--optionable-raw", type=Path)
    ap.add_argument("--otreplica-db", type=Path)
    ap.add_argument("--holdout-aliases", type=Path,
                    help="bars: CSV of hold-out-only aliases, kept outside the repo")
    ap.add_argument("--out", type=Path)
    for name in ("holdout-work-db", "alphanume-db", "refdata-db", "optionable-db"):
        add_origin_arg(ap, name)
    args = ap.parse_args()
    {"lists": step_lists, "names": step_names, "bars": step_bars, "old": step_old,
     "build": step_build}[args.step](args)


if __name__ == "__main__":
    main()
