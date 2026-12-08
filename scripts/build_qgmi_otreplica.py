#!/usr/bin/env python3
"""qgmi's request for the optionable replica over its in-sample months
(~/repos/analysis/qgmi/proposals/eodhd2-ot-replica.md): which stocks had
weekly options on each of the 70 rebalance dates (2019-01-02..2024-10-01),
point-in-time, with bars and IG rows for the stocks qgmi's extract lacks.

The daily capture (get_optionable.py) only starts 2026-11-26, so the
history comes from weekly-options lists archived by the Wayback Machine
(Ian, 2026-11-29). Four families of list:
- cboe: Cboe's "available weeklys" page (2018-2020, with its own "As Of"
  date, used as the list date), its JSON (2021) and CSV (2022-2024), and
  Cboe's symbol directory of weeklys (2021-2024);
- occ: OCC's weekly options summary, every exchange, with each symbol's
  effective date (2021-2024);
- nyse_arca / nyse_american: NYSE's short-term options pages (2019-2024).
The last three were added 2026-11-30 (qgmi's follow-up: Cboe's list misses
weeklies listed only elsewhere); the daily capture takes all four.
Captures after LAST_REBALANCE aren't fetched (qgmi's hold-out).

On each rebalance date (Ian, 2026-11-30):
- a ticker is listed if it's on any family's list in force: that family's
  newest list dated strictly before the date, counted while at most
  MAX_LIST_AGE_DAYS old (the freshest always counts);
- or, flagged `via_effective`, an OCC list captured after the date (still
  before the hold-out) shows its weeklies effective since before it. This
  stands in for the archive's gaps; live use has a fresh list every day.
Members: EODHD types it Common Stock and it isn't an index option
(INDEX_RE on any of its list names). ADRs are kept (qgmi: OT keeps them;
`adr` marks them). Where EODHD's current symbol is another security (a
reused symbol: FB), the list's own names decide. No exchange filter:
EODHD's exchange is today's, and a stock since moved to OTC (SRNE) was
listed then. EODHD's current and delisted symbol lists (2 calls) classify
the tickers, so a stock delisted since is kept; the classification itself
is today's.

Steps, all into one local db (--db, e.g. ~/data/otreplica.db):
  lists   Wayback captures (raw bodies) and EODHD's symbol lists
  bars    daily bars, through ticker_aliases, for replica stocks missing
          from qgmi's extract, from 400 days before their first replica
          date to BARS_THROUGH
  build   the extract (--out) and the request's acceptance checks

  build_qgmi_otreplica.py lists --db ~/data/otreplica.db
  build_qgmi_otreplica.py bars  --db ~/data/otreplica.db \\
      --qgmi-extract qgmi_insample_2026-10-29.db --refdata-db refdata.db
  build_qgmi_otreplica.py build --db otreplica.<date>.db \\
      --qgmi-extract qgmi_insample_2026-10-29.db --refdata-db refdata.db \\
      --optionable-db ~/data/optionable.db --out qgmi_otreplica_<date>.db
"""
import argparse
import csv
import gzip
import io
import json
import logging
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from build_qgmi_extract import NOTIONAL_MIN, classify_bar, git_commit  # noqa: E402
from extract_source import add_origin_arg, source_info  # noqa: E402
from get_ig_margins import OUTPUT_COLUMNS as IG_COLUMNS  # noqa: E402
from get_ig_margins import create_resolved_view  # noqa: E402
from get_optionable import (  # noqa: E402
    ADR_RE,
    INDEX_RE,
    TICKER_RE,
    UA,
    norm,
    parse_nyse_short_term,
    parse_occ_weeklys,
)
from get_universe_daily import _DDL_STATUS, LOOKBACK_DAYS, record  # noqa: E402

import eodhd_share  # noqa: E402
from eodhd_io import Database, _fetch_daily_resolved, _redact_token, pandas2sqlite  # noqa: E402

