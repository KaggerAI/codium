"""A run during market hours must not read the session in progress as a close (dip_prices.CLOSE_FINAL)."""

import datetime
import json
import os
import time

import pandas as pd
import pytest

from agents.cosmic_backtest import dip_live as live, dip_prices, dip_runner

IST = datetime.timedelta(hours=5, minutes=30)
_REAL_NSE_GET = dip_prices._nse_get


@pytest.fixture(autouse=True)
def nse(monkeypatch):
    """NSE's index API, never the real one: set nse["payload"] to what it answers (default: no answer)."""
    box = {"payload": None, "calls": 0}

    def fake(log=print):
        box["calls"] += 1
        return box["payload"]
    monkeypatch.setattr(dip_prices, "_nse_get", fake)
    monkeypatch.setitem(dip_prices._nse_state, "final", {})
    monkeypatch.setitem(dip_prices._nse_state, "days", {})
    monkeypatch.setitem(dip_prices._nse_state, "proxy_first", False)
    monkeypatch.setattr(dip_prices, "_nse_day_file", lambda day, log=print: None)
    monkeypatch.delenv("DIP_NSE_CHECK", raising=False)
    return box


def _nse_payload(stamp, closes):
    """An allIndices answer stamped `stamp` with {TradingView symbol: close}."""
    return {"timestamp": stamp, "data": [{"index": dip_prices.NSE_NAMES[t], "last": c} for t, c in closes.items()]}


def _epoch(ist):
    """Unix time of a naive IST datetime."""
    return (ist - IST).replace(tzinfo=datetime.timezone.utc).timestamp()


def _bars(days):
    idx = pd.DatetimeIndex([pd.Timestamp(d) + pd.Timedelta(hours=9, minutes=15) for d in days])
    return pd.DataFrame({"symbol": "NSE:X", "open": 100., "high": 101., "low": 99., "close": 100.5, "volume": 0.},
                        index=idx)


def test_to_ist_round_trip():
    t = datetime.datetime(2026, 12, 18, 14, 5)
    assert dip_prices.to_ist(_epoch(t)) == t


@pytest.mark.parametrize("hhmm, last", [((14, 0), "2026-12-17"), ((15, 59), "2026-12-17"), ((16, 0), "2026-12-18"),
                                        ((18, 30), "2026-12-18")])
def test_drop_unfinished(hhmm, last):
    df = _bars(["2026-12-16", "2026-12-17", "2026-12-18"])
    df.index = df.index.normalize()
    out = dip_prices.drop_unfinished(df, now=datetime.datetime(2026, 12, 18, *hhmm))
    assert str(out.index[-1].date()) == last
    assert list(out.index[:2]) == list(df.index[:2])


@pytest.mark.parametrize("now, final", [
    ((2026, 12, 17, 14, 0), (2026, 12, 16, 16, 0)),   # Thursday, market open: Wednesday's close
    ((2026, 12, 17, 17, 0), (2026, 12, 17, 16, 0)),   # Thursday evening
    ((2026, 12, 19, 10, 0), (2026, 12, 18, 16, 0)),   # Saturday: Friday's close
    ((2026, 12, 21, 9, 0), (2026, 12, 18, 16, 0)),    # Monday before the open: Friday's close
])
def test_last_final_close(now, final):
    assert dip_prices.last_final_close(datetime.datetime(*now)) == datetime.datetime(*final)


DAYS = ["2026-12-16", "2026-12-17", "2026-12-18"]   # Friday 18 Dec is "today"; every bar closes at 100.5


