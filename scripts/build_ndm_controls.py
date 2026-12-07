#!/usr/bin/env python3
"""ndm's matched controls (request items 5a/5b): an add-on to
ndm_insample_2026-12-01.db, chosen by ndm's rule (follow-up of 2026-12-03
in ~/repos/analysis/ndm/proposals/eodhd2-ndm-orb.md), fixed before any
control data existed.

For each in-sample pick date D (2024-01-31..2024-10-30):
- candidates: the latest Optionable Tickers snapshot dated on or before D,
  EODHD type Common Stock (ADRs included), less the 5 picks of D and every
  ticker NDM picked on the 5 sessions before D;
- ATR%: mean true range over the 14 sessions ending on D, on
  split-adjusted prices (h, l, c x ac/cl), over D's adjusted close, x 100;
  needs bars with volume on all 15 sessions ending on D;
- dollar volume: median of vo x cl (unadjusted) over the 20 sessions ending
  on D; needs bars with volume on all 20;
- distance: Euclidean on z-scores of ln(ATR%) and ln(dollar volume), the
  z-scores over D's eligible candidates plus its eligible picks
  (population SD);
- each pick, in ascending order of its nearest candidate's distance,
  takes its 2 nearest candidates not yet taken on D; ties go to the
  alphabetically first ticker. A control is never replaced.

Bars for the selection: picks from ndm.db (the delivered extract's
source); candidates from universe.db (qgmi's bars, the same EODHD daily
series), with the reused-symbol fix of qgmi_reuse_2026-12-01.db applied
(an earlier holder's `_old` series where the plain symbol is another
security). EODHD types from EODHD's symbol lists (otreplica.db,
2026-11-30); a symbol under a reuse span takes its `_old` symbol's type.

Steps, into one local work db (--db, e.g. ~/data/ndm_controls.db):
  select    candidates, match inputs and the controls
  bars      the controls' daily (250 sessions before their first trade
            day to CUTOFF) and 5m bars (each trade day and the 20 sessions
            before), as for the picks
  earnings  EDGAR Item 2.02 8-Ks for the control tickers, as for the picks
  build     the add-on (--out) and the request's acceptance checks

  build_ndm_controls.py select --db ~/data/ndm_controls.db --ndm-db ndm.db \\
      --universe-db ~/data/universe.db --reuse-extract qgmi_reuse_2026-12-01.db \\
      --otreplica-db otreplica.db --alphanume-db alphanume.db
  build_ndm_controls.py bars --db ~/data/ndm_controls.db --ndm-db ndm.db
  build_ndm_controls.py earnings --db ~/data/ndm_controls.db
  build_ndm_controls.py build --db ndm_controls.<date>.db --ndm-db ndm.db \\
      --refdata-db refdata.db [sources as for select] --out ndm_controls_<date>.db
"""
import argparse
import json
import logging
import math
import os
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from build_ndm_extract import (  # noqa: E402
    _DDL,
    CAL,
    CUTOFF,
    FIRST_PICK,
    LAST_PICK,
    LOOKBACK_5M,
    LOOKBACK_DAILY,
    NEXT_UTC_DATE,
    SYMBOL_OVERRIDE,
    earnings_for,
    name_at_cutoff,
    record,
)
from build_qgmi_extract import git_commit, history_rows  # noqa: E402
from build_qgmi_otreplica import ig_rows  # noqa: E402
from extract_source import add_origin_arg, source_info  # noqa: E402
from get_ig_margins import OUTPUT_COLUMNS as IG_COLUMNS  # noqa: E402
from get_universe_daily import eodhd_code  # noqa: E402

from eodhd_io import (  # noqa: E402
    Database,
    _fetch_daily_resolved,
    _fetch_intraday_resolved,
    _redact_token,
    add_local_time,
    pandas2sqlite,
)

log = logging.getLogger("build_ndm_controls")

ATR_N = 14              # true ranges; needs ATR_N + 1 sessions
DV_N = 20               # sessions for the median dollar volume
EXCLUDE_BEFORE = 5      # sessions before D whose picks are excluded
PER_PICK = 2
SMD_FLAG = 0.1

