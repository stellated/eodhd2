#!/usr/bin/env python3
"""Reused symbols in qgmi's in-sample bars: an add-on extract with the
right series (Ian, 2026-12-01).

EODHD gives a symbol to whichever security holds it today, and moves the
earlier holder's history to `<symbol>_old`, `_old1`, `_old2`... The ndm
build found this for SPWR, PARA and WOLF. universe.db
(get_universe_daily.py), the source of qgmi's in-sample `daily`, fetched
every Alphanume ticker under its plain symbol, so where a symbol has been
reused since, its bars for 2019-2024 are another company's, or missing
(FB is a 2025 ETF at EODHD; Facebook is FB_old).

The replica (qgmi_otreplica_2026-11-30.db, --replica-extract) is checked
too: its member dates count as in-sample dates, and its extra codes' bars
(otreplica.db) are compared like universe.db's. AZN is the case: the
replica keeps ADRs, and AstraZeneca's ADR is AZN_old (EODHD's AZN is a
barely traded listing now).

Steps, into one local work db (--db):
  fetch   for every universe.db or otreplica.db ticker whose symbol has `_old` variants in
          EODHD's symbol lists (otreplica.db's copy, 2026-11-30), each
          variant's daily CSV from LOOKBACK_DAYS before the first
          rebalance to BARS_THROUGH, stored raw (one call each)
  build   the add-on extract (--out)

Rule: each `_old` series, from 400 days before the ticker's first
in-sample date to BARS_THROUGH, is split into segments (`segments()`):
runs of days with volume, broken at more than GAP_SESSIONS sessions
without volume and at a shell-to-listing jump. A segment is used where it
has a bar with volume on one of the ticker's in-sample snapshot or pick
dates on which universe.db's bar is missing or another security (a close
more than 1% away). A segment that differs only in the lookback is left
out: for new listings (WISH, GB, LDI) it's a pre-listing shell's prices,
which would fake a year of momentum. On a used segment (`reuse_span`,
first to last day with volume) its bars replace universe.db's for that
code. Elsewhere universe.db's bars stand: after the old holder's last
day, the symbol is the new holder's.

One-day moves of more than 2x in `ac` inside a span (a bankruptcy, a
reverse split EODHD didn't adjust, or two securities in one series) are
listed in `jumps`, not changed.

Evidence, not assumed: on every snapshot date with an Alphanume market
cap at most IMPLIED_MAX_AGE days old, each close is set against the
implied price (market_cap / shares_outstanding, within 0.67-1.5x as in
build_qgmi_extract.py). The build stops if universe.db's close fits where
the `_old` close doesn't, on any such date.

Not handled (listed in `ambiguous`): symbols with two `_old` series
trading on the same days, where the right one can't be told by date.
Reuse with no `_old` series at EODHD (the old holder renamed, its history
under its new symbol) isn't found by this scan.

  build_qgmi_reuse.py fetch --db ~/data/qgmi_reuse.db \\
      --universe-db ~/data/universe.db --otreplica-db ~/data/otreplica.db \\
      --alphanume-db ~/data/alphanume.db
  build_qgmi_reuse.py build --db ~/data/qgmi_reuse.db \\
      --universe-db ~/data/universe.db --otreplica-db ~/data/otreplica.db \\
      --alphanume-db ~/data/alphanume.db \\
      --replica-extract qgmi_otreplica_2026-11-30.db --out qgmi_reuse_<date>.db
"""
import argparse
import bisect
import io
import json
import logging
import os
import re
import sqlite3
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from build_qgmi_extract import (  # noqa: E402
    BARS_THROUGH,
    FIRST_REBALANCE,
    LAST_REBALANCE,
    git_commit,
)
from extract_source import add_origin_arg, source_info  # noqa: E402
from get_universe_daily import LOOKBACK_DAYS  # noqa: E402