@pytest.mark.parametrize("hhmm, minute, kept", [
    ((14, 0), {}, False),                                         # session in progress: dropped by the clock
    ((16, 30), {"NIFTY": 100.5}, False),                          # close is still the last minute price
    ((16, 30), {"NIFTY": 100.75}, True),                          # official close is in
    ((16, 30), {"NIFTY": None}, True),                            # no minute bars to check against: kept
    ((16, 30), {"NIFTY": 100.75, "CNXIT": 100.5}, False),         # one index not settled: today out for both
])
def test_fetch_all_keeps_today_only_once_settled(tmp_path, monkeypatch, hhmm, minute, kept):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(DAYS))
    asked = []
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: asked.append((t, str(day))) or minute[t])
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 18, *hhmm)))
    logs = []
    tickers = tuple(minute) or ("NIFTY",)
    dip_prices.fetch_all(refresh=True, log=logs.append, tickers=tickers)
    for t in tickers:
        s = dip_prices.load_closes([t])[t]
        assert str(s.index[-1].date()) == ("2026-12-18" if kept else "2026-12-17")
    assert asked == [(t, "2026-12-18") for t in minute]          # only today's bar is checked, and only after 16:00
    assert any("leaving today out" in m for m in logs) == (bool(minute) and not kept)


@pytest.mark.parametrize("nse_closes, minute, kept, asked_minutes", [
    ({"NIFTY": 100.5, "CNXIT": 100.5}, {}, True, []),               # NSE's official close: no minute bars needed
    ({"NIFTY": 100.5, "CNXIT": 100.75}, {}, False, []),             # IT not official on TradingView yet: today out
    ({"NIFTY": 100.5}, {"CNXIT": 100.75}, True, ["CNXIT"]),         # NSE lacks IT: its last minute price decides
    ({"NIFTY": 100.5}, {"CNXIT": 100.5}, False, ["CNXIT"]),
])
def test_fetch_all_checks_todays_close_against_nse(tmp_path, monkeypatch, nse, nse_closes, minute, kept, asked_minutes):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(DAYS))
    asked = []
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: asked.append(t) or minute[t])
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 18, 16, 5)))
    nse["payload"] = _nse_payload("18-Dec-2026 15:40", nse_closes)
    logs = []
    dip_prices.fetch_all(refresh=True, log=logs.append, tickers=("NIFTY", "CNXIT"))
    for t in ("NIFTY", "CNXIT"):
        assert str(dip_prices.load_closes([t])[t].index[-1].date()) == ("2026-12-18" if kept else "2026-12-17")
    assert asked == asked_minutes
    assert nse["calls"] == 1
    assert any("leaving today out" in m for m in logs) == (not kept)


def test_fetch_all_asks_nse_only_for_todays_bar(tmp_path, monkeypatch, nse):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(DAYS[:2]))
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 18, 16, 5)))   # a holiday
    dip_prices.fetch_all(refresh=True, log=lambda m: None, tickers=("NIFTY",))
    assert nse["calls"] == 0


@pytest.mark.parametrize("stamp, want", [
    ("18-Dec-2026 15:40", {"NIFTY": 25728.55, "BANKNIFTY": 63909.6}),
    ("18-Dec-2026 15:52", {"NIFTY": 25728.55, "BANKNIFTY": 63909.6}),
    ("18-Dec-2026 15:30", None),          # before the closing auction's result
    ("18-Dec-2026 11:02", None),          # session in progress
    ("17-Dec-2026 15:40", None),          # yesterday's: NSE has nothing for the day (holiday)
    ("rubbish", None),
])
def test_nse_official_only_vouches_for_the_days_final_close(nse, stamp, want):
    nse["payload"] = _nse_payload(stamp, {"NIFTY": 25728.55, "BANKNIFTY": 63909.6})
    nse["payload"]["data"].append({"index": "NIFTY ALPHA 50", "last": 1.0})   # not one of ours: ignored
    assert dip_prices.nse_official(datetime.date(2026, 12, 18), log=lambda m: None) == want


def test_nse_official_keeps_a_final_answer_and_can_be_turned_off(nse, monkeypatch):
    day = datetime.date(2026, 12, 18)
    assert dip_prices.nse_official(day, log=lambda m: None) is None            # no answer: asked again next time
    nse["payload"] = _nse_payload("18-Dec-2026 15:40", {"NIFTY": 1.0})
    assert dip_prices.nse_official(day, log=lambda m: None) == {"NIFTY": 1.0}
    assert dip_prices.nse_official(day, log=lambda m: None) == {"NIFTY": 1.0}
    assert nse["calls"] == 2                                                    # the final answer is kept
    monkeypatch.setenv("DIP_NSE_CHECK", "0")
    assert dip_prices.nse_official(datetime.date(2026, 12, 21), log=lambda m: None) is None
    assert nse["calls"] == 2