_WORK_DDL = """
CREATE TABLE IF NOT EXISTS candidates (
    pick_date TEXT NOT NULL, ticker TEXT NOT NULL, code TEXT NOT NULL,
    snapshot_date TEXT NOT NULL, eodhd_symbol TEXT, eodhd_type TEXT,
    atr_pct REAL, dollar_volume REAL, eligible INTEGER NOT NULL, reason TEXT,
    PRIMARY KEY (pick_date, ticker));
CREATE TABLE IF NOT EXISTS pick_inputs (
    pick_date TEXT NOT NULL, ticker TEXT NOT NULL, code TEXT NOT NULL,
    eodhd_type TEXT, atr_pct REAL, dollar_volume REAL, eligible INTEGER NOT NULL,
    reason TEXT, nearest_distance REAL, match_order INTEGER,
    PRIMARY KEY (pick_date, ticker));
CREATE TABLE IF NOT EXISTS match_pool (
    pick_date TEXT PRIMARY KEY, snapshot_date TEXT NOT NULL, snapshot_size INTEGER,
    excluded_picks INTEGER, not_common_stock INTEGER, short_window INTEGER,
    eligible_candidates INTEGER, eligible_picks INTEGER,
    mean_ln_atr REAL, sd_ln_atr REAL, mean_ln_dv REAL, sd_ln_dv REAL);
CREATE TABLE IF NOT EXISTS controls (
    pick_date TEXT NOT NULL, trade_date TEXT NOT NULL, ticker TEXT NOT NULL,
    code TEXT NOT NULL, eodhd_symbol TEXT NOT NULL, matched_ticker TEXT NOT NULL,
    match_rank INTEGER NOT NULL, distance REAL NOT NULL,
    atr_pct REAL NOT NULL, dollar_volume REAL NOT NULL,
    matched_atr_pct REAL NOT NULL, matched_dollar_volume REAL NOT NULL,
    snapshot_date TEXT NOT NULL, PRIMARY KEY (pick_date, ticker));
"""


# ---------------------------------------------------------------- measures

def measures(g: pd.DataFrame, d: str, sessions: list[str]) -> tuple:
    """(atr_pct, dollar_volume, reason) for one code on D from its daily bars
    g (indexed by date string, columns hi lo cl ac vo). sessions: the
    DV_N sessions ending on D (the last ATR_N + 1 of them for ATR)."""
    w = g.reindex(sessions).astype(float)
    real = (w["vo"].fillna(0) > 0) & w[["hi", "lo", "cl", "ac"]].notna().all(axis=1)
    atr_w = w.iloc[-(ATR_N + 1):]
    if not real.iloc[-(ATR_N + 1):].all():
        reason = "no bar with volume and prices on D" if not real.iloc[-1] else \
            f"short ATR window ({int(real.iloc[-(ATR_N + 1):].sum())}/{ATR_N + 1})"
        return None, None, reason
    f = atr_w["ac"] / atr_w["cl"]
    h, lo, c = atr_w["hi"] * f, atr_w["lo"] * f, atr_w["ac"]
    pc = c.shift()
    tr = (np.maximum(h, pc) - np.minimum(lo, pc)).iloc[1:]
    atr_pct = float(tr.mean() / c.iloc[-1] * 100)
    if not real.all():
        return atr_pct, None, f"short dollar-volume window ({int(real.sum())}/{DV_N})"
    dv = float((w["vo"] * w["cl"]).median())
    if not (atr_pct > 0 and dv > 0):
        return atr_pct, dv, "zero ATR or dollar volume"
    return atr_pct, dv, None


def sessions_ending(d: str, n: int) -> list[str]:
    return [s.date().isoformat() for s in CAL.sessions_window(d, -n)]


# ---------------------------------------------------------------- select

def load_reuse(reuse: sqlite3.Connection) -> tuple[dict, dict, set]:
    """({code: [(from, to, symbol)]}, {code: fixed daily DataFrame}, ambiguous codes)."""
    spans = defaultdict(list)
    for code, sym, f, t in reuse.execute("SELECT code, eodhd_symbol, replace_from, replace_to "
                                         "FROM reuse_span"):
        spans[code].append((f, t, sym))
    fixed = {c: g.drop(columns="code").set_index("date") for c, g in pd.read_sql(
        "SELECT code, date, hi, lo, cl, ac, vo FROM daily", reuse).groupby("code")}
    amb = {c for (c,) in reuse.execute("SELECT code FROM ambiguous")}
    return spans, fixed, amb


