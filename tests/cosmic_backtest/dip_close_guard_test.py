"""A run during market hours must not read the session in progress as a close (dip_prices.CLOSE_FINAL)."""

import datetime
import json
import os
import time

import pandas as pd
import pytest

from agents.cosmic_backtest import dip_live as live, dip_prices, dip_runner

IST = datetime.timedelta(hours=5, minutes=30)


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


@pytest.mark.parametrize("hhmm, last", [((14, 0), "2026-12-17"), ((16, 30), "2026-12-18")])
def test_fetch_all_leaves_out_the_session_in_progress(tmp_path, monkeypatch, hhmm, last):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(dip_prices, "_download", lambda t, log=print: _bars(["2026-12-16", "2026-12-17", "2026-12-18"]))
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 18, *hhmm)))
    logs = []
    dip_prices.fetch_all(refresh=True, log=logs.append, tickers=("NIFTY",))
    s = dip_prices.load_closes(["NIFTY"])["NIFTY"]
    assert str(s.index[-1].date()) == last and len(s) == (2 if last.endswith("17") else 3)
    assert any("dropped today's bar" in m for m in logs) == last.endswith("17")


@pytest.mark.parametrize("written, stale", [((2026, 12, 17, 14, 0), True),     # written mid-session, now evening
                                            ((2026, 12, 17, 16, 30), False)])  # written after the close
def test_refresh_downloads_again_once_the_close_is_final(tmp_path, monkeypatch, written, stale):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    for t in dip_prices.TV_INDICES:
        p = tmp_path / ("%s.csv" % t)
        p.write_text("Date,open,high,low,close\n2026-12-16,1,1,1,1\n")
        os.utime(p, (_epoch(datetime.datetime(*written)),) * 2)
    monkeypatch.setattr(time, "time", lambda: _epoch(datetime.datetime(2026, 12, 17, 17, 0)))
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