def test_nse_names_cover_every_index():
    assert set(dip_prices.NSE_NAMES) == set(dip_prices.TV_INDICES)
    assert len(set(dip_prices.NSE_NAMES.values())) == len(dip_prices.NSE_NAMES)


class _Resp:
    def __init__(self, status, payload):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p


@pytest.mark.parametrize("proxy, direct, via_proxy, want_routes, answered", [
    ("http://p", _Resp(200, {"data": [1]}), None, ["direct"], True),
    ("http://p", _Resp(403, None), _Resp(200, {"data": [1]}), ["direct", "proxy"], True),   # datacenter IP blocked
    ("http://p", TimeoutError("timed out"), _Resp(200, {"data": [1]}), ["direct", "proxy"], True),
    ("http://p", _Resp(403, None), _Resp(403, None), ["direct", "proxy"], False),
    (None, _Resp(403, None), None, ["direct"], False),                                       # no proxy to try
])
def test_nse_get_falls_back_to_the_proxy(monkeypatch, proxy, direct, via_proxy, want_routes, answered):
    import curl_cffi.requests
    monkeypatch.setattr(dip_prices, "_nse_get", _REAL_NSE_GET)
    routes = []

    class Session:
        def __init__(self, impersonate=None, headers=None, proxies=None):
            self.via = bool(proxies)

        def get(self, url, timeout=None):
            routes.append("proxy" if self.via else "direct")
            r = via_proxy if self.via else direct
            if isinstance(r, Exception):
                raise r
            return r
    monkeypatch.setattr(curl_cffi.requests, "Session", Session)
    if proxy:
        monkeypatch.setenv("RESIDENTIAL_PROXY_URL", proxy)
    else:
        monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    got = dip_prices._nse_get(log=lambda m: None)
    assert routes == want_routes
    assert (got is not None) is answered
    proxy_worked = answered and want_routes[-1] == "proxy"
    assert dip_prices._nse_state["proxy_first"] is proxy_worked
    if proxy_worked:   # the next call goes to the proxy first
        routes.clear()
        dip_prices._nse_get(log=lambda m: None)
        assert routes == ["proxy"]


@pytest.mark.parametrize("daily_days, minutes, want", [
    (DAYS, {"NIFTY": 100.75, "BANKNIFTY": 99.0}, True),
    (DAYS, {"NIFTY": 100.75, "BANKNIFTY": 100.5}, False),           # Bank Nifty not settled yet
    (DAYS[:2], {"NIFTY": 100.75, "BANKNIFTY": 99.0}, None),         # no bar for today: holiday
    (DAYS, {"NIFTY": None, "BANKNIFTY": 99.0}, None),               # TradingView didn't answer
])
def test_probe_settled(monkeypatch, daily_days, minutes, want):
    """NSE didn't answer: the last minute price decides."""
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(daily_days))
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: minutes[t])
    assert dip_prices.probe_settled(datetime.date(2026, 12, 18), log=lambda m: None) is want


@pytest.mark.parametrize("daily_days, nse_closes, want, nse_calls", [
    (DAYS, {"NIFTY": 100.5, "BANKNIFTY": 100.5}, True, 1),       # TradingView has NSE's official close
    (DAYS, {"NIFTY": 100.5, "BANKNIFTY": 99.0}, False, 1),       # Bank Nifty's isn't in yet
    (DAYS[:2], {"NIFTY": 100.5, "BANKNIFTY": 100.5}, None, 0),   # holiday: NSE not even asked
])
def test_probe_settled_against_nse(monkeypatch, nse, daily_days, nse_closes, want, nse_calls):
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(daily_days))
    minute_asks = []
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: minute_asks.append(t))
    nse["payload"] = _nse_payload("18-Dec-2026 15:40", nse_closes)
    assert dip_prices.probe_settled(datetime.date(2026, 12, 18), log=lambda m: None) is want
    assert minute_asks == [] and nse["calls"] == nse_calls