def symbol_on(code: str, d: str, spans: dict) -> str:
    for f, t, sym in spans.get(code, ()):
        if f <= d <= t:
            return sym
    return code


def eodhd_types(otreplica: Path) -> dict[str, str]:
    """{symbol.US: Type}, current listing over delisted."""
    out = {}
    con = sqlite3.connect(f"file:{otreplica}?mode=ro", uri=True)
    for listing, body in con.execute("SELECT listing, body FROM eodhd_lists "
                                     "ORDER BY listing = 'current'"):
        for r in json.loads(body):
            out[f"{r['Code']}.US"] = r.get("Type")
    con.close()
    return out


def step_select(args) -> None:
    ndm = sqlite3.connect(f"file:{args.ndm_db}?mode=ro", uri=True)
    uni = sqlite3.connect(f"file:{args.universe_db}?mode=ro", uri=True)
    reuse = sqlite3.connect(f"file:{args.reuse_extract}?mode=ro", uri=True)
    alpha = sqlite3.connect(f"file:{args.alphanume_db}?mode=ro", uri=True)
    picks = ndm.execute("SELECT pick_date, ticker, code, trade_date FROM picks "
                        "ORDER BY pick_date, ticker").fetchall()
    dates = sorted({p[0] for p in picks})
    picks_on = defaultdict(list)
    for p in picks:
        picks_on[p[0]].append(p)
    # NDM's own history starts at FIRST_PICK, so the first dates' exclusion
    # window has no earlier picks to exclude
    snaps = defaultdict(list)
    for r in history_rows(alpha, "optionable"):
        if r["date"] <= LAST_PICK:
            snaps[r["date"]].append(r["ticker"])
    snap_dates = sorted(snaps)
    types = eodhd_types(args.otreplica_db)
    spans, fixed, amb = load_reuse(reuse)
    lo = sessions_ending(dates[0], DV_N)[0]

    snap_for = {}
    for d in dates:
        snap_for[d] = max(s for s in snap_dates if s <= d)
    need = defaultdict(set)   # code -> dates it's a candidate
    tick_of = {}
    for d in dates:
        for t in snaps[snap_for[d]]:
            c = eodhd_code(t)
            need[c].add(d)
            tick_of[c] = t

    def type_of(code, d):
        sym = symbol_on(code, d, spans)
        return sym, types.get(sym)

    # candidate measures, one code at a time
    meas: dict[tuple[str, str], tuple] = {}
    for i, code in enumerate(sorted(need), 1):
        g = pd.read_sql("SELECT date, hi, lo, cl, ac, vo FROM daily WHERE code = ? AND "
                        "date BETWEEN ? AND ?", uni, params=(code, lo, LAST_PICK)
                        ).set_index("date")
        if code in fixed:   # the reused-symbol fix: replace the spans' dates
            for f, t, _ in spans[code]:
                g = g[(g.index < f) | (g.index > t)]
            fx = fixed[code]
            fx = fx[(fx.index >= lo) & (fx.index <= LAST_PICK)]
            keep = [any(f <= x <= t for f, t, _ in spans[code]) for x in fx.index]
            g = pd.concat([g, fx[keep]]).sort_index()
        for d in need[code]:
            meas[(code, d)] = measures(g, d, sessions_ending(d, DV_N))
        if i % 500 == 0:
            log.info("%d/%d codes", i, len(need))
    # picks: ndm.db's bars (the delivered extract's, overrides applied)
    pmeas = {}
    for d, t, code, _ in picks:
        g = pd.read_sql("SELECT date, hi, lo, cl, ac, vo FROM daily WHERE code = ? AND "
                        "date BETWEEN ? AND ?", ndm, params=(code, lo, LAST_PICK)
                        ).set_index("date")
        pmeas[(d, t)] = measures(g, d, sessions_ending(d, DV_N))

    db = sqlite3.connect(args.db)
    db.executescript(_WORK_DDL)
    for t in ("candidates", "pick_inputs", "match_pool", "controls"):
        db.execute(f"DELETE FROM {t}")
    trade_of = {p[0]: p[3] for p in picks}
    for d in dates:
        day_picks = {p[1] for p in picks_on[d]}
        prior = sessions_ending(d, EXCLUDE_BEFORE + 1)[:-1]
        excluded = day_picks | {p[1] for s in prior for p in picks_on.get(s, [])}
        cand, counts = [], defaultdict(int)
        for t in sorted(snaps[snap_for[d]]):
            code = eodhd_code(t)
            sym, typ = type_of(code, d)
            atr, dv, reason = meas[(code, d)]
            if t in excluded:
                reason = "picked on D or the 5 sessions before"
                counts["excluded"] += 1
            elif code in amb:
                reason = "two _old series trade on these days (ambiguous)"
                counts["short"] += 1
            elif typ != "Common Stock":
                reason = f"EODHD type {typ}"
                counts["type"] += 1
            elif reason:
                counts["short"] += 1
            cand.append((d, t, code, snap_for[d], sym, typ, atr, dv, int(reason is None),
                         reason))
        db.executemany("INSERT INTO candidates VALUES (?,?,?,?,?,?,?,?,?,?)", cand)
        elig = [c for c in cand if c[8]]
        pk = []
        for _, t, code, _ in picks_on[d]:
            atr, dv, reason = pmeas[(d, t)]
            typ = types.get(SYMBOL_OVERRIDE.get(t, (t,))[0] + ".US")
            if typ != "Common Stock" and not reason:
                log.warning("%s pick %s: EODHD type %s", d, t, typ)
            pk.append([d, t, code, typ, atr, dv, int(reason is None), reason, None, None])
        epk = [p for p in pk if p[6]]
        x = np.array([[math.log(c[6]), math.log(c[7])] for c in elig]
                     + [[math.log(p[4]), math.log(p[5])] for p in epk])
        mu, sd = x.mean(axis=0), x.std(axis=0)   # population SD
        zc = (x[:len(elig)] - mu) / sd
        zp = (x[len(elig):] - mu) / sd
        dist = np.sqrt(((zp[:, None, :] - zc[None, :, :]) ** 2).sum(axis=2))
        tick = np.array([c[1] for c in elig])
        nearest = dist.min(axis=1)
        order = sorted(range(len(epk)), key=lambda i: (nearest[i], epk[i][1]))
        taken: set[str] = set()
        rows = []
        for k, i in enumerate(order, 1):
            epk[i][8], epk[i][9] = round(float(nearest[i]), 6), k
            ranked = sorted(range(len(elig)), key=lambda j: (dist[i, j], tick[j]))
            got = 0
            for j in ranked:
                if tick[j] in taken:
                    continue
                taken.add(tick[j])
                got += 1
                c = elig[j]
                rows.append((d, trade_of[d], c[1], c[2], c[4], epk[i][1], got,
                             round(float(dist[i, j]), 6), c[6], c[7], epk[i][4], epk[i][5],
                             c[3]))
                if got == PER_PICK:
                    break
        db.executemany("INSERT INTO pick_inputs VALUES (?,?,?,?,?,?,?,?,?,?)", pk)
        db.executemany("INSERT INTO controls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        db.execute("INSERT INTO match_pool VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (d, snap_for[d], len(cand), counts["excluded"], counts["type"],
                    counts["short"], len(elig), len(epk), float(mu[0]), float(sd[0]),
                    float(mu[1]), float(sd[1])))
    db.commit()
    log.info("controls: %d on %d dates; picks ineligible: %s", db.execute(
        "SELECT COUNT(*) FROM controls").fetchone()[0], len(dates), db.execute(
        "SELECT pick_date, ticker, reason FROM pick_inputs WHERE NOT eligible").fetchall())
    db.close()


