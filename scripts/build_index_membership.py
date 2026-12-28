"""Point-in-time S&P 500 and Nasdaq-100 membership, rebuilt from Wikipedia
(Ian, 2026-12-28: for the sf1 project, until a paid source is chosen).
See doc/INDEX_MEMBERSHIP.md.

Method: start from each index's current members (Wikipedia's "List of S&P
500 companies" / "List of NASDAQ-100 companies") and replay the dated change
tables ("Historical components of the S&P 500" / "... Nasdaq-100") backwards:
an addition on date d starts that member's span at d, a removal on d ends the
removed member's span at d (exclusive). Members are matched by Wikipedia
article (redirects resolved), not by ticker, so renames (FB -> META) and
reused tickers (AGN) are followed. Share classes of one company (GOOG/GOOGL)
are separate members, told apart by ticker.

Steps, into a work db (default ~/data/index_membership.db):
  fetch   the four pages' current revisions, and the list pages' revisions at
          SNAPSHOT_DATES (for the check), with revision ids; resolves every
          linked article title through Wikipedia's redirects.
  build   replays the changes, writes `spans`, `events`, `problems`,
          `counts`, `snapshot_check` and `extract_info` into --out.

Usage: build_index_membership.py fetch|build [--work PATH] [--out PATH]
"""

import argparse
import datetime as dt
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict

import requests

API = "https://en.wikipedia.org/w/api.php"
UA = "eodhd2-index-history/1.0 (research script; python-requests)"
PAGES = {
    ("spx", "current"): "List of S&P 500 companies",
    ("spx", "changes"): "Historical components of the S&P 500",
    ("ndx", "current"): "List of NASDAQ-100 companies",
    ("ndx", "changes"): "Historical components of the Nasdaq-100",
}
# Old revisions of the list page, to check the rebuild against. The Nasdaq-100
# has none: its list page was a redirect until 2024, and the Nasdaq-100 article
# never carried a member list.
SNAPSHOT_DATES = {
    "spx": [
        "2009-01-01",
        "2010-01-01",
        "2011-01-01",
        "2012-01-01",
        "2015-01-01",
        "2018-01-01",
        "2021-01-01",
        "2024-01-01",
        "2026-01-01",
    ],
    "ndx": [],
}
DEFAULT_WORK = os.path.expanduser("~/data/index_membership.db")
# Judged from the build of 2026-12-28 (doc/INDEX_MEMBERSHIP.md); re-judge when rebuilt.
COVERAGE = [
    (
        "spx",
        "1976-07-01",
        "2011-01-01",
        "list-page revisions of 2011-01 to 2026-01 match the rebuild within 1 company once "
        "renames are allowed for; 2010-01 differs by about 13, 2009-01 by more; the change "
        "table has few rows before 2007",
    ),
    (
        "ndx",
        "2007-01-01",
        "2007-01-01",
        "change table complete-looking from 2007 (7-21 changes a year); no old member list "
        "exists on Wikipedia to check against; member counts stay 100-107 (several share "
        "classes from 2014-12)",
    ),
]
# Additions whose member now trades under another ticker and has another
# Wikipedia article (or shares one with another share class), so neither
# ticker nor article finds it: (index, date, ticker added) -> ticker today.
RENAMED = {
    ("spx", "2016-04-08", "UA.C"): "UA",  # Under Armour Class C, ticker UA since 2016-12
    ("spx", "2015-09-18", "FOX"): "TFCF",  # 21st Century Fox class B; ticker TFCF from 2019-03-19
    ("spx", "2009-11-03", "PCLN"): "BKNG",  # Priceline -> Booking Holdings (2018)
    ("spx", "2008-09-16", "HRS"): "LHX",  # Harris -> L3Harris (2019)
    ("ndx", "2012-07-23", "KFT"): "MDLZ",  # Kraft Foods Inc -> Mondelez (2012-10)
    ("ndx", "2009-10-29", "PCLN"): "BKNG",
    # old News Corp A -> 21st Century Fox A (FOXA, 2013) -> Fox Corp A (2019): one line here,
    # as Wikipedia's table has no 2019 swap of 21st Century Fox for Fox Corp
    ("ndx", "2009-01-20", "NWSA"): "FOXA",
}


# ---------------------------------------------------------------- fetch


def api(**params):
    params.update(format="json", formatversion=2)
    for attempt in range(5):
        r = requests.get(API, params=params, headers={"User-Agent": UA}, timeout=60)
        if r.status_code == 200:
            time.sleep(3)
            return r.json()
        wait = int(r.headers.get("Retry-After", 0) or 0) or 30 * (attempt + 1)
        print(f"HTTP {r.status_code}; waiting {wait}s", flush=True)
        time.sleep(wait)
    r.raise_for_status()