def test_probe_settled_with_nse_still_showing_the_session(monkeypatch, nse):
    """NSE stamped before 15:40 can't vouch, so the last minute price decides (and NSE's value is ignored)."""
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: _bars(DAYS))
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: 100.25)
    nse["payload"] = _nse_payload("18-Dec-2026 15:30", {"NIFTY": 99.0, "BANKNIFTY": 99.0})
    assert dip_prices.probe_settled(datetime.date(2026, 12, 18), log=lambda m: None) is True
    assert nse["calls"] == 1


def test_last_minute_close_takes_the_days_last_bar(monkeypatch):
    idx = pd.DatetimeIndex(["2026-12-17 15:29", "2026-12-18 15:28", "2026-12-18 15:29"])
    bars = pd.DataFrame({"close": [1.0, 2.0, 3.0]}, index=idx)
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print, **kw: bars if kw.get("minutes") else None)
    assert dip_prices.last_minute_close("NIFTY", datetime.date(2026, 12, 18)) == 3.0
    assert dip_prices.last_minute_close("NIFTY", datetime.date(2026, 12, 21)) is None


@pytest.mark.parametrize("now, cached_to, stale", [
    ((2026, 12, 17, 17, 0), "2026-12-16", True),    # Thursday evening, cache stops at Wednesday
    ((2026, 12, 17, 17, 0), "2026-12-17", False),
    ((2026, 12, 17, 15, 0), "2026-12-16", False),   # Thursday's close isn't final yet
    ((2026, 12, 19, 11, 0), "2026-12-18", False),   # Saturday
])
def test_refresh_downloads_while_the_latest_close_is_missing(tmp_path, monkeypatch, now, cached_to, stale):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    t_now = _epoch(datetime.datetime(*now))
    for t in dip_prices.TV_INDICES:
        p = tmp_path / ("%s.csv" % t)
        p.write_text("Date,open,high,low,close\n2026-12-15,1,1,1,1\n%s,1,1,1,1\n" % cached_to)
        os.utime(p, (t_now - 3600,) * 2)
    monkeypatch.setattr(time, "time", lambda: t_now)
    calls = []
    monkeypatch.setattr(dip_prices, "fetch_all", lambda refresh=False, log=print: calls.append(refresh))
    dip_runner.refresh_prices(lambda m: None)
    assert calls == ([True] if stale else [])


def test_signal_log_drops_rows_logged_before_the_close(tmp_path, monkeypatch):
    monkeypatch.setattr(live, "live_dir", lambda: str(tmp_path))
    monkeypatch.setattr(live, "read_active", lambda: {"active": "x"})
    path = tmp_path / "signal_log.jsonl"
    old = [{"strategy": "x", "as_of": "2026-12-17", "logged_at": _epoch(datetime.datetime(2026, 12, 18, 14, 5)),
            "actions": []},                                            # yesterday's close: final, kept
           {"strategy": "x", "as_of": "2026-12-18", "logged_at": _epoch(datetime.datetime(2026, 12, 18, 14, 5)),
            "actions": [{"type": "BUY", "index": "CNXIT"}]}]           # today's part-day price: dropped
    path.write_text("".join(json.dumps(r) + "\n" for r in old), encoding="utf-8")
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 18, 18, 30)))
    res = {"trigger": "schedule", "strategies": [{"id": "x", "forward": {"from": "2026-12-01"},
                                                  "signal": {"as_of": "2026-12-18", "actions": []}}]}
    live.append_signal_log(res)
    live.append_signal_log(res)   # a second run the same evening adds nothing
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert [(r["as_of"], r["actions"], r.get("trigger")) for r in rows] == [
        ("2026-12-17", [], None), ("2026-12-18", [], "schedule")]