# ---------------------------------------------------------------- bars

def control_windows(db: sqlite3.Connection) -> dict[str, tuple[str, set]]:
    """{code: (EODHD symbol, sessions needed in 5m)}."""
    out: dict[str, tuple[str, set]] = {}
    for code, sym, trade in db.execute("SELECT code, eodhd_symbol, trade_date FROM controls"):
        days = {s.date().isoformat() for s in CAL.sessions_window(trade, -(LOOKBACK_5M + 1))}
        prev = out.get(code)
        if prev and prev[0] != sym:
            raise SystemExit(f"{code}: two EODHD symbols ({prev[0]}, {sym})")
        out[code] = (sym, (prev[1] if prev else set()) | days)
    return out


def step_bars(args) -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    with Database(args.db) as db:
        db.conn.executescript(_DDL)
        db.conn.execute("ATTACH DATABASE ? AS n", (f"file:{args.ndm_db}?mode=ro",))
        db.conn.execute("DROP TABLE IF EXISTS main.ticker_aliases")
        db.conn.execute(db.conn.execute("SELECT sql FROM n.sqlite_master WHERE name = "
                                        "'ticker_aliases'").fetchone()[0])
        db.conn.execute("INSERT INTO main.ticker_aliases SELECT * FROM n.ticker_aliases")
        db.conn.commit()
        db.conn.execute("DETACH DATABASE n")
        need = control_windows(db.conn)
        first_trade = dict(db.conn.execute("SELECT code, MIN(trade_date) FROM controls "
                                           "GROUP BY code"))
        log.info("%d control codes", len(need))
        for k, code in enumerate(sorted(need), 1):
            symbol, days = need[code]
            for interval in ("1d", "5m"):
                done = db.conn.execute("SELECT status FROM fetch_status WHERE code = ? AND "
                                       "interval = ?", (code, interval)).fetchone()
                if done and done[0] == "ok":
                    continue
                if interval == "1d":
                    start = CAL.sessions_window(first_trade[code], -(LOOKBACK_DAILY + 1)
                                                )[0].date().isoformat()
                    end = CUTOFF
                else:
                    start, end = min(days), max(days)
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
                    pdf["code"] = code
                    pandas2sqlite(pdf, db.conn, "daily" if interval == "1d" else "intraday_5m")
                    record(db, code, interval, symbol, start, end, "ok", pdf=pdf)
                except Exception as e:  # recorded; the add-on lists it
                    log.warning("%s %s: %s", code, interval,
                                _redact_token(f"{type(e).__name__}: {e}")[:200])
                    record(db, code, interval, symbol, start, end, "error",
                           error=_redact_token(f"{type(e).__name__}: {e}")[:500])
                time.sleep(0.05)
            if k % 100 == 0:
                log.info("%d/%d codes", k, len(need))