def revision(title, before=None):
    """(revid, timestamp, wikitext) of the current revision, or the last one before `before`."""
    p = dict(
        action="query",
        prop="revisions",
        titles=title,
        rvprop="ids|timestamp|content",
        rvslots="main",
        rvlimit=1,
    )
    if before:
        p.update(rvstart=before + "T00:00:00Z", rvdir="older")
    page = api(**p)["query"]["pages"][0]
    rev = page["revisions"][0]
    return rev["revid"], rev["timestamp"], rev["slots"]["main"]["content"]


def resolve_titles(titles):
    """{linked title: canonical article title}, following normalisation and redirects."""
    out = {}
    titles = sorted(set(titles))
    for i in range(0, len(titles), 50):
        batch = titles[i : i + 50]
        q = api(action="query", titles="|".join(batch), redirects=1)["query"]
        norm = {n["from"]: n["to"] for n in q.get("normalized", [])}
        redir = {r["from"]: r["to"] for r in q.get("redirects", [])}
        for t in batch:
            u = norm.get(t, t)
            out[t] = redir.get(u, u)
    return out


def cmd_fetch(work):
    con = sqlite3.connect(work)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS pages (idx TEXT, kind TEXT, title TEXT, asked_before TEXT,
            revid INTEGER, rev_timestamp TEXT, fetched_utc TEXT, wikitext TEXT,
            PRIMARY KEY (idx, kind, asked_before));
        CREATE TABLE IF NOT EXISTS titles (linked TEXT PRIMARY KEY, canonical TEXT,
            fetched_utc TEXT);
    """)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    links = set()
    jobs = [(k, None) for k in PAGES] + [
        ((i, "current"), d) for i in ("spx", "ndx") for d in SNAPSHOT_DATES[i]
    ]
    for (idx, kind), before in jobs:
        have = con.execute(
            "SELECT wikitext FROM pages WHERE idx=? AND kind=? AND asked_before=?",
            (idx, kind, before or ""),
        ).fetchone()
        if have:  # resumable: a page already fetched is kept
            links |= set(link_title(m) for m in re.findall(r"\[\[([^\]]+)\]\]", have[0]))
            continue
        revid, ts, text = revision(PAGES[(idx, kind)], before)
        con.execute(
            "INSERT OR REPLACE INTO pages VALUES (?,?,?,?,?,?,?,?)",
            (idx, kind, PAGES[(idx, kind)], before or "", revid, ts, now, text),
        )
        links |= set(link_title(m) for m in re.findall(r"\[\[([^\]]+)\]\]", text))
        print(f"{idx} {kind} {before or 'current'}: revision {revid} ({ts})")
    con.commit()
    resolved = resolve_titles(t for t in links if t)
    con.executemany(
        "INSERT OR REPLACE INTO titles VALUES (?,?,?)", [(k, v, now) for k, v in resolved.items()]
    )
    con.commit()
    print(f"{len(resolved)} linked titles resolved")


# ---------------------------------------------------------------- parse


def link_title(inner):
    return inner.split("|")[0].split("#")[0].strip().replace("_", " ")


def clean_ticker(s):
    s = re.sub(r"<ref.*?(</ref>|/>)", "", s, flags=re.S)
    s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
    m = re.search(r"\{\{[^|}]*\|([^}|]+)\}\}", s)
    if m:
        s = m.group(1)
    s = re.sub(r"<[^>]+>|\[\[|\]\]|\'\'+", "", s)
    return s.strip().upper()


def first_link(s):
    m = re.search(r"\[\[([^\]]+)\]\]", s)
    return link_title(m.group(1)) if m else None


def label(s):
    s = re.sub(r"<ref.*?(</ref>|/>)", "", s, flags=re.S)
    s = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", s)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s)).strip()


def cells_of(row):
    out = []
    for line in row.split("\n"):
        if line.startswith("!"):
            return None
        if line.startswith("|") and not line.startswith(("|}", "|-")):
            body = line[2:] if line.startswith("||") else line[1:]
            out += [c.strip() for c in body.split("||")]
        elif out and line.strip():
            out[-1] += "\n" + line
    return out


def table_rows(text, table_id=None):
    start = (
        re.search(r'\{\|\s*class="wikitable', text).start()
        if table_id is None
        else text.index(f'id="{table_id}"')
    )
    start = text.rindex("{|", 0, start + 1) if table_id else start
    tab = text[start : text.index("\n|}", start)]
    return [c for c in (cells_of(r) for r in tab.split("\n|-")[1:]) if c]


def parse_date(s):
    s = label(s)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d", "%d %B %Y", "%B %d %Y"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unparsed date {s!r}")


def current_members(idx, text):
    """[(ticker, linked title, name)] from a list page's constituents table."""
    out = []
    if idx == "spx":
        rows = table_rows(text, "constituents") if 'id="constituents"' in text else table_rows(text)
        for c in rows:
            out.append((clean_ticker(c[0]), first_link(c[1]), label(c[1])))
    else:
        tab = text[text.index("! Ticker") :]
        tab = tab[: tab.index("\n|}")]
        for c in (cells_of(r) for r in tab.split("\n|-")[1:]):
            if c:
                out.append((clean_ticker(c[0]), first_link(c[1]), label(c[1])))
    return [m for m in out if m[0]]