import eodhd_share  # noqa: E402
from eodhd_io import csv2pandas_daily  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    force=True)
log = logging.getLogger("build_qgmi_reuse")

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) eodhd2-research"}
OLD_RE = re.compile(r"(.+?)_old(\d*)")
FETCH_FROM = FIRST_REBALANCE - timedelta(days=LOOKBACK_DAYS)
DIFF_TOL = 0.01          # a close more than 1% from the _old close is another security
BAND = (0.67, 1.5)       # implied-price band, as build_qgmi_extract.py
IMPLIED_MAX_AGE = 10     # days; an older market cap isn't used as evidence
GAP_SESSIONS = 10        # a longer run without volume splits an _old series
SHELL_PRICE, SHELL_JUMP = 1.0, 10.0   # a pre-listing shell's prices end in a jump like this

_DDL = """
CREATE TABLE IF NOT EXISTS old_csv (
    symbol TEXT PRIMARY KEY, base TEXT NOT NULL, name TEXT, listing TEXT,
    status TEXT NOT NULL, body TEXT, fetched_at TEXT NOT NULL)
"""


def _redact(s: str, token: str) -> str:
    return re.sub(r"api_token=[^&\s]+", "api_token=***", s.replace(token, "***"))


def old_variants(otreplica: Path) -> dict[str, list[tuple[str, str, str]]]:
    """base symbol -> [(old symbol, name, listing)] from EODHD's symbol lists."""
    conn = sqlite3.connect(f"file:{otreplica}?mode=ro", uri=True)
    out = defaultdict(list)
    for listing, body in conn.execute("SELECT listing, body FROM eodhd_lists"):
        for r in json.loads(body):
            m = OLD_RE.fullmatch(r["Code"])
            if m:
                out[m.group(1)].append((r["Code"], r["Name"], listing))
    conn.close()
    return out


def universe_bases(universe: Path) -> set[str]:
    conn = sqlite3.connect(f"file:{universe}?mode=ro", uri=True)
    bases = {c[:-3] for (c,) in conn.execute("SELECT code FROM fetch_status") if c.endswith(".US")}
    conn.close()
    return bases


def step_fetch(args) -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    olds = old_variants(args.otreplica_db)
    bases = universe_bases(args.universe_db) | universe_bases(args.otreplica_db)
    db = sqlite3.connect(args.db)
    db.execute(_DDL)
    done = {s for (s,) in db.execute("SELECT symbol FROM old_csv")}
    todo = [(b, *o) for b in sorted(bases & olds.keys()) for o in olds[b] if o[0] not in done]
    log.info("%d universe symbols have _old variants; %d variants to fetch",
             len(bases & olds.keys()), len(todo))

    def get(item):
        base, sym, name, listing = item
        try:
            r = eodhd_share.get(f"https://eodhd.com/api/eod/{sym}.US",
                             params={"api_token": token, "fmt": "csv", "period": "d",
                                     "from": FETCH_FROM.isoformat(),
                                     "to": BARS_THROUGH.isoformat()},
                             headers=UA, timeout=60)
            if r.status_code != 200:
                return item, f"http {r.status_code}", None
            if not r.text.startswith("Date,"):
                return item, "no data", None      # EODHD answers "Value" for these
            return item, "ok", r.text
        except Exception as e:  # recorded, rerun retries it
            return item, _redact(f"error {type(e).__name__}: {e}", token)[:300], None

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
    log.info("old_csv: %s", db.execute(
        "SELECT status, COUNT(*) FROM old_csv GROUP BY 1").fetchall())