FIRST_REBALANCE = date(2019, 1, 2)
LAST_REBALANCE = date(2024, 10, 1)
BARS_THROUGH = date(2024, 11, 4)
MIN_LIST_ROWS = 300  # a capture with fewer tickers isn't a full list
CDX = "https://web.archive.org/cdx/search/cdx"
WAYBACK = "https://web.archive.org/web/{ts}id_/{url}"
SOURCES = {  # name: (archived URL, CDX from, kind)
    "cboe_page": ("www.cboe.com/products/weeklys-options/available-weeklys", "20180601"),
    "cboe_json": ("www.cboe.com/available_weeklys/availble_weeklys_equities/", "2020"),
    "cboe_csv": ("www.cboe.com/available_weeklys/get_csv_download/", "2020"),
    "symdir_html": ("www.cboe.com/us/options/symboldir/weeklys_options/", "2020"),
    "symdir_csv": ("www.cboe.com/us/options/symboldir/weeklys_options/?download=csv", "2020"),
    # added 2026-11-30 (qgmi's follow-up): other exchanges' weeklies
    "occ_csv": ("marketdata.theocc.com/weekly-options?action=download", "2018"),
    "nyse_arca": ("www.nyse.com/products/options-nyse-arca-short-term", "2018"),
    "nyse_american": ("www.nyse.com/products/options-nyse-american-short-term", "2018"),
}
# One list per family is in force on a date: the family's newest capture
# dated before it, whichever of its URLs that came from.
FAMILY = {"cboe_page": "cboe", "cboe_json": "cboe", "cboe_csv": "cboe", "symdir_html": "cboe",
          "symdir_csv": "cboe", "occ_csv": "occ", "nyse_arca": "nyse_arca",
          "nyse_american": "nyse_american"}
FAMILY_ORDER = ["occ", "cboe", "nyse_arca", "nyse_american"]  # whose name is shown
# A family's list counts only while at most this old (the freshest list in
# force always counts): a stale list keeps stocks that have lost their
# weeklies (Ian, 2026-11-30; NYSE Arca's 2022-07 list would still count in
# 2024 otherwise).
MAX_LIST_AGE_DAYS = 120
EODHD_LIST = "https://eodhd.com/api/exchange-symbol-list/US"
# Index options (INDEX_RE, from get_optionable.py): the name ends in
# "Index", or the ticker reads as one on another list (SPX is just "SPX" on
# one). EODHD's delisted list has stray "Common Stock" rows under SPX and
# RUT, so the type alone doesn't exclude them. ETFs named "... Index Fund"
# don't match and are excluded by type anyway.

SCHEMA = """
CREATE TABLE IF NOT EXISTS wb_captures (
    source TEXT NOT NULL, ts TEXT NOT NULL, url TEXT NOT NULL, body BLOB,
    fetched_at TEXT NOT NULL, n_rows INTEGER, as_of TEXT, error TEXT,
    PRIMARY KEY (source, ts));
CREATE TABLE IF NOT EXISTS wb_rows (
    source TEXT NOT NULL, ts TEXT NOT NULL, ticker TEXT NOT NULL, name TEXT,
    PRIMARY KEY (source, ts, ticker));
CREATE TABLE IF NOT EXISTS wb_effective (
    source TEXT NOT NULL, ts TEXT NOT NULL, ticker TEXT NOT NULL, effective TEXT,
    PRIMARY KEY (source, ts, ticker));
CREATE TABLE IF NOT EXISTS eodhd_lists (
    listing TEXT PRIMARY KEY CHECK (listing IN ('current', 'delisted')),
    body BLOB NOT NULL, fetched_at TEXT NOT NULL);
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    force=True)
log = logging.getLogger("build_qgmi_otreplica")


# ---- parsing (pure) ---------------------------------------------------------

def _ticker(s: str) -> str | None:
    s = s.strip().rstrip("*").strip().upper()
    return s if TICKER_RE.fullmatch(s) else None


def parse_capture(source: str, body: bytes) -> tuple[str | None, dict[str, str]]:
    """(as_of ISO date or None, {ticker: name}) from one archived list."""
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    text = body.decode("utf-8", errors="replace")
    out: dict[str, str] = {}
    as_of = None
    if source == "cboe_page":
        # the list's heading; not the "New Weeklys Now Available ... As Of
        # 11/12/2015" banner every capture also carries
        m = re.search(r"(?<!New )Weeklys Available For Trading As Of (\d{2}/\d{2}/\d{4})",
                      text)
        if m:
            as_of = datetime.strptime(m.group(1), "%m/%d/%Y").date().isoformat()
        for table in BeautifulSoup(text, "lxml").find_all("table"):
            rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                    for tr in table.find_all("tr")]
            if not rows or not rows[0] or rows[0][0].lower() != "ticker":
                continue
            for r in rows[1:]:
                if len(r) >= 2 and (t := _ticker(r[0])):
                    out[t] = r[1]
    elif source == "symdir_html":
        for table in BeautifulSoup(text, "lxml").find_all("table"):
            for tr in table.find_all("tr"):
                r = [c.get_text(" ", strip=True) for c in tr.find_all("td")]
                if len(r) >= 2 and (t := _ticker(r[1])):
                    out[t] = r[0]
    elif source == "cboe_json":
        for t, name, *_ in json.loads(text)["data"]:   # 2026: a third field, expiry days
            if (t := _ticker(t)):
                out[t] = name
    elif source == "cboe_csv":   # ticker, name, ...; first rows are expiry calendars
        for r in csv.reader(io.StringIO(text)):
            # the calendar rows' labels ("Standard", ...) aren't upper case
            if len(r) >= 2 and (t := _ticker(r[0])) and r[0].strip() == t:
                out[t] = r[1].strip()
    elif source == "symdir_csv":  # Company Name, Stock Symbol
        for r in list(csv.reader(io.StringIO(text)))[1:]:
            if len(r) >= 2 and (t := _ticker(r[1])):
                out[t] = r[0].strip()
    elif source == "occ_csv":
        as_of, out = parse_occ_weeklys(text)[:2]
    elif source in ("nyse_arca", "nyse_american"):
        out = parse_nyse_short_term(text)
    else:
        raise ValueError(source)
    return as_of, out


def list_date(ts: str, as_of: str | None) -> str:
    """When a capture's list was public: its own "As Of" date if it states
    one (never later than the capture), else the capture date."""
    cap = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
    return min(as_of, cap) if as_of else cap


def choose_lists(lists: list[tuple[str, str, str]], rebalances: list[str]) -> dict:
    """{rebalance: {family: (list_date, source, ts)}}: each family's newest
    list dated strictly before each rebalance date. lists = [(list_date,
    source, ts)]."""
    lists = sorted(lists)
    out = {}
    for reb in rebalances:
        chosen = {}
        for x in lists:
            if x[0] < reb:
                chosen[FAMILY[x[1]]] = x
        out[reb] = chosen
    return out


FUND_RE = re.compile(r"\b(ETF|ETN|ETNS|FUND|FD|FDS|TRUST|TR|SHARES|ISHARES|SPDR|PROSHARES|"
                     r"DIREXION|VANGUARD|INVESCO|VANECK|XTRACKERS|WISDOMTREE|NOTES)\b", re.I)


def _first_word(name: str | None) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w != "the"]
    return words[0][:4] if words else ""


def same_issuer(a: str | None, b: str | None) -> bool:
    """Crude: names start with the same word ("Alibaba Group Holding Ltd" /
    "ALIBABA GROUP HLDG LTD SPONSORED ADS"). Used so a name found under the
    same symbol for another issuer (a reused symbol) doesn't count."""
    return bool(_first_word(a)) and _first_word(a) == _first_word(b)


