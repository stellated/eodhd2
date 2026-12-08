"""eodhd_share: the four rules copytrade's EODHD contract asks of eodhd2."""

import json
from datetime import datetime, timedelta, timezone

import pytest

import eodhd_share as S

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)   # 10:00 New York, a Wednesday


def contract(updated=NOW, windows=(), reserve=20000, per_minute=300):
    return json.dumps({"updated": updated.isoformat(), "reserve_calls_per_day": reserve,
                       "max_calls_per_minute": per_minute, "windows_new_york": list(windows),
                       "on_demand": []})


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += timedelta(seconds=s)


class FakeUser:
    """Stands in for requests.get on /api/user."""

    def __init__(self, used, day="2026-12-09", limit=100000):
        self.used, self.day, self.limit, self.calls = used, day, limit, 0

    def __call__(self, url, **kw):
        assert url == S.USER_URL
        self.calls += 1
        fake = self

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"apiRequests": fake.used, "apiRequestsDate": fake.day,
                        "dailyRateLimit": fake.limit}
        return R()


def make(text, clock, monkeypatch, user=None):
    monkeypatch.setattr(S.requests, "get", user or FakeUser(0))
    return S.Share(token_getter=lambda: "x", read_contract=lambda: text, clock=clock,
                   sleep=clock.sleep)


def test_call_cost():
    assert S.call_cost("https://eodhd.com/api/eod/AAPL.US") == 1
    assert S.call_cost("https://eodhd.com/api/intraday/AAPL.US") == 5
    assert S.call_cost("https://eodhd.com/api/exchange-symbol-list/US") == 1
    assert S.call_cost("https://eodhd.com/api/user") == 0


def test_current_contract_is_used():
    c = S.parse_contract(contract(reserve=30000, per_minute=400), NOW)
    assert (c["reserve"], c["per_minute"], c["windows"]) == (30000, 400, [])


@pytest.mark.parametrize("text", [None, "not json", contract(updated=NOW - timedelta(days=3)),
                                  '{"updated": "2026-12-09T10:00:00-05:00"}'])
def test_missing_bad_or_stale_contract_uses_defaults(text, monkeypatch):
    s = make(text, Clock(NOW), monkeypatch)
    c = s.contract()
    assert c["reserve"] == 20000 and c["per_minute"] == 300 and c["updated"] is None
    starts = {w[0].strftime("%Y-%m-%d %H:%M") for w in c["windows"]}
    # first 3 weekdays of 2026-12 (Tue 1st..Thu 3rd) and 2027-01 (Fri 1st, Mon 4th, Tue 5th)
    assert starts == {"2026-12-01 18:00", "2026-12-02 18:00", "2026-12-03 18:00",
                      "2027-01-01 18:00", "2027-01-04 18:00", "2027-01-05 18:00"}


def test_window_and_the_15_minutes_before_it_block():
    w = S.parse_contract(contract(windows=[{"date": "2026-12-09", "start": "18:45",
                                            "end": "20:30", "job": "qgmi rebalance"}]),
                         NOW)["windows"]
    ny = lambda hm: datetime.fromisoformat(f"2026-12-09T{hm}:00").replace(tzinfo=S.NY)  # noqa: E731
    assert S.blocking_window(ny("18:29"), w) is None
    assert S.blocking_window(ny("18:30"), w) is not None
    assert S.blocking_window(ny("20:29"), w) is not None
    assert S.blocking_window(ny("20:30"), w) is None


def test_waits_out_a_window_then_goes(monkeypatch):
    clock = Clock(datetime(2026, 12, 9, 23, 40, tzinfo=timezone.utc))   # 18:40 New York
    s = make(contract(updated=clock.t, windows=[{"date": "2026-12-09", "start": "18:45",
                                                 "end": "19:00", "job": "t"}]),
             clock, monkeypatch)
    s.before("https://eodhd.com/api/eod/AAPL.US")
    assert clock.t.astimezone(S.NY).strftime("%H:%M") == "19:00"


def test_stops_before_the_reserve(monkeypatch):
    user = FakeUser(used=100000 - 20000 - S.CHECK_EVERY * 5 + 1)
    s = make(contract(), Clock(NOW), monkeypatch, user)
    with pytest.raises(S.ReserveReached):
        s.before("https://eodhd.com/api/eod/AAPL.US")


def test_checks_reserve_every_CHECK_EVERY_calls(monkeypatch):
    user = FakeUser(used=0)
    s = make(contract(), Clock(NOW), monkeypatch, user)
    for _ in range(S.CHECK_EVERY + 1):
        s._check_reserve(s.contract())
    assert user.calls == 2


def test_yesterdays_count_doesnt_count(monkeypatch):
    s = make(contract(), Clock(NOW), monkeypatch, FakeUser(used=99999, day="2026-12-08"))
    assert s.calls_left() == 100000


def test_reserve_reached_escapes_except_exception():
    try:
        try:
            raise S.ReserveReached("x")
        except Exception:
            pytest.fail("swallowed")
    except S.ReserveReached:
        pass


def test_pace_stays_under_the_minute_cap(monkeypatch):
    clock = Clock(NOW)
    s = make(contract(per_minute=1190), clock, monkeypatch)   # leaves eodhd2 9 a minute
    slept = []
    s._sleep = lambda x: slept.append(x) or (_ for _ in ()).throw(StopIteration)
    c = s.contract()
    for _ in range(9):
        s._pace(c)
    assert not slept
    with pytest.raises(StopIteration):
        s._pace(c)
    assert slept and slept[0] > 50


def test_other_hosts_pass_straight_through(monkeypatch):
    seen = []
    monkeypatch.setattr(S.requests, "get", lambda url, **kw: seen.append(url) or "r")
    monkeypatch.setattr(S, "share", lambda: pytest.fail("guard used for another host"))
    assert S.get("https://web.archive.org/cdx/search/cdx") == "r"
    assert seen == ["https://web.archive.org/cdx/search/cdx"]