def membership(alphanume: Path) -> tuple[dict, dict, dict]:
    """ticker (EODHD form, no suffix) -> in-sample snapshot dates, weekly
    dates, pick dates."""
    snap, weekly, picks = defaultdict(set), defaultdict(set), defaultdict(set)
    conn = sqlite3.connect(f"file:{alphanume}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT w.job, r.body FROM raw_responses r JOIN windows w ON w.id = r.window_id "
        "WHERE w.job IN ('optionable', 'qgmi') AND w.capture = 'history' "
        "AND w.completed_at IS NOT NULL AND w.superseded = 0")
    lo, hi = FIRST_REBALANCE.isoformat(), LAST_REBALANCE.isoformat()
    for job, body in rows:
        for row in json.loads(body)["data"]:
            d = row["date"]
            if not lo <= d <= hi:
                continue
            t = row["ticker"].strip().upper().replace(".", "-")
            if job == "qgmi":
                picks[t].add(d)
            else:
                snap[t].add(d)
                if row.get("has_weeklies") in (1, True, "1", "true", "True"):
                    weekly[t].add(d)
    conn.close()
    return snap, weekly, picks


def replica_members(extract: Path) -> dict[str, set[str]]:
    """ticker (EODHD form, no suffix) -> in-sample dates on which qgmi's
    replica (ot_replica, member = 1) has it."""
    out = defaultdict(set)
    conn = sqlite3.connect(f"file:{extract}?mode=ro", uri=True)
    for code, d in conn.execute("SELECT code, date FROM ot_replica WHERE member = 1 "
                                "AND date BETWEEN ? AND ?",
                                (FIRST_REBALANCE.isoformat(), LAST_REBALANCE.isoformat())):
        out[code[:-3]].add(d)
    conn.close()
    return out


def implied_prices(alphanume: Path, tickers: set[str]) -> dict[str, tuple[list, list]]:
    """ticker -> (sorted dates, prices) from Alphanume's market cap, in-sample only."""
    acc = defaultdict(dict)
    conn = sqlite3.connect(f"file:{alphanume}?mode=ro", uri=True)
    for (body,) in conn.execute(
            "SELECT r.body FROM raw_responses r JOIN windows w ON w.id = r.window_id "
            "WHERE w.job = 'market_cap' AND w.capture = 'history' AND w.superseded = 0"):
        for row in json.loads(body)["data"]:
            t = row["ticker"].strip().upper().replace(".", "-")
            if (t in tickers and row["date"] <= LAST_REBALANCE.isoformat()
                    and row.get("market_cap") and row.get("shares_outstanding")):
                acc[t][row["date"]] = row["market_cap"] / row["shares_outstanding"]
    conn.close()
    return {t: (sorted(v), [v[d] for d in sorted(v)]) for t, v in acc.items()}


def implied_on(imp, t: str, d: str):
    if t not in imp:
        return None, None
    ds, ps = imp[t]
    i = bisect.bisect_right(ds, d) - 1
    if i < 0 or (date.fromisoformat(d) - date.fromisoformat(ds[i])).days > IMPLIED_MAX_AGE:
        return None, None
    return ps[i], ds[i]


def fits(x, p) -> bool:
    return x is not None and p is not None and BAND[0] <= x / p <= BAND[1]


def segments(pdf) -> list[tuple]:
    """Splits one padded series into (first, last, rows, {date: cl}) runs of
    days with volume, breaking at a gap of more than GAP_SESSIONS sessions
    without volume (EODHD's old series sometimes go quiet while another
    security holds the symbol) and at a shell-to-listing jump (a close under
    SHELL_PRICE followed by a rise of more than SHELL_JUMP times in `ac`)."""
    real = pdf.index[pdf["vo"] > 0].tolist()
    if not real:
        return []
    runs, start = [], real[0]
    for a, b in zip(real, real[1:]):
        pa, pb = pdf.loc[a], pdf.loc[b]
        shell = (pa["cl"] < SHELL_PRICE and pa["ac"] and pb["ac"] / pa["ac"] > SHELL_JUMP)
        if b - a - 1 > GAP_SESSIONS or shell:
            runs.append((start, a))
            start = b
    runs.append((start, real[-1]))
    out = []
    for i, j in runs:
        seg = pdf.loc[i:j]
        real_seg = seg[seg["vo"] > 0]
        out.append((str(seg["date"].iloc[0]), str(seg["date"].iloc[-1]), seg,
                    {str(r.date): r.cl for r in real_seg.itertuples()}))
    return out