def classify(ticker: str, list_name: str | None, current: dict, delisted: dict,
             other_names: list[str] = (), index: bool = False,
             occ_name: str | None = None) -> dict:
    """EODHD match and membership for one listed weeklys ticker.
    current / delisted: {code: symbol dict} from EODHD's lists.
    other_names: the ticker's names on the other archived lists; occ_name:
    OCC's current name for the symbol (may be a later issuer). Both count
    towards the ADR test only for the same issuer, and only the archived
    names towards the fund test. index: the ticker reads as an index option
    on some list."""
    listing, s = None, None
    for name, table in (("current", current), ("delisted", delisted)):
        s = table.get(ticker) or table.get(norm(ticker))
        if s:
            listing = name
            break
    eodhd_name = s and s.get("Name")
    reused = int(listing == "current" and (ticker in delisted or norm(ticker) in delisted))
    eodhd_type = s and s.get("Type")
    # EODHD's current symbol is another security (FB is a ProShares ETF
    # now): trust the list's names unless one reads as a fund (VXX is
    # "iPath ... Short-Term FT" on one list, "... Futures ETN" on another).
    if (s and listing == "current" and eodhd_type != "Common Stock" and list_name
            and not same_issuer(eodhd_name, list_name)
            and not any(n and FUND_RE.search(n) for n in [list_name, *other_names])):
        eodhd_type, reused = "Common Stock (list)", 1
    adr = bool(ADR_RE.search(list_name or "")) or any(
        n and ADR_RE.search(n) and same_issuer(n, list_name)
        for n in [eodhd_name, occ_name, *other_names])
    index = index or bool(list_name and INDEX_RE.search(list_name))
    code = f"{s['Code']}.US" if s else f"{ticker.replace('.', '-').replace('/', '-')}.US"
    # ADRs are members (qgmi, 2026-11-30: OT keeps them); `adr` says which
    member = bool(s and eodhd_type in ("Common Stock", "Common Stock (list)") and not index)
    return {"code": code, "eodhd_listing": listing, "eodhd_type": eodhd_type,
            "reused_symbol": reused, "adr": int(adr), "index_option": int(index),
            "member": int(member)}


def symbol_index(rows: list[dict]) -> dict:
    idx = {}
    for s in rows:
        idx.setdefault(s["Code"], s)
        idx.setdefault(norm(s["Code"]), s)
    return idx