def change_rows(text):
    """[(date, added ticker, added title, added name,
    removed ticker, removed title, removed name, reason)]."""
    out = []
    for c in table_rows(text, "changes"):
        c = c + [""] * (6 - len(c))
        out.append(
            (
                parse_date(c[0]),
                clean_ticker(c[1]),
                first_link(c[2]),
                label(c[2]),
                clean_ticker(c[3]),
                first_link(c[4]),
                label(c[4]),
                label(c[5]),
            )
        )
    return out


# ---------------------------------------------------------------- build


def replay(idx, members, changes, canon):
    """Backwards replay. Returns spans, problems, counts."""

    def cz(title):
        return canon.get(title, title) if title else None

    live = []  # open members: dict(ticker, title, name, end, end_basis)
    spans, problems, counts = [], [], []
    for tk, title, name in members:
        live.append(
            dict(ticker=tk, title=cz(title), name=name, end=None, end_basis="current member")
        )
    bydate = defaultdict(list)
    for ch in changes:
        bydate[ch[0]].append(ch)
    for d in sorted(bydate, reverse=True):
        for _, a, at, an, r, rt, rn, why in bydate[d]:
            if a:
                at_c = cz(at)
                hit = [m for m in live if m["ticker"] == a and (at_c is None or m["title"] == at_c)]
                how = "ticker and article"
                if (idx, str(d), a) in RENAMED:
                    hit = [m for m in live if m["ticker"] == RENAMED[(idx, str(d), a)]]
                    how = "hand-checked rename to " + RENAMED[(idx, str(d), a)]
                if not hit:
                    hit = [m for m in live if m["ticker"] == a]
                    how = "ticker only (article differs)"
                if not hit:
                    hit = [m for m in live if at_c and m["title"] == at_c]
                    how = "article (renamed since)"
                if len(hit) == 1:
                    m = hit[0]
                    live.remove(m)
                    spans.append(dict(m, start=d, start_basis="added", added_as=a, added_name=an))
                    if how != "ticker and article":
                        problems.append(
                            (idx, str(d), "add matched by " + how, a, an, m["ticker"], m["name"])
                        )
                else:
                    problems.append(
                        (
                            idx,
                            str(d),
                            "add with no member to start"
                            if not hit
                            else f"add matches {len(hit)} members",
                            a,
                            an,
                            None,
                            None,
                        )
                    )
            if r:
                rt_c = cz(rt)
                clash = [m for m in live if m["ticker"] == r]
                if clash:
                    problems.append(
                        (
                            idx,
                            str(d),
                            "removed ticker already held by a member",
                            r,
                            rn,
                            clash[0]["ticker"],
                            clash[0]["name"],
                        )
                    )
                live.append(dict(ticker=r, title=rt_c, name=rn, end=d, end_basis="removed"))
        counts.append((idx, str(d), len(live)))
    first = min(bydate)
    for m in live:
        spans.append(
            dict(
                m,
                start=None,
                start_basis=f"member before {first} (table starts)",
                added_as=None,
                added_name=None,
            )
        )
    return spans, problems, counts