def step_earnings(args) -> None:
    db = sqlite3.connect(args.db)
    db.executescript(_DDL)
    rows = db.execute("SELECT DISTINCT ticker, eodhd_symbol FROM controls").fetchall()
    earnings_for(db, sorted({t for t, _ in rows}),
                 {t: s[:-3] for t, s in rows if s != eodhd_code(t)})
    db.close()


# ---------------------------------------------------------------- build

_OUT_DDL = """
CREATE TABLE splits (code TEXT, date TEXT, factor REAL, cl_ratio REAL, ac_ratio REAL,
    PRIMARY KEY (code, date));
CREATE TABLE volume_ratio (code TEXT, date TEXT, vo_5m INTEGER, vo_daily INTEGER,
    ratio REAL, bars INTEGER, bars_with_volume INTEGER, PRIMARY KEY (code, date));
CREATE TABLE ig (trade_date TEXT, code TEXT, ig_code TEXT, renamed_on TEXT,
    snapshot_age_days INTEGER, {ig_cols}, PRIMARY KEY (trade_date, code));
CREATE TABLE coverage_gaps (pick_date TEXT, ticker TEXT, trade_date TEXT, reason TEXT);
CREATE TABLE edgar_company (ticker TEXT PRIMARY KEY, cik INTEGER, entity_at_cutoff TEXT,
    status TEXT, earnings_8k INTEGER, periodic_reports INTEGER);
CREATE TABLE balance (measure TEXT PRIMARY KEY, picks INTEGER, controls INTEGER,
    mean_picks REAL, mean_controls REAL, smd REAL, flagged INTEGER,
    median_picks REAL, median_controls REAL);
CREATE TABLE recompute_check (role TEXT, pick_date TEXT, ticker TEXT,
    stored_atr_pct REAL, recomputed_atr_pct REAL, stored_dollar_volume REAL,
    recomputed_dollar_volume REAL, PRIMARY KEY (role, pick_date, ticker));
CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
"""