# ---- steps ------------------------------------------------------------------

def _get(url: str, params: dict | None = None, tries: int = 4) -> requests.Response:
    for i in range(tries):
        try:
            r = eodhd_share.get(url, params=params, headers={"User-Agent": UA}, timeout=120)
            if r.status_code == 200 and b"Temporarily Offline" not in r.content[:2000]:
                return r
            err = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            err = type(e).__name__
        log.warning("%s: %s (try %d)", _redact_token(url), err, i + 1)
        time.sleep(20 * (i + 1))
    raise RuntimeError(f"{_redact_token(url)}: gave up")


def step_lists(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    cutoff = LAST_REBALANCE.strftime("%Y%m%d")
    for source, (url, since) in SOURCES.items():
        r = _get(CDX, {"url": url, "from": since, "to": cutoff, "filter": "statuscode:200",
                       "collapse": "timestamp:8", "fl": "timestamp,original"})
        caps = [ln.split() for ln in r.text.splitlines() if ln.strip()]
        log.info("%s: %d captures", source, len(caps))
        for ts, original in caps:
            if ts[:8] > cutoff or db.execute("SELECT 1 FROM wb_captures WHERE source = ? "
                                             "AND ts = ?", (source, ts)).fetchone():
                continue
            body = _get(WAYBACK.format(ts=ts, url=original)).content
            as_of, rows = parse_capture(source, body)
            err = None if len(rows) >= MIN_LIST_ROWS else f"only {len(rows)} tickers"
            db.execute("INSERT INTO wb_captures VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (source, ts, original, body,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        len(rows), as_of, err))
            db.executemany("INSERT INTO wb_rows VALUES (?, ?, ?, ?)",
                           ((source, ts, t, n) for t, n in rows.items()))
            if source == "occ_csv":
                eff = parse_occ_weeklys(body.decode("utf-8", errors="replace"))[2]
                db.executemany("INSERT INTO wb_effective VALUES (?, ?, ?, ?)",
                               ((source, ts, t, e) for t, e in eff.items()))
            db.commit()
            log.info("  %s %s: %d tickers%s", source, ts, len(rows), f" ({err})" if err else "")
            time.sleep(2)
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


def rebalance_dates(qgmi: sqlite3.Connection) -> list[str]:
    return [d for (d,) in qgmi.execute("SELECT DISTINCT date FROM qgmi_picks ORDER BY 1")]


def cap_age(chosen: dict, reb: str, max_age: int = MAX_LIST_AGE_DAYS) -> dict:
    """The families' lists in force that count: those at most max_age days
    old, or the freshest one if none is."""
    ages = {f: (date.fromisoformat(reb) - date.fromisoformat(v[0])).days
            for f, v in chosen.items()}
    keep = {f: v for f, v in chosen.items() if ages[f] <= max_age}
    if not keep and chosen:
        f = min(ages, key=ages.get)
        keep = {f: chosen[f]}
    return keep


def lists_in_force(db: sqlite3.Connection, rebalances: list[str]) -> dict:
    lists = [(list_date(ts, as_of), src, ts) for src, ts, as_of in db.execute(
        "SELECT source, ts, as_of FROM wb_captures WHERE error IS NULL")]
    return {reb: cap_age(fams, reb) for reb, fams in choose_lists(lists, rebalances).items()}


def effective_before(effective: list[tuple[str, str, str]], reb: str) -> dict:
    """{ticker: (effective, capture_ts)}: tickers an OCC list captured after
    `reb` shows with weekly options effective (continuously) since before
    it. effective = [(ticker, effective date, capture ts)], captures all
    before the hold-out. The earliest such capture is kept."""
    out: dict[str, tuple[str, str]] = {}
    for t, e, ts in sorted(effective, key=lambda x: x[2]):
        cap = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
        if e and e < reb < cap and t not in out:
            out[t] = (e, ts)
    return out


def replica_rows(db: sqlite3.Connection, rebalances: list[str], occ_names: dict) -> list[dict]:
    """One row per (rebalance, ticker on any list in force): the union of
    each family's list in force."""
    chosen = lists_in_force(db, rebalances)
    current, delisted = ({}, {})
    for listing, body in db.execute("SELECT listing, body FROM eodhd_lists"):
        idx = symbol_index(json.loads(body))
        current, delisted = (idx, delisted) if listing == "current" else (current, idx)
    # A ticker's names on every archived list: an ADR on one list is an ADR
    # on all (the 2018-2020 page names them plainly, "Alibaba Group Holding
    # Ltd"; later lists "SPONS ADR"), and an index on one is an index on all
    # (SPX is just "SPX" on one list).
    all_names: dict[str, set] = {}
    for t, n in db.execute("SELECT DISTINCT ticker, name FROM wb_rows"):
        if n:
            all_names.setdefault(norm(t), set()).add(n)
    # names from an earlier archive (the hold-out's work db holds only later
    # captures, on which an index option can be listed by its symbol alone)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'prior_names'").fetchone():
        for t, n in db.execute("SELECT ticker, name FROM prior_names"):
            all_names.setdefault(norm(t), set()).add(n)
    effective = db.execute("SELECT e.ticker, e.effective, e.ts FROM wb_effective e JOIN "
                           "wb_captures c USING (source, ts) WHERE c.error IS NULL").fetchall()
    occ_name = dict(db.execute("SELECT ticker, name FROM wb_rows WHERE source = 'occ_csv'"))
    out = []
    for reb in rebalances:
        on: dict[str, dict] = {}   # ticker -> {family: (list_date, name)}
        eff = {}
        for fam in FAMILY_ORDER:
            if fam not in chosen[reb]:
                continue
            ld, src, ts = chosen[reb][fam]
            for t, name in db.execute("SELECT ticker, name FROM wb_rows WHERE source = ? "
                                      "AND ts = ?", (src, ts)):
                # keyed by the normalized symbol: BRK/B, BRK.B and BRKB are one
                on.setdefault(norm(t), {})[fam] = (ld, name, ts, t)
            if fam == "occ":
                eff = dict(db.execute("SELECT ticker, effective FROM wb_effective "
                                      "WHERE source = ? AND ts = ?", (src, ts)).fetchall())
        for fams in on.values():
            first = next(f for f in FAMILY_ORDER if f in fams)
            name, t = fams[first][1], fams[first][3]
            newest = max(v[0] for v in fams.values())
            out.append({"date": reb, "ticker": t, "list_name": name,
                        "lists": ",".join(f for f in FAMILY_ORDER if f in fams),
                        "list_captures": ",".join(f"{f}:{fams[f][2]}" for f in FAMILY_ORDER
                                                  if f in fams),
                        "list_date": newest,
                        "list_age_days": (date.fromisoformat(reb)
                                          - date.fromisoformat(newest)).days,
                        "occ_effective": eff.get(t), "via_effective": 0,
                        **classify(t, name, current, delisted, sorted(all_names.get(norm(t), ())),
                                   any(INDEX_RE.search(n) for n in all_names.get(norm(t), ())),
                                   occ_names.get(norm(t)))})
        # Stocks on no list that counts, but which a later OCC list (before
        # the hold-out) shows with weeklies since before the date (Ian,
        # 2026-11-30): they stand in for the archive's gaps. Flagged.
        for t, (e, ts) in effective_before(effective, reb).items():
            if norm(t) in on:
                continue
            name = occ_name.get(t)
            out.append({"date": reb, "ticker": t, "list_name": name, "lists": "occ_effective",
                        "list_captures": f"occ:{ts}", "list_date": e,
                        "list_age_days": (date.fromisoformat(reb) - date.fromisoformat(e)).days,
                        "occ_effective": e, "via_effective": 1,
                        **classify(t, name, current, delisted, sorted(all_names.get(norm(t), ())),
                                   any(INDEX_RE.search(n) for n in all_names.get(norm(t), ())),
                                   occ_names.get(norm(t)))})
    return out


def occ_names_now(optionable_db: Path | None) -> dict:
    if not optionable_db:
        return {}
    con = sqlite3.connect(f"file:{optionable_db}?mode=ro", uri=True)
    rows = con.execute("SELECT symbol, occ_name FROM us_symbols WHERE capture_date = "
                       "(SELECT MAX(capture_date) FROM us_symbols) AND occ_name IS NOT NULL")
    names = {norm(s): n for s, n in rows}
    con.close()
    return names


def step_bars(db_path: Path, qgmi_path: Path, ref_path: Path,
              optionable_db: Path | None) -> None:
    qgmi = sqlite3.connect(f"file:{qgmi_path}?mode=ro", uri=True)
    have = {c for (c,) in qgmi.execute("SELECT code FROM fetch_status")}
    rebs = rebalance_dates(qgmi)
    qgmi.close()
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    token = os.environ["EODHD_API_TOKEN"]
    with Database(db_path) as db:
        db.conn.execute(_DDL_STATUS)
        db.conn.execute("ATTACH DATABASE ? AS ref", (f"file:{ref_path}?mode=ro",))
        db.conn.execute("DROP TABLE IF EXISTS main.ticker_aliases")
        db.conn.execute(db.conn.execute("SELECT sql FROM ref.sqlite_master "
                                        "WHERE name = 'ticker_aliases'").fetchone()[0])
        db.conn.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
        db.conn.commit()
        db.conn.execute("DETACH DATABASE ref")
        first: dict[str, tuple[str, str]] = {}
        for r in replica_rows(db.conn, rebs, occ_names_now(optionable_db)):
            if r["member"] and r["code"] not in have and r["code"] not in first:
                first[r["code"]] = (r["ticker"], r["date"])
        todo = [(c, t, d) for c, (t, d) in sorted(first.items()) if not db.conn.execute(
            "SELECT 1 FROM fetch_status WHERE code = ?", (c,)).fetchone()]  # errors aren't retried
        log.info("%d new codes, %d to fetch", len(first), len(todo))
        for code, ticker, d in todo:
            start = date.fromisoformat(d) - timedelta(days=LOOKBACK_DAYS)
            try:
                pdf = _fetch_daily_resolved(db, code, token, start, BARS_THROUGH)
                pandas2sqlite(pdf, db.conn, "daily")
                record(db, ticker, code, start, BARS_THROUGH, "ok", pdf=pdf)
            except Exception as e:  # recorded; the extract lists it as a gap
                log.warning("%s: %s: %s", code, type(e).__name__, e)
                record(db, ticker, code, start, BARS_THROUGH, "error",
                       error=_redact_token(f"{type(e).__name__}: {e}")[:500])
            time.sleep(0.05)


def ig_rows(ref_path: Path, pairs: dict[str, list[str]]) -> list[tuple]:
    """IG rows for {rebalance: [codes]}: as build_qgmi_extract.py step 7,
    the latest snapshot IG generated on or before the rebalance, resolved
    through ticker_aliases."""
    ig = sqlite3.connect(":memory:")
    ig.execute("ATTACH DATABASE ? AS ref", (f"file:{ref_path}?mode=ro",))
    snaps = ig.execute("SELECT download_date, source_modified FROM ref.ig_margins "
                       "GROUP BY download_date ORDER BY source_modified, download_date").fetchall()
    choice = {}
    for reb in pairs:
        before = [s for s in snaps if s[1] <= reb]
        if before:
            choice[reb] = before[-1]
    for name in ("ig_margins", "ticker_aliases"):
        ig.execute(ig.execute("SELECT sql FROM ref.sqlite_master WHERE name = ?", (name,)
                              ).fetchone()[0].replace("IF NOT EXISTS ", ""))
    ig.execute("INSERT INTO main.ticker_aliases SELECT * FROM ref.ticker_aliases")
    for dl in sorted({s[0] for s in choice.values()}):
        ig.execute("INSERT INTO main.ig_margins SELECT * FROM ref.ig_margins "
                   "WHERE download_date = ?", (dl,))
    ig.commit()
    ig.execute("DETACH DATABASE ref")
    create_resolved_view(ig)
    ig.execute("CREATE TEMP TABLE resolved AS SELECT * FROM ig_margins_resolved")
    ig.execute("CREATE INDEX temp.resolved_ix ON resolved (download_date, code)")
    cols = [c for c in IG_COLUMNS if c != "code"]
    out = []
    for reb, (dl, modified) in choice.items():
        age = (date.fromisoformat(reb) - date.fromisoformat(modified)).days
        for code in pairs[reb]:
            row = ig.execute("SELECT code, ig_code, renamed_on, " + ", ".join(cols)
                             + " FROM resolved WHERE download_date = ? AND code = ?",
                             (dl, code)).fetchone()
            if row:
                out.append((reb, row[0], row[1], row[2], age, *row[3:]))
    ig.close()
    return out


def step_build(args) -> None:
    sources = {**source_info("otreplica_db", args.db, args.otreplica_db_origin),
               **source_info("qgmi_extract", args.qgmi_extract, args.qgmi_extract_origin),
               **source_info("refdata_db", args.refdata_db, args.refdata_db_origin),
               **source_info("optionable_db", args.optionable_db, args.optionable_db_origin)}
    if args.out.exists():
        raise SystemExit(f"{args.out} exists; remove it first")
    src = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    out = sqlite3.connect(args.out)
    out.execute("ATTACH DATABASE ? AS q", (f"file:{args.qgmi_extract}?mode=ro",))
    rebs = [d for (d,) in out.execute("SELECT DISTINCT date FROM q.qgmi_picks ORDER BY 1")]
    through = BARS_THROUGH.isoformat()

    # ot_replica
    rows = replica_rows(src, rebs, occ_names_now(args.optionable_db))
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
                    ":reused_symbol, :adr, "
                    ":index_option)", rows)
    dup = out.execute("SELECT date, code, COUNT(*) FROM ot_replica WHERE member = 1 "
                      "GROUP BY date, code HAVING COUNT(*) > 1").fetchall()
    if dup:
        raise SystemExit(f"a code twice on one date: {dup[:5]}")

    # the lists used, one row each
    # the lists in force on each date (one per family), and each list used
    out.execute("CREATE TABLE lists_in_force (date TEXT NOT NULL, family TEXT NOT NULL, "
                "list_source TEXT NOT NULL, list_capture TEXT NOT NULL, list_date TEXT NOT NULL, "
                "age_days INTEGER NOT NULL, PRIMARY KEY (date, family))")
    used = set()
    for reb, fams in lists_in_force(src, rebs).items():
        for fam, (ld, s_, ts) in fams.items():
            used.add((s_, ts))
            out.execute("INSERT INTO lists_in_force VALUES (?, ?, ?, ?, ?, ?)",
                        (reb, fam, s_, ts, ld,
                         (date.fromisoformat(reb) - date.fromisoformat(ld)).days))
    out.execute("CREATE TABLE replica_lists (list_source TEXT, list_capture TEXT, "
                "url TEXT, list_date TEXT, as_of TEXT, n_tickers INTEGER, "
                "PRIMARY KEY (list_source, list_capture))")
    for s, ts in sorted(used):
        url, as_of, n = src.execute("SELECT url, as_of, n_rows FROM wb_captures "
                                    "WHERE source = ? AND ts = ?", (s, ts)).fetchone()
        out.execute("INSERT INTO replica_lists VALUES (?, ?, ?, ?, ?, ?)",
                    (s, ts, f"https://web.archive.org/web/{ts}/{url}", list_date(ts, as_of),
                     as_of, n))

    # daily / fetch_status for codes not in qgmi's extract
    out.execute("ATTACH DATABASE ? AS o", (f"file:{args.db}?mode=ro",))
    for name in ("daily", "fetch_status"):
        out.execute(out.execute("SELECT sql FROM o.sqlite_master WHERE name = ?",
                                (name,)).fetchone()[0])
    out.execute("INSERT INTO main.fetch_status SELECT * FROM o.fetch_status f WHERE "
                "f.code IN (SELECT code FROM ot_replica WHERE member = 1) "
                "AND f.code NOT IN (SELECT code FROM q.fetch_status)")
    out.execute("INSERT INTO main.daily SELECT d.* FROM o.daily d JOIN main.fetch_status f "
                "ON f.code = d.code WHERE d.date <= ?", (through,))
    out.execute("CREATE INDEX daily_date ON daily (date, code)")
    out.commit()

    # bar_gaps and IG for every replica member on every date
    status = {c: (s, f, la) for db_ in ("q", "main") for c, s, f, la in out.execute(
        f"SELECT code, status, first_date, last_date FROM {db_}.fetch_status")}

    def bar(code, d):
        return (out.execute("SELECT vo, cl, hi, lo FROM main.daily WHERE code = ? AND date = ?",
                            (code, d)).fetchone()
                or out.execute("SELECT vo, cl, hi, lo FROM q.daily WHERE code = ? AND date = ?",
                               (code, d)).fetchone())

    def in_sample(d: str) -> str:
        # qgmi's own fetch_status runs to its fetch date (2026); a date after
        # the cut-off would reveal hold-out-period events (qgmi's rule)
        return d if d <= through else "after the in-sample period"

    out.execute("CREATE TABLE bar_gaps (rebalance_date TEXT NOT NULL, code TEXT NOT NULL, "
                "ticker TEXT, reason TEXT NOT NULL, detail TEXT, "
                "PRIMARY KEY (rebalance_date, code))")
    members: dict[str, list[str]] = {}
    for d, code, ticker in out.execute("SELECT date, code, ticker FROM ot_replica "
                                       "WHERE member = 1 ORDER BY date, code").fetchall():
        members.setdefault(d, []).append(code)
        b = bar(code, d)
        reason = classify_bar(d, b[:2] if b else None, status.get(code))
        if reason:
            st = status.get(code)
            out.execute("INSERT INTO bar_gaps VALUES (?, ?, ?, ?, ?)",
                        (d, code, ticker, reason,
                         f"bars {in_sample(st[1])}..{in_sample(st[2])}"
                         if st and st[1] else None))
    cols = [c for c in IG_COLUMNS if c != "code"]
    out.execute("CREATE TABLE ig_margins (rebalance_date TEXT NOT NULL, code TEXT NOT NULL, "
                "ig_code TEXT, renamed_on TEXT, age_days INTEGER, " + ", ".join(cols)
                + ", PRIMARY KEY (rebalance_date, code))")
    out.executemany(f"INSERT INTO ig_margins VALUES ({', '.join('?' * (len(cols) + 5))})",
                    ig_rows(args.refdata_db, members))
    out.commit()

    # overlap with Optionable Tickers (has_weeklies = 1), raw and after $50m
    def notional_ok(code, d):
        b = bar(code, d)
        return bool(b and b[0] and (b[1] + b[2] + b[3]) / 3 * b[0] >= NOTIONAL_MIN)

    out.execute("CREATE TABLE overlap (date TEXT PRIMARY KEY, list_age_days INTEGER, "
                "ot INTEGER, replica INTEGER, both_ INTEGER, jaccard REAL, "
                "ot_50m INTEGER, replica_50m INTEGER, both_50m INTEGER, jaccard_50m REAL)")
    for d in rebs:
        ot = {c for (c,) in out.execute("SELECT code FROM q.optionable WHERE date = ? "
                                        "AND has_weeklies = 1", (d,))}
        rep = set(members.get(d, []))
        ot50 = {c for c in ot if notional_ok(c, d)}
        rep50 = {c for c in rep if notional_ok(c, d)}
        # the freshest list in force that day, of any family
        age = out.execute("SELECT MIN(age_days) FROM lists_in_force WHERE date = ?",
                          (d,)).fetchone()[0]

        def jac(a, b):
            return round(len(a & b) / len(a | b), 4) if a | b else None
        out.execute("INSERT INTO overlap VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (d, age, len(ot), len(rep), len(ot & rep), jac(ot, rep),
                     len(ot50), len(rep50), len(ot50 & rep50), jac(ot50, rep50)))
    out.commit()

    # hard checks
    dates = [d for (d,) in out.execute("SELECT DISTINCT date FROM ot_replica ORDER BY 1")]
    late = out.execute("SELECT MAX(date) FROM daily").fetchone()[0]
    problems = []
    if dates != rebs or len(dates) != 70:
        problems.append(f"ot_replica dates {len(dates)} != the 70 rebalances")
    if dates and dates[-1] > LAST_REBALANCE.isoformat():
        problems.append(f"ot_replica row after {LAST_REBALANCE}")
    if late and late > through:
        problems.append(f"bar after {through}: {late}")
    late_list = out.execute("SELECT MAX(list_date) FROM ot_replica").fetchone()[0]
    if late_list >= LAST_REBALANCE.isoformat():
        problems.append(f"a list dated {late_list}")
    if out.execute("SELECT COUNT(*) FROM lists_in_force WHERE list_date >= date"
                   ).fetchone()[0]:
        problems.append("a list not strictly before its rebalance")
    uncovered = []
    for d, codes in members.items():
        for c in codes:
            if not out.execute("SELECT 1 FROM bar_gaps WHERE rebalance_date = ? AND code = ?",
                               (d, c)).fetchone() and not bar(c, d):
                uncovered.append((d, c))
    if uncovered:
        problems.append(f"members with no bar and no bar_gaps row: {uncovered[:5]}")
    if problems:
        raise SystemExit("; ".join(problems))

    out.execute("CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT)")
    info = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "eodhd2_commit": git_commit(),
        **sources,
        "rebalances": f"{rebs[0]}..{rebs[-1]} ({len(rebs)})",
        "bars_through": through,
        "notional_min": str(NOTIONAL_MIN),
        "rule": "on any weeklys list in force (Cboe, OCC, NYSE Arca, NYSE American: each "
                "family's newest archived list dated before the rebalance, counted while at "
                f"most {MAX_LIST_AGE_DAYS} days old, the freshest always), or with weeklies "
                "since before the rebalance by a later OCC list's effective date "
                "(via_effective = 1); EODHD type Common Stock, not an index option; ADRs kept",
    }
    out.executemany("INSERT INTO extract_info VALUES (?, ?)", info.items())
    out.commit()
    out.execute("DETACH DATABASE q")
    out.execute("DETACH DATABASE o")
    out.execute("VACUUM")
    out.close()
    args.out.chmod(0o444)
    log.info("wrote %s", args.out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["lists", "bars", "build"])
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--qgmi-extract", type=Path)
    ap.add_argument("--refdata-db", type=Path)
    ap.add_argument("--optionable-db", type=Path)
    ap.add_argument("--out", type=Path)
    for name in ("otreplica-db", "qgmi-extract", "refdata-db", "optionable-db"):
        add_origin_arg(ap, name)
    args = ap.parse_args()
    if args.step == "lists":
        con = sqlite3.connect(args.db)
        step_lists(con)
        con.close()
    elif args.step == "bars":
        step_bars(args.db, args.qgmi_extract, args.refdata_db, args.optionable_db)
    else:
        step_build(args)


if __name__ == "__main__":
    main()