def cmd_build(work, out):
    w = sqlite3.connect(work)
    canon = dict(w.execute("SELECT linked, canonical FROM titles"))
    page = {
        (i, k, b): (rid, ts, txt)
        for i, k, b, rid, ts, txt in w.execute(
            "SELECT idx, kind, asked_before, revid, rev_timestamp, wikitext FROM pages"
        )
    }
    if os.path.exists(out):
        os.remove(out)
    o = sqlite3.connect(out)
    o.executescript("""
        CREATE TABLE spans (idx TEXT, member_id INTEGER, ticker_now TEXT, name_now TEXT,
            article TEXT,
            start_date TEXT, end_date TEXT, start_basis TEXT, end_basis TEXT,
            added_as TEXT, added_name TEXT, removed_as TEXT, removed_name TEXT);
        CREATE TABLE events (idx TEXT, date TEXT, added TEXT, added_name TEXT, added_article TEXT,
            removed TEXT, removed_name TEXT, removed_article TEXT, reason TEXT);
        CREATE TABLE problems (idx TEXT, date TEXT, problem TEXT, ticker TEXT, name TEXT,
            matched_ticker TEXT, matched_name TEXT);
        CREATE TABLE counts (idx TEXT, date TEXT, members_before TEXT);
        CREATE TABLE snapshot_check (idx TEXT, snapshot_date TEXT, revid INTEGER,
            rev_timestamp TEXT, wiki_members INTEGER, rebuilt_members INTEGER, in_both INTEGER,
            only_wiki TEXT, only_rebuilt TEXT);
        CREATE TABLE extract_info (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE coverage (idx TEXT PRIMARY KEY, table_starts TEXT, reliable_from TEXT,
            basis TEXT);
    """)
    o.executemany("INSERT INTO coverage VALUES (?,?,?,?)", COVERAGE)
    info = {
        "built_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "eodhd2_commit": subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        ).stdout.strip(),
        "method": "current members replayed backwards through the dated change table; matched by "
        "Wikipedia article (redirects resolved); end_date exclusive",
    }
    for idx in ("spx", "ndx"):
        rid_c, ts_c, cur_txt = page[(idx, "current", "")]
        rid_h, ts_h, ch_txt = page[(idx, "changes", "")]
        info[f"{idx}_current_page"] = f"{PAGES[(idx, 'current')]} rev {rid_c} ({ts_c})"
        info[f"{idx}_changes_page"] = f"{PAGES[(idx, 'changes')]} rev {rid_h} ({ts_h})"
        members = current_members(idx, cur_txt)
        changes = change_rows(ch_txt)
        for ch in changes:
            o.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    idx,
                    str(ch[0]),
                    ch[1] or None,
                    ch[3] or None,
                    canon.get(ch[2], ch[2]),
                    ch[4] or None,
                    ch[6] or None,
                    canon.get(ch[5], ch[5]),
                    ch[7],
                ),
            )
        spans, problems, counts = replay(idx, members, changes, canon)
        # a member's current ticker/name: the open span's, else what it was removed as
        for i, s in enumerate(sorted(spans, key=lambda s: (s["ticker"], str(s["start"])))):
            s["member_id"] = i + 1
            s["ticker_now"] = s["ticker"]
            o.execute(
                "INSERT INTO spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    idx,
                    s["member_id"],
                    s["ticker"],
                    s["name"],
                    s["title"],
                    str(s["start"]) if s["start"] else None,
                    str(s["end"]) if s["end"] else None,
                    s["start_basis"],
                    s["end_basis"],
                    s["added_as"],
                    s["added_name"],
                    s["ticker"] if s["end"] else None,
                    s["name"] if s["end"] else None,
                ),
            )
        o.executemany("INSERT INTO problems VALUES (?,?,?,?,?,?,?)", problems)
        o.executemany("INSERT INTO counts VALUES (?,?,?)", counts)
        # check against old revisions of the list page
        for day in SNAPSHOT_DATES[idx]:
            rid, ts, txt = page[(idx, "current", day)]
            try:
                wiki = current_members(idx, txt)
            except (ValueError, IndexError):
                o.execute(
                    "INSERT INTO snapshot_check VALUES (?,?,?,?,?,?,?,?,?)",
                    (idx, day, rid, ts, None, None, None, "table not parsed", None),
                )
                continue
            when = dt.date.fromisoformat(ts[:10])
            live_then = [
                s
                for s in spans
                if (s["start"] is None or s["start"] <= when)
                and (s["end"] is None or s["end"] > when)
            ]
            used, only_w = set(), []
            for (
                tk,
                t,
                n,
            ) in wiki:  # a listed member matches a rebuilt one by article, else by ticker
                tc = canon.get(t, t)
                m = next(
                    (s for s in live_then if id(s) not in used and s["title"] == tc), None
                ) or next(
                    (
                        s
                        for s in live_then
                        if id(s) not in used and tk in (s["ticker"], s["added_as"])
                    ),
                    None,
                )
                if m:
                    used.add(id(m))
                else:
                    only_w.append(f"{tk} {n}")
            only_r = sorted(f"{s['ticker']} {s['name']}" for s in live_then if id(s) not in used)
            o.execute(
                "INSERT INTO snapshot_check VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    idx,
                    day,
                    rid,
                    ts,
                    len(wiki),
                    len(live_then),
                    len(used),
                    "; ".join(sorted(only_w)),
                    "; ".join(only_r),
                ),
            )
        print(
            f"{idx}: {len(members)} current, {len(changes)} changes, {len(spans)} spans, "
            f"{len(problems)} problems"
        )
    o.executemany("INSERT INTO extract_info VALUES (?,?)", info.items())
    o.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("step", choices=["fetch", "build"])
    ap.add_argument("--work", default=DEFAULT_WORK)
    ap.add_argument("--out", default=os.path.expanduser("~/data/index_membership_out.db"))
    a = ap.parse_args()
    cmd_fetch(a.work) if a.step == "fetch" else cmd_build(a.work, a.out)


if __name__ == "__main__":
    sys.exit(main())