def step_build(args) -> None:
    if args.out.exists():
        sys.exit(f"{args.out} exists")
    info = {"built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "eodhd2_commit": git_commit(),
            "first_rebalance": FIRST_REBALANCE.isoformat(),
            "last_rebalance": LAST_REBALANCE.isoformat(),
            "bars_through": BARS_THROUGH.isoformat(),
            "diff_tolerance": str(DIFF_TOL),
            "implied_band": f"{BAND[0]}-{BAND[1]}",
            "implied_max_age_days": str(IMPLIED_MAX_AGE)}
    for key, path, origin in (("universe_db", args.universe_db, args.universe_db_origin),
                              ("alphanume_db", args.alphanume_db, args.alphanume_db_origin),
                              ("otreplica_db", args.otreplica_db, args.otreplica_db_origin),
                              ("replica_extract", args.replica_extract,
                               args.replica_extract_origin)):
        info.update(source_info(key, path, origin))
    work = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    uni = sqlite3.connect(f"file:{args.universe_db}?mode=ro", uri=True)
    orp = sqlite3.connect(f"file:{args.otreplica_db}?mode=ro", uri=True)
    snap, weekly, picks = membership(args.alphanume_db)
    replica = replica_members(args.replica_extract)

    by_base = defaultdict(list)
    fetched_at = {}
    for sym, base, name, status, body, f in work.execute(
            "SELECT symbol, base, name, status, body, fetched_at FROM old_csv"):
        fetched_at[sym] = f
        if status == "ok":
            by_base[base].append((sym, name, body))

    spans, daily_rows, reb_rows, ambiguous, jumps = [], [], [], [], []
    for base in sorted(by_base):
        dates = sorted(snap[base] | picks[base] | replica[base])
        if not dates:
            continue
        lo = (date.fromisoformat(dates[0]) - timedelta(days=LOOKBACK_DAYS)).isoformat()
        hi = BARS_THROUGH.isoformat()
        code = base + ".US"
        series = {}
        for sym, name, body in by_base[base]:
            pdf = csv2pandas_daily(f"{sym}.US", io.StringIO(body))
            pdf = pdf[(pdf["date"].astype(str) >= lo) & (pdf["date"].astype(str) <= hi)]
            pdf = pdf.reset_index(drop=True)
            segs = segments(pdf)
            if segs:
                series[sym] = (name, segs)
        if not series:
            continue
        syms = sorted(series, key=lambda s: series[s][1][0][0])
        extent = {s: (series[s][1][0][0], series[s][1][-1][1]) for s in syms}
        overlap = [(a, b) for i, a in enumerate(syms) for b in syms[i + 1:]
                   if extent[a][0] <= extent[b][1] and extent[b][0] <= extent[a][1]]
        # the bars qgmi has for the code: its in-sample extract's (universe.db),
        # or for the replica's extra codes the replica extract's (otreplica.db)
        u = {}
        for conn in (orp, uni):
            u.update({d: cl for d, cl in conn.execute(
                "SELECT date, cl FROM daily WHERE code = ? AND vo > 0 AND date BETWEEN ? AND ?",
                (code, lo, hi))})

        def corrects(closes):
            """In-sample dates on which this segment is the stock and universe.db
            is missing or another security. A segment that differs only in the
            lookback is usually a pre-listing shell and isn't used."""
            return [d for d in dates if d in closes
                    and (d not in u or abs(u[d] / closes[d] - 1) > DIFF_TOL)]

        used = [(s, seg) for s in syms for seg in series[s][1] if corrects(seg[3])]
        if not used:
            continue
        if overlap:
            # no names: EODHD's are the latest holder's, which can postdate the cut-off
            ambiguous.append((code, ", ".join(syms), len(dates), len(weekly[base]),
                              len(picks[base])))
            continue
        for s, (first, last, seg, closes) in used:
            name = series[s][0]
            n_missing = sum(d not in u for d in closes)
            n_differ = sum(d in u and abs(u[d] / c - 1) > DIFF_TOL for d, c in closes.items())
            in_span = [d for d in dates if first <= d <= last]
            spans.append(dict(code=code, eodhd_symbol=f"{s}.US", eodhd_name=name,
                              replace_from=first, replace_to=last,
                              days_with_volume=len(closes), days_missing=n_missing,
                              days_differ=n_differ,
                              rebalances=len(in_span),
                              weekly_rebalances=sum(d in weekly[base] or d in replica[base]
                                                    for d in in_span),
                              picks=sum(d in picks[base] for d in in_span),
                              fetched_at=fetched_at[s]))
            out = seg.copy()
            out["code"] = code
            daily_rows += [(r.code, int(r.timestamp), str(r.datetime), str(r.date), r.op, r.hi,
                            r.lo, r.cl, r.ac, int(r.vo), f"{s}.US") for r in out.itertuples()]
            prev = None
            for r in out[out["vo"] > 0].itertuples():
                if prev is not None and prev.ac and r.ac and not 0.5 <= r.ac / prev.ac <= 2:
                    jumps.append((code, f"{s}.US", str(prev.date), str(r.date), prev.cl, r.cl,
                                  round(r.ac / prev.ac, 4)))
                prev = r
            for d in in_span:
                reb_rows.append(dict(code=code, date=d, eodhd_symbol=f"{s}.US",
                                     in_snapshot=int(d in snap[base]),
                                     in_replica=int(d in replica[base]),
                                     has_weeklies=int(d in weekly[base] or d in replica[base]),
                                     is_pick=int(d in picks[base]),
                                     extract_cl=u.get(d), corrected_cl=closes.get(d)))

    imp = implied_prices(args.alphanume_db, {r["code"][:-3] for r in reb_rows})
    for r in reb_rows:
        p, pd_ = implied_on(imp, r["code"][:-3], r["date"])
        r["implied_price"], r["implied_date"] = p, pd_
        ce, cc = r["extract_cl"], r["corrected_cl"]
        r["status"] = ("missing" if ce is None and cc is not None else
                       "no_bar" if cc is None else
                       "same" if abs(ce / cc - 1) <= DIFF_TOL else "differs")
        r["implied_check"] = (None if p is None or r["status"] in ("same", "no_bar") else
                              "both" if fits(ce, p) and fits(cc, p) else
                              "extract" if fits(ce, p) else
                              "corrected" if fits(cc, p) else "neither")
    against = [r for r in reb_rows if r["implied_check"] == "extract"]
    if against:
        sys.exit(f"implied price favours universe.db over the _old series on {len(against)} "
                 f"rows, e.g. {against[:3]}")

    out = sqlite3.connect(args.out)
    out.executescript("""
    CREATE TABLE daily (code TEXT NOT NULL, timestamp INTEGER NOT NULL, datetime TEXT NOT NULL,
        date TEXT NOT NULL, op REAL, hi REAL, lo REAL, cl REAL, ac REAL, vo INTEGER,
        eodhd_symbol TEXT NOT NULL, PRIMARY KEY (code, timestamp));
    CREATE TABLE reuse_span (code TEXT NOT NULL, eodhd_symbol TEXT NOT NULL, eodhd_name TEXT,
        replace_from TEXT NOT NULL, replace_to TEXT NOT NULL, days_with_volume INTEGER,
        days_missing INTEGER, days_differ INTEGER, rebalances INTEGER,
        weekly_rebalances INTEGER, picks INTEGER, fetched_at TEXT,
        PRIMARY KEY (code, replace_from));
    CREATE TABLE reuse_rebalance (code TEXT NOT NULL, date TEXT NOT NULL,
        eodhd_symbol TEXT NOT NULL, in_snapshot INTEGER, in_replica INTEGER,
        has_weeklies INTEGER, is_pick INTEGER,
        extract_cl REAL, corrected_cl REAL, status TEXT, implied_price REAL, implied_date TEXT,
        implied_check TEXT, PRIMARY KEY (code, date));
    CREATE TABLE ambiguous (code TEXT PRIMARY KEY, eodhd_symbols TEXT,
        rebalances INTEGER, weekly_rebalances INTEGER, picks INTEGER);
    CREATE TABLE jumps (code TEXT NOT NULL, eodhd_symbol TEXT NOT NULL, prev_date TEXT,
        date TEXT NOT NULL, prev_cl REAL, cl REAL, ac_ratio REAL, PRIMARY KEY (code, date));
    CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
    """)
    out.executemany("INSERT INTO daily VALUES (?,?,?,?,?,?,?,?,?,?,?)", daily_rows)
    cols = ["code", "eodhd_symbol", "eodhd_name", "replace_from", "replace_to",
            "days_with_volume", "days_missing", "days_differ", "rebalances",
            "weekly_rebalances", "picks", "fetched_at"]
    out.executemany(f"INSERT INTO reuse_span VALUES ({','.join('?' * len(cols))})",
                    [tuple(s[c] for c in cols) for s in spans])
    rcols = ["code", "date", "eodhd_symbol", "in_snapshot", "in_replica", "has_weeklies",
             "is_pick",
             "extract_cl", "corrected_cl", "status", "implied_price", "implied_date",
             "implied_check"]
    out.executemany(f"INSERT INTO reuse_rebalance VALUES ({','.join('?' * len(rcols))})",
                    [tuple(r[c] for c in rcols) for r in reb_rows])
    out.executemany("INSERT INTO ambiguous VALUES (?,?,?,?,?)", ambiguous)
    out.executemany("INSERT INTO jumps VALUES (?,?,?,?,?,?,?)", jumps)
    out.commit()

    # hard checks: nothing after the cut-offs, spans inside the daily rows
    late = out.execute("SELECT COUNT(*) FROM daily WHERE date > ?", (hi,)).fetchone()[0]
    late += out.execute("SELECT COUNT(*) FROM reuse_rebalance WHERE date > ? OR implied_date > ?",
                        (LAST_REBALANCE.isoformat(), LAST_REBALANCE.isoformat())).fetchone()[0]
    late += out.execute("SELECT COUNT(*) FROM reuse_span WHERE replace_to > ?", (hi,)).fetchone()[0]
    if late:
        sys.exit(f"{late} rows after the cut-off")
    counts = {t: out.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
              for t in ("daily", "reuse_span", "reuse_rebalance", "ambiguous", "jumps")}
    info.update({f"rows_{k}": str(v) for k, v in counts.items()})
    out.executemany("INSERT INTO extract_info VALUES (?, ?)", sorted(info.items()))
    out.commit()
    out.close()
    log.info("built %s: %s", args.out, counts)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("step", choices=["fetch", "build"])
    p.add_argument("--db", required=True, type=Path)
    p.add_argument("--universe-db", required=True, type=Path)
    p.add_argument("--otreplica-db", required=True, type=Path)
    p.add_argument("--alphanume-db", required=True, type=Path)
    p.add_argument("--replica-extract", type=Path,
                   help="qgmi's delivered replica extract (build: its ot_replica members)")
    p.add_argument("--out", type=Path)
    for n in ("universe-db", "otreplica-db", "alphanume-db", "replica-extract"):
        add_origin_arg(p, n)
    args = p.parse_args()
    if args.step == "fetch":
        step_fetch(args)
    else:
        if not args.out or not args.replica_extract:
            sys.exit("build needs --out and --replica-extract")
        step_build(args)


if __name__ == "__main__":
    main()