def step_build(args) -> None:
    sources = {**source_info("controls_db", args.db, args.controls_db_origin),
               **source_info("ndm_db", args.ndm_db, args.ndm_db_origin),
               **source_info("universe_db", args.universe_db, args.universe_db_origin),
               **source_info("reuse_extract", args.reuse_extract, args.reuse_extract_origin),
               **source_info("otreplica_db", args.otreplica_db, args.otreplica_db_origin),
               **source_info("alphanume_db", args.alphanume_db, args.alphanume_db_origin),
               **source_info("refdata_db", args.refdata_db, args.refdata_db_origin)}
    if args.out.exists():
        sys.exit(f"{args.out} exists")
    src = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    out = sqlite3.connect(args.out)
    ig_cols = [c for c in IG_COLUMNS if c != "code"]
    out.executescript(_OUT_DDL.replace("{ig_cols}", ", ".join(ig_cols)))
    for t in ("controls", "pick_inputs", "match_pool", "candidates", "intraday_5m", "daily",
              "fetch_status", "earnings_8k", "periodic_reports"):
        out.execute(src.execute("SELECT sql FROM sqlite_master WHERE name = ?", (t,)
                                ).fetchone()[0].replace("IF NOT EXISTS ", ""))
    out.execute("ATTACH DATABASE ? AS src", (f"file:{args.db}?mode=ro",))
    for t in ("controls", "pick_inputs", "match_pool", "candidates", "fetch_status",
              "earnings_8k", "periodic_reports"):
        out.execute(f"INSERT INTO {t} SELECT * FROM src.{t}")
    need = control_windows(src)
    out.execute("CREATE TEMP TABLE want (code TEXT, d TEXT, PRIMARY KEY (code, d))")
    out.executemany("INSERT INTO want VALUES (?,?)",
                    [(c, d) for c, (_, ds) in need.items() for d in ds])
    out.execute("INSERT INTO intraday_5m SELECT i.* FROM src.intraday_5m i JOIN want w "
                "ON i.code = w.code AND i.local_date = w.d")
    out.execute("INSERT INTO daily SELECT * FROM src.daily WHERE date <= ?", (CUTOFF,))
    for t, cik, entity, former, status in src.execute(
            "SELECT ticker, cik, entity, former_names, status FROM edgar_company"):
        out.execute("INSERT INTO edgar_company VALUES (?,?,?,?,?,?)", (
            t, cik, name_at_cutoff(entity, former) if entity else None, status,
            src.execute("SELECT COUNT(*) FROM earnings_8k WHERE ticker = ?", (t,)).fetchone()[0],
            src.execute("SELECT COUNT(*) FROM periodic_reports WHERE ticker = ?", (t,)
                        ).fetchone()[0]))
    # earnings flag on the control's trade day, NULL where EDGAR has no Item 2.02 8-Ks
    out.execute("ALTER TABLE controls ADD COLUMN earnings_8k_session INTEGER")
    out.execute("""UPDATE controls SET earnings_8k_session = CASE
        WHEN ticker NOT IN (SELECT e.ticker FROM edgar_company e JOIN earnings_8k k
                            USING (ticker) WHERE e.status IN ('ok', 'ok_by_name')) THEN NULL
        WHEN EXISTS (SELECT 1 FROM earnings_8k k WHERE k.ticker = controls.ticker
                     AND k.first_session_after = controls.trade_date) THEN 1 ELSE 0 END""")

    # splits and volume_ratio, as build_ndm_extract.py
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
    del dd
    out.execute("""INSERT INTO volume_ratio
        SELECT i.code, i.local_date, SUM(i.vo), d.vo,
               CASE WHEN d.vo > 0 THEN ROUND(1.0 * SUM(i.vo) / d.vo, 4) END,
               COUNT(*), SUM(i.vo > 0)
        FROM intraday_5m i LEFT JOIN daily d ON d.code = i.code AND d.date = i.local_date
        GROUP BY i.code, i.local_date""")

    # IG: the latest file generated before the trade day, as for the picks
    keyed: dict[str, set] = defaultdict(set)
    back = {}
    for code, trade in out.execute("SELECT DISTINCT code, trade_date FROM controls"):
        k = (date.fromisoformat(trade) - timedelta(days=1)).isoformat()
        keyed[k].add(code)
        back[k] = trade
    rows = ig_rows(args.refdata_db, {k: sorted(v) for k, v in keyed.items()})
    out.executemany(f"INSERT OR REPLACE INTO ig VALUES ({','.join('?' * (5 + len(ig_cols)))})",
                    [(back[r[0]], r[1], r[2], r[3], r[4] + 1, *r[5:]) for r in rows])

    # coverage gaps, as for the picks
    for pd_, tick, code, trade in out.execute("SELECT pick_date, ticker, code, trade_date "
                                              "FROM controls ORDER BY 1, 2").fetchall():
        bars = dict(out.execute("SELECT local_date, SUM(vo > 0) FROM intraday_5m WHERE code = ? "
                                "GROUP BY local_date", (code,)))
        if trade not in bars:
            reason = "no 5m bars on the trade day"
        elif not bars[trade]:
            reason = "5m bars on the trade day, none with volume"
        else:
            reason = None
        if reason:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)", (pd_, tick, trade, reason))
        missing = [d for d in CAL.sessions_window(trade, -(LOOKBACK_5M + 1))
                   if d.date().isoformat() not in bars]
        if missing:
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pd_, tick, trade, f"{len(missing)} lookback sessions with no 5m bars"))
        if not out.execute("SELECT 1 FROM daily WHERE code = ? AND date = ? AND vo > 0",
                           (code, trade)).fetchone():
            out.execute("INSERT INTO coverage_gaps VALUES (?,?,?,?)",
                        (pd_, tick, trade, "no daily bar with volume on the trade day"))

    # balance: picks that got controls against their controls
    pk = pd.read_sql("SELECT p.atr_pct, p.dollar_volume FROM pick_inputs p WHERE EXISTS "
                     "(SELECT 1 FROM controls c WHERE c.pick_date = p.pick_date "
                     "AND c.matched_ticker = p.ticker)", out)
    ct = pd.read_sql("SELECT atr_pct, dollar_volume FROM controls", out)
    for name, col in (("ln_atr_pct", "atr_pct"), ("ln_dollar_volume", "dollar_volume")):
        a, b = np.log(pk[col]), np.log(ct[col])
        smd = (a.mean() - b.mean()) / math.sqrt((a.var(ddof=1) + b.var(ddof=1)) / 2)
        out.execute("INSERT INTO balance VALUES (?,?,?,?,?,?,?,?,?)",
                    (name, len(a), len(b), a.mean(), b.mean(), round(smd, 4),
                     int(abs(smd) > SMD_FLAG), pk[col].median(), ct[col].median()))

    # recompute 5 picks and 5 controls from bars in the extracts' own daily
    # tables (picks: the delivered in-sample extract's source, ndm.db)
    ndm = sqlite3.connect(f"file:{args.ndm_db}?mode=ro", uri=True)
    lo = sessions_ending(FIRST_PICK, DV_N)[0]
    rng = np.random.default_rng(20261203)
    for role, conn, rows_ in (
            ("pick", ndm, out.execute("SELECT pick_date, ticker, code, atr_pct, dollar_volume "
                                      "FROM pick_inputs WHERE eligible ORDER BY 1, 2"
                                      ).fetchall()),
            ("control", out, out.execute("SELECT pick_date, ticker, code, atr_pct, "
                                         "dollar_volume FROM controls ORDER BY 1, 2"
                                         ).fetchall())):
        for i in sorted(rng.choice(len(rows_), 5, replace=False)):
            d, t, code, atr, dv = rows_[i]
            g = pd.read_sql("SELECT date, hi, lo, cl, ac, vo FROM daily WHERE code = ? AND "
                            "date BETWEEN ? AND ?", conn, params=(code, lo, LAST_PICK)
                            ).set_index("date")
            ra, rd, _ = measures(g, d, sessions_ending(d, DV_N))
            out.execute("INSERT INTO recompute_check VALUES (?,?,?,?,?,?,?)",
                        (role, d, t, atr, ra, dv, rd))
    ndm.close()

    # acceptance checks
    problems = []
    per_date = dict(out.execute("SELECT pick_date, COUNT(*) FROM controls GROUP BY 1"))
    full = [d for d, n in out.execute("SELECT pick_date, SUM(eligible) FROM pick_inputs "
                                      "GROUP BY 1") if n == 5]
    short = [d for d in full if per_date.get(d, 0) != 10]
    if short:
        problems.append(f"dates with 5 eligible picks but not 10 controls: {short}")
    bad = out.execute("""SELECT c.pick_date, c.ticker FROM controls c JOIN src.candidates k
        ON k.pick_date = c.pick_date AND k.ticker = c.ticker WHERE NOT k.eligible""").fetchall()
    if bad:
        problems.append(f"controls not eligible: {bad[:5]}")
    ndm = sqlite3.connect(f"file:{args.ndm_db}?mode=ro", uri=True)
    pick_days = defaultdict(set)
    for d, t in ndm.execute("SELECT pick_date, ticker FROM picks"):
        pick_days[t].add(d)
    ndm.close()
    clash = [(d, t) for d, t in out.execute("SELECT pick_date, ticker FROM controls")
             if any(x in pick_days[t] for x in sessions_ending(d, EXCLUDE_BEFORE + 1))]
    if clash:
        problems.append(f"controls picked on D or the 5 sessions before: {clash[:5]}")
    if out.execute("SELECT COUNT(*) FROM (SELECT pick_date, ticker FROM controls "
                   "GROUP BY 1, 2 HAVING COUNT(*) > 1)").fetchone()[0]:
        problems.append("a control twice on one date")
    late = []
    for (t,) in out.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if t == "extract_info":
            continue
        for col in [r[1] for r in out.execute(f"PRAGMA table_info({t})")]:
            if col == "fetched_at":
                continue
            if any(k in col for k in ("date", "_at", "_utc", "_ny", "renamed_on", "session",
                                      "source_modified")):
                mx = out.execute(f"SELECT MAX(substr({col}, 1, 10)) FROM {t} WHERE "
                                 f"typeof({col}) = 'text' AND {col} GLOB '[12][0-9][0-9][0-9]-*'"
                                 ).fetchone()[0]
                limit = NEXT_UTC_DATE if col.endswith(("_utc", "_at")) else CUTOFF
                if mx and mx > limit:
                    late.append((t, col, mx))
    for t in ("earnings_8k", "periodic_reports"):
        mx = out.execute(f"SELECT MAX(substr(accepted_ny, 1, 10)) FROM {t}").fetchone()[0]
        if mx and mx > CUTOFF:
            late.append((t, "accepted_ny", mx))
    if late:
        problems.append(f"dated after {CUTOFF}: {late}")
    if out.execute("SELECT COUNT(*) FROM match_pool WHERE snapshot_date > pick_date"
                   ).fetchone()[0]:
        problems.append("a snapshot dated after its pick date")
    if problems:
        sys.exit("; ".join(problems))

    counts = {t: out.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in (
        "controls", "candidates", "pick_inputs", "match_pool", "daily", "intraday_5m",
        "coverage_gaps", "ig", "splits", "earnings_8k")}
    info = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "eodhd2_commit": git_commit(),
            "request": "ndm/proposals/eodhd2-ndm-orb.md, follow-up of 2026-12-03",
            "addon_to": "ndm_insample_2026-12-01.db",
            "in_sample": f"picks {FIRST_PICK}..{LAST_PICK}, trade days to {CUTOFF}",
            "rule": f"ATR% over {ATR_N} true ranges (adjusted), median vo x cl over {DV_N} "
                    f"sessions, z-scored ln values over eligible candidates and picks "
                    f"(population SD), Euclidean; {PER_PICK} nearest per pick, picks in "
                    "ascending order of nearest distance, ties to the first ticker; "
                    f"excluded: picks of D and the {EXCLUDE_BEFORE} sessions before",
            "lookback_5m_sessions": str(LOOKBACK_5M),
            "lookback_daily_sessions": str(LOOKBACK_DAILY),
            **{f"rows_{k}": str(v) for k, v in counts.items()}, **sources}
    out.executemany("INSERT INTO extract_info VALUES (?,?)", sorted(info.items()))
    out.commit()
    out.execute("DETACH DATABASE src")
    out.execute("VACUUM")
    out.close()
    args.out.chmod(0o444)
    log.info("wrote %s: %s", args.out, counts)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["select", "bars", "earnings", "build"])
    p.add_argument("--db", required=True, type=Path)
    for name in ("ndm-db", "universe-db", "reuse-extract", "otreplica-db", "alphanume-db",
                 "refdata-db"):
        p.add_argument(f"--{name}", type=Path)
        add_origin_arg(p, name)
    p.add_argument("--controls-db-origin")
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        force=True)
    {"select": step_select, "bars": step_bars, "earnings": step_earnings,
     "build": step_build}[args.step](args)


if __name__ == "__main__":
    main()
