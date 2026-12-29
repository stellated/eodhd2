"""Share the EODHD key with copytrade: every eodhd2 call to eodhd.com goes
through get() here.

copytrade (mars) fetches qgmi's live data on the same key (100,000 calls a
UTC day, 1,200 requests a minute) and publishes what it needs daily to
eodhd_usage.json on OneDrive; the contract is copytrade's doc/EODHD_USAGE.md, "What
eodhd2's fetch code does" (Ian, 2026-12-08: an automated channel, so nobody
has to pass numbers on). The path follows DATA_ROOT (src/onedrive_paths.py);
under the new layout the old path is read if the new one fails, while
copytrade publishes to both after the 2027-01-02 move. Before each call, get():

1. reads the contract (once an hour; via rclone). Missing, unreadable or
   `updated` more than 2 days old -> the defaults: reserve 20,000, copytrade
   at 300 a minute, and no bulk fetching 18:00-21:00 New York on the first 3
   weekdays of each month. Logged.
2. waits while inside one of copytrade's windows, or within 15 minutes
   before one (logged once per wait). A fetch never starts, or carries on,
   inside one.
3. reads /api/user (free) every CHECK_EVERY calls and raises
   ReserveReached once the calls left today, less what the next
   CHECK_EVERY calls could cost, would fall below the reserve.
4. keeps eodhd2's own rate under 1,200 minus copytrade's per-minute cap
   (sliding 60 s, across threads).

The contract asks this only for fetches of more than a few hundred calls;
applying it to every call keeps it from depending on anyone judging the
size of a job. A small job costs one rclone read and one /api/user call.

Not for copytrade's own code, and not used by get_optionable.py (runs on
mars, 2 calls a day, moving to copytrade).
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

import onedrive_paths

log = logging.getLogger(__name__)


def contract_remotes() -> list[str]:
    """Where to read the contract, in order: under DATA_ROOT, then (new
    layout only) the old path, which copytrade also publishes to for a week
    after the move. Drop the fallback once copytrade stops (doc/ONEDRIVE_CUTOVER.md)."""
    first = onedrive_paths.path("eodhd_usage")
    old = onedrive_paths.under(onedrive_paths.OLD_ROOT, "eodhd_usage")
    return [first] if first == old else [first, old]

NY = ZoneInfo("America/New_York")
EODHD_HOST = "eodhd.com"
USER_URL = "https://eodhd.com/api/user"

MINUTE_LIMIT = 1200            # the key's requests a minute
CONTRACT_MAX_AGE = timedelta(days=2)
CONTRACT_REFRESH = timedelta(hours=1)
LEAD = timedelta(minutes=15)   # don't start this close before a window
CHECK_EVERY = 200              # calls between /api/user reads
WAIT_STEP = 60                 # seconds slept at a time while waiting out a window

DEFAULTS = {"reserve_calls_per_day": 20000, "max_calls_per_minute": 300}
DEFAULT_WINDOW = ("18:00", "21:00")   # New York, first 3 weekdays of each month


class ReserveReached(BaseException):
    """Continuing would eat into copytrade's daily reserve. Rerun after
    midnight UTC (EODHD's day); the fetchers here resume where they stopped.

    A BaseException, like KeyboardInterrupt, so it stops the run: the
    fetchers' per-item `except Exception` (log and go on to the next
    ticker) would otherwise swallow it once per remaining ticker."""


def call_cost(url: str) -> int:
    """EODHD calls a request uses (checked 2026-10-23 against /api/user for
    eod and intraday; fundamentals per EODHD's docs). /api/user is free."""
    path = urlparse(url).path
    if path.rstrip("/").endswith("/api/user"):
        return 0
    if "/intraday/" in path:
        return 5
    if "/fundamentals/" in path:
        return 10
    return 1


def _first_weekdays(year: int, month: int, n: int = 3) -> list[date]:
    d, out = date(year, month, 1), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def default_windows(around: datetime) -> list[tuple[datetime, datetime, str]]:
    """The fallback windows for this month and next (New York time)."""
    out = []
    y, m = around.year, around.month
    for yy, mm in ((y, m), (y + (m == 12), m % 12 + 1)):
        for d in _first_weekdays(yy, mm):
            s, e = (datetime.combine(d, datetime.strptime(t, "%H:%M").time(), NY)
                    for t in DEFAULT_WINDOW)
            out.append((s, e, "default (no current contract)"))
    return out


def parse_contract(text: str, now: datetime) -> dict | None:
    """The contract as {reserve, per_minute, windows, updated}, or None if
    unusable (bad JSON, missing fields, or `updated` too old)."""
    try:
        c = json.loads(text)
        updated = datetime.fromisoformat(c["updated"])
        if updated.tzinfo is None or now - updated > CONTRACT_MAX_AGE:
            return None
        windows = []
        for w in c.get("windows_new_york", []):
            d = date.fromisoformat(w["date"])
            s, e = (datetime.combine(d, datetime.strptime(w[k], "%H:%M").time(), NY)
                    for k in ("start", "end"))
            if e <= s:          # runs past midnight
                e += timedelta(days=1)
            windows.append((s, e, w.get("job", "?")))
        return {"reserve": int(c["reserve_calls_per_day"]),
                "per_minute": int(c["max_calls_per_minute"]),
                "windows": windows, "updated": updated}
    except (ValueError, KeyError, TypeError) as e:
        log.warning("copytrade's EODHD contract unusable: %s", e)
        return None


def blocking_window(now: datetime, windows) -> tuple[datetime, datetime, str] | None:
    """The window `now` is inside, or within LEAD before; else None."""
    for s, e, job in sorted(windows):
        if s - LEAD <= now < e:
            return s, e, job
    return None


class Share:
    """One per process (see get()); thread-safe."""

    def __init__(self, token_getter=None, read_contract=None, clock=None, sleep=time.sleep):
        self._lock = threading.RLock()
        self._recent = deque()          # monotonic times of our recent requests
        self._contract = None
        self._contract_read = None
        self._since_check = CHECK_EVERY   # forces a /api/user read before the first call
        self._token_getter = token_getter or _token_from_env
        self._read_contract = read_contract or _rclone_cat
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep

    # -- the contract -------------------------------------------------------
    def contract(self) -> dict:
        now = self._clock()
        with self._lock:
            if self._contract and now - self._contract_read < CONTRACT_REFRESH:
                return self._contract
            text = self._read_contract()
            c = parse_contract(text, now) if text is not None else None
            if c is None:
                c = {"reserve": DEFAULTS["reserve_calls_per_day"],
                     "per_minute": DEFAULTS["max_calls_per_minute"],
                     "windows": default_windows(now.astimezone(NY)), "updated": None}
                log.warning("copytrade's EODHD contract missing, unreadable or over 2 days "
                            "old: using the defaults (reserve %d, copytrade %d/min, no bulk "
                            "fetch %s-%s New York on the first 3 weekdays of the month)",
                            c["reserve"], c["per_minute"], *DEFAULT_WINDOW)
            elif c != self._contract:
                log.info("copytrade's EODHD contract (updated %s): reserve %d, copytrade "
                         "%d/min, %d window(s)", c["updated"].isoformat(), c["reserve"],
                         c["per_minute"], len(c["windows"]))
            self._contract, self._contract_read = c, now
            return c

    # -- the four rules -----------------------------------------------------
    def before(self, url: str) -> None:
        cost = call_cost(url)
        c = self.contract()
        self._wait_out_windows(c)
        if cost:
            self._check_reserve(c)
        self._pace(c)

    def _wait_out_windows(self, c: dict) -> None:
        told = None
        while (w := blocking_window(self._clock().astimezone(NY), c["windows"])):
            if w != told:
                log.warning("copytrade's window %s-%s New York (%s): waiting until it ends",
                            w[0].strftime("%Y-%m-%d %H:%M"), w[1].strftime("%H:%M"), w[2])
                told = w
            self._sleep(WAIT_STEP)
            c = self.contract()
        if told:
            log.info("copytrade's window over, carrying on")

    def _check_reserve(self, c: dict) -> None:
        with self._lock:
            if self._since_check < CHECK_EVERY:
                self._since_check += 1
                return
            left = self.calls_left()
            # Worst case before the next check: CHECK_EVERY intraday requests.
            if left - CHECK_EVERY * 5 < c["reserve"]:
                raise ReserveReached(
                    f"EODHD: {left} calls left today (UTC), copytrade's reserve is "
                    f"{c['reserve']}: stopping. Rerun after 00:00 UTC.")
            self._since_check = 1

    def calls_left(self) -> int:
        """dailyRateLimit - apiRequests for today (UTC). /api/user is free
        but counts toward the per-minute limit, so it's paced too."""
        self._pace(self.contract())
        r = requests.get(USER_URL, params={"api_token": self._token_getter(), "fmt": "json"},
                         timeout=60)
        r.raise_for_status()
        u = r.json()
        today = self._clock().date().isoformat()
        used = u["apiRequests"] if u.get("apiRequestsDate") == today else 0
        return int(u["dailyRateLimit"]) - int(used)

    def _pace(self, c: dict) -> None:
        cap = max(1, MINUTE_LIMIT - c["per_minute"] - 1)    # strictly below
        while True:
            with self._lock:
                t = time.monotonic()
                while self._recent and t - self._recent[0] >= 60:
                    self._recent.popleft()
                if len(self._recent) < cap:
                    self._recent.append(t)
                    return
                wait = 60 - (t - self._recent[0])
            self._sleep(max(wait, 0.05))


def _token_from_env() -> str:
    import os
    return os.environ["EODHD_API_TOKEN"]


def _rclone_cat() -> str | None:
    for remote in contract_remotes():
        try:
            r = subprocess.run(["rclone", "cat", remote], capture_output=True, text=True,
                               timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("reading %s: %s", remote, e)
            continue
        if r.returncode:
            log.warning("reading %s: rclone exit %d: %s", remote, r.returncode,
                        r.stderr.strip()[-200:])
            continue
        return r.stdout
    return None


_share: Share | None = None
_share_lock = threading.Lock()


def share() -> Share:
    global _share
    with _share_lock:
        if _share is None:
            _share = Share()
        return _share


def get(url: str, **kwargs) -> requests.Response:
    """requests.get(), under the four rules when the host is eodhd.com.
    Other hosts (Wayback, SEC, ...) pass straight through."""
    if urlparse(url).hostname in (EODHD_HOST, "www." + EODHD_HOST):
        share().before(url)
    return requests.get(url, **kwargs)
