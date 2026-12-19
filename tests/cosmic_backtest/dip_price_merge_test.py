"""Updates add the latest bars to the stored history (dip_prices._merge) instead of replacing it, and settle any
stored day the new download disagrees with: NSE's official daily file decides; without it a small gap goes to
TradingView's newer bar and a large one holds the whole update."""

import datetime
import os
import time

import pandas as pd
import pytest

from agents.cosmic_backtest import dip_live, dip_prices

IST = datetime.timedelta(hours=5, minutes=30)
NOW = datetime.datetime(2026, 12, 21, 16, 30)        # Monday evening
DAYS = pd.bdate_range("2026-09-01", "2026-12-18")    # stored: every weekday to Friday 18 Dec
TODAY = pd.Timestamp("2026-12-21")


def _epoch(ist):
    return (ist - IST).replace(tzinfo=datetime.timezone.utc).timestamp()


def _frame(days, close=100.0, overrides=None):
    """Bars on `days` (dates), every value `close` unless overridden: {date string: close}."""
    days = pd.DatetimeIndex(days)
    c = pd.Series(close, index=days, dtype=float)
    for d, v in (overrides or {}).items():
        c[pd.Timestamp(d)] = v
    return pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c}, index=days)


def _tv(df):
    """`df` as tvDatafeed returns it: stamped 09:15, with symbol and volume columns."""
    out = df.copy()
    out.index = out.index + pd.Timedelta(hours=9, minutes=15)
    out.insert(0, "symbol", "NSE:X")
    out["volume"] = 0.0
    return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A cache in tmp_path, the clock at NOW, NSE answers set per test, and TradingView serving `env.tv`."""
    class Env:
        tv, nse_days, calls, nse_asked = {}, {}, [], []
    e = Env()
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(time, "time", lambda: _epoch(NOW))
    monkeypatch.setitem(dip_prices._nse_state, "days", {})
    monkeypatch.setitem(dip_prices._nse_state, "final", {})
    monkeypatch.delenv("DIP_NSE_CHECK", raising=False)
    monkeypatch.setattr(dip_prices, "nse_official", lambda day, log=print: None)
    monkeypatch.setattr(dip_prices, "last_minute_close", lambda t, day, log=print: None)

    def nse_day(day, log=print):
        e.nse_asked.append(str(day))
        return e.nse_days.get(str(day))
    monkeypatch.setattr(dip_prices, "nse_day", nse_day)

    def download(t, log=print, n_bars=dip_prices.N_BARS, **kw):
        e.calls.append((t, n_bars))
        df = e.tv.get(t)
        return None if df is None else _tv(df.iloc[-n_bars:])
    monkeypatch.setattr(dip_prices, "_download", download)

    def store(t, df):
        df.to_csv(dip_prices._path(t), index_label="Date")
    e.store, e.load = store, dip_prices._load
    return e


def _run(env, tickers=("NIFTY",), **kw):
    logs = []
    out = dip_prices.fetch_all(refresh=True, log=logs.append, tickers=tickers, **kw)
    return out, logs


def test_update_downloads_only_the_latest_bars_and_keeps_the_old_history(env):
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS[10:].append(pd.DatetimeIndex([TODAY])), overrides={"2026-12-21": 101.0})
    out, _ = _run(env)
    got = env.load("NIFTY")
    assert env.calls == [("NIFTY", dip_prices.UPDATE_BARS)]
    assert got.index[0] == DAYS[0] and got.index[-1] == TODAY and len(got) == len(DAYS) + 1
    assert got.loc[TODAY, "close"] == 101.0
    assert env.nse_asked == [] and dip_prices.LAST_CHECK["corrected"] == [] and out == {"NIFTY": len(DAYS) + 1}


def test_an_index_without_a_file_gets_the_whole_history(env):
    env.tv["NIFTY"] = _frame(DAYS)
    _run(env)
    assert env.calls == [("NIFTY", dip_prices.N_BARS)] and len(env.load("NIFTY")) == len(DAYS)


def test_a_store_that_ends_before_the_latest_bars_gets_the_gap_filled(env):
    env.store("NIFTY", _frame(DAYS[:40]))
    env.tv["NIFTY"] = _frame(DAYS[5:])
    _run(env)
    assert env.calls == [("NIFTY", dip_prices.UPDATE_BARS), ("NIFTY", dip_prices.N_BARS)]
    got = env.load("NIFTY")
    assert got.index[0] == DAYS[0] and list(got.index) == list(DAYS)


def test_a_missing_day_in_the_store_is_filled_in(env):
    env.store("NIFTY", _frame(DAYS.delete(-5)))
    env.tv["NIFTY"] = _frame(DAYS)
    _run(env)
    assert list(env.load("NIFTY").index) == list(DAYS) and env.nse_asked == []


DISPUTED = "2026-12-15"


@pytest.mark.parametrize("tv_close, nse, accept, want_close, by, held", [
    (102.0, (101.0, 103.0, 101.0, 102.0), False, 102.0, "NSE", None),          # NSE sides with the new download
    (102.0, (100.0, 101.0, 99.0, 100.0), False, 100.0, None, None),           # NSE confirms the stored bar
    (102.0, (101.5, 103.0, 101.0, 101.5), False, 101.5, "NSE", None),         # NSE's figure, whoever's it is
    (100.3, None, False, 100.3, "TradingView", None),                          # 0.3%, NSE silent: newer bar
    (100.3, {}, False, 100.3, "TradingView", None),                            # no NSE file for the day either
    (102.0, None, False, 100.0, None, 2.02),                                   # 2% (low 99 -> 101), NSE silent: held
    (102.0, None, True, 102.0, "TradingView", None),                           # --accept takes TradingView's
])
def test_a_stored_day_the_download_disagrees_with(env, tv_close, nse, accept, want_close, by, held):
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS, overrides={DISPUTED: tv_close})
    if nse is not None:
        env.nse_days[DISPUTED] = {"NIFTY": nse} if nse else {}
    before = os.path.getmtime(dip_prices._path("NIFTY"))
    out, logs = _run(env, accept=("NIFTY",) if accept else ())
    got = env.load("NIFTY")
    assert got.loc[DISPUTED, "close"] == want_close
    assert env.nse_asked == ([] if accept else [DISPUTED])   # --accept is a person's call: NSE isn't asked
    check = dip_prices.LAST_CHECK
    if held:
        assert out == {} and check["corrected"] == []
        assert check["held"] == [{"index": "NIFTY", "kind": "days", "days": [DISPUTED], "checked": 30,
                                  "worst_pct": held, "nse": None, "fix": "accept"}]
        assert os.path.getmtime(dip_prices._path("NIFTY")) == before and any("held" in m for m in logs)
    else:
        assert check["held"] == [] and out == {"NIFTY": len(DAYS)}
        assert [c["by"] for c in check["corrected"]] == ([by] if by else [])


def test_nse_backing_the_stored_latest_bar_holds_the_update(env):
    """TradingView's latest stored day moved off NSE's figure: its series may have just changed, so its new bars
    (which would meet the stored history with a false jump) are not added."""
    latest = str(DAYS[-1].date())
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])), overrides={latest: 105.0, "2026-12-21": 105.0})
    env.nse_days[latest] = {"NIFTY": (100.0, 101.0, 99.0, 100.0)}
    out, _ = _run(env)
    assert out == {} and env.load("NIFTY").index[-1] == DAYS[-1]
    h = dip_prices.LAST_CHECK["held"][0]
    assert (h["kind"], h["days"], h["nse"], h["fix"]) == ("latest", [latest], "stored", "accept")


def test_nse_backing_an_older_stored_bar_keeps_it_and_carries_on(env):
    """One bad TradingView bar with matching days after it is a glitch, not a new series."""
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])), overrides={DISPUTED: 105.0})
    env.nse_days[DISPUTED] = {"NIFTY": (100.0, 101.0, 99.0, 100.0)}
    out, _ = _run(env)
    got = env.load("NIFTY")
    assert got.loc[DISPUTED, "close"] == 100.0 and got.index[-1] == TODAY and dip_prices.LAST_CHECK["held"] == []


@pytest.mark.parametrize("nse_close, side", [(100.0, "stored"), (105.0, "tradingview"), (None, None)])
def test_a_whole_series_change_is_held_and_never_patched(env, nse_close, side):
    """Most checked days differ (TradingView remapped the symbol, or the index was restated): patching the checked
    days would leave a false jump where they meet the older history, so nothing changes, even with --accept."""
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])), close=105.0)
    if nse_close:
        env.nse_days[str(DAYS[-1].date())] = {"NIFTY": (nse_close, nse_close + 1, nse_close - 1, nse_close)}
    for accept in ((), ("NIFTY",)):
        out, logs = _run(env, accept=accept)
        assert out == {} and env.load("NIFTY").equals(_frame(DAYS).rename_axis("Date"))
        h = dip_prices.LAST_CHECK["held"][0]
        assert (h["kind"], len(h["days"]), h["checked"], h["worst_pct"], h["nse"], h["fix"]) == (
            "series", 29, 29, 5.05, side, "replace")           # 30 bars: 29 stored days and today
        assert any("--replace NIFTY" in m for m in logs)
    assert env.nse_asked == [str(DAYS[-1].date())] * 2      # one sample day, to say whose figures NSE backs


@pytest.mark.parametrize("n, held", [(dip_prices.SERIES_DAYS - 1, False), (dip_prices.SERIES_DAYS, True)])
def test_a_few_bad_days_are_settled_one_by_one_but_not_a_series(env, n, held):
    days = [str(d.date()) for d in DAYS[-12:-12 + n]]
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS, overrides={d: 104.0 for d in days})
    env.nse_days.update({d: {"NIFTY": (104.0, 105.0, 103.0, 104.0)} for d in days})
    out, _ = _run(env)
    assert bool(dip_prices.LAST_CHECK["held"]) is held
    assert [env.load("NIFTY").loc[d, "close"] for d in days] == [100.0 if held else 104.0] * n


def test_replace_takes_tradingviews_whole_history(env):
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS[20:].append(pd.DatetimeIndex([TODAY])), close=105.0)
    out, _ = _run(env, replace=("NIFTY",))
    got = env.load("NIFTY")
    assert env.calls == [("NIFTY", dip_prices.N_BARS)] and env.nse_asked == []
    assert got.index[0] == DAYS[20] and got.index[-1] == TODAY and (got["close"] == 105.0).all()
    assert dip_prices.LAST_CHECK["held"] == []


def test_nse_decides_open_high_and_low_too(env):
    env.store("NIFTY", _frame(DAYS))
    tv = _frame(DAYS)
    tv.loc[DISPUTED, "open"] = 97.0                       # only the open differs (3%)
    env.tv["NIFTY"] = tv
    env.nse_days[DISPUTED] = {"NIFTY": (97.0, 101.0, 96.5, 100.0)}
    _run(env)
    assert tuple(env.load("NIFTY").loc[DISPUTED]) == (97.0, 101.0, 96.5, 100.0)


@pytest.mark.parametrize("nse, want_removed, held", [({}, True, False), (None, False, True)])
def test_a_stored_day_tradingview_no_longer_has(env, nse, want_removed, held):
    env.store("NIFTY", _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS.delete(-3))
    if nse is not None:
        env.nse_days[str(DAYS[-3].date())] = nse          # {}: NSE has no file, so there was no session
    out, _ = _run(env)
    assert (DAYS[-3] not in env.load("NIFTY").index) is want_removed
    assert bool(dip_prices.LAST_CHECK["held"]) is held
    if held:
        assert dip_prices.LAST_CHECK["held"][0]["worst_pct"] is None


def test_only_the_last_update_bars_stored_days_are_checked(env):
    """A store that ends before the latest bars gets the whole history downloaded; only its last UPDATE_BARS
    days are compared, so an older stored bar stays as it is even where TradingView's differs."""
    stored = DAYS[:-35]
    old = str(stored[-dip_prices.UPDATE_BARS - 5].date())
    env.store("NIFTY", _frame(stored))
    env.tv["NIFTY"] = _frame(DAYS, overrides={old: 150.0})
    _run(env)
    got = env.load("NIFTY")
    assert got.loc[old, "close"] == 100.0 and list(got.index) == list(DAYS)
    assert env.nse_asked == []


def test_a_held_index_holds_every_index(env):
    for t in ("NIFTY", "CNXIT"):
        env.store(t, _frame(DAYS))
    env.tv["NIFTY"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])))
    env.tv["CNXIT"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])), overrides={DISPUTED: 105.0})
    out, _ = _run(env, tickers=("NIFTY", "CNXIT"))
    assert out == {}
    assert env.load("NIFTY").index[-1] == DAYS[-1] and env.load("CNXIT").index[-1] == DAYS[-1]
    assert [h["index"] for h in dip_prices.LAST_CHECK["held"]] == ["CNXIT"]


def test_todays_bar_is_never_sent_to_nses_daily_file(env):
    """NSE publishes the day's file ~23:20 IST, so a disagreement on today's bar can't be settled there."""
    env.store("NIFTY", _frame(DAYS.append(pd.DatetimeIndex([TODAY]))))
    env.tv["NIFTY"] = _frame(DAYS.append(pd.DatetimeIndex([TODAY])), overrides={"2026-12-21": 100.2})
    _run(env)
    assert env.nse_asked == [] and env.load("NIFTY").loc[TODAY, "close"] == 100.2


# ---- NSE's daily closing file ----------------------------------------------------------------------------

FILE = """Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change
Nifty 50,18-12-2026,25709.6,25819.6,25543.3,25728.55,68.3
Nifty Healthcare,18-12-2026,19200,19350.5,19150.25,19296.25,10
NIFTY IT,18-12-2026,32600,32800,32500,32692.7,5
Nifty Alpha 50,18-12-2026,1,2,0.5,1.5,0
Nifty Media,18-12-2026,-,-,-,1628.9,0
"""


@pytest.fixture
def nse_file(monkeypatch):
    box = {"text": None, "calls": 0}

    def fake(day, log=print):
        box["calls"] += 1
        return box["text"]
    monkeypatch.setattr(dip_prices, "_nse_day_file", fake)
    monkeypatch.setitem(dip_prices._nse_state, "days", {})
    monkeypatch.delenv("DIP_NSE_CHECK", raising=False)
    return box


def test_nse_day_reads_the_official_bars(nse_file):
    nse_file["text"] = FILE
    got = dip_prices.nse_day(datetime.date(2026, 12, 18), log=lambda m: None)
    assert got == {"NIFTY": (25709.6, 25819.6, 25543.3, 25728.55), "NIFTY_HEALTHCARE": (19200.0, 19350.5, 19150.25, 19296.25),
                   "CNXIT": (32600.0, 32800.0, 32500.0, 32692.7)}          # Media has no open: left out
    dip_prices.nse_day(datetime.date(2026, 12, 18), log=lambda m: None)
    assert nse_file["calls"] == 1


def test_nse_day_rejects_a_file_for_another_day(nse_file):
    nse_file["text"] = FILE                                                  # rows dated 18-12-2026
    assert dip_prices.nse_day(datetime.date(2026, 12, 17), log=lambda m: None) is None
    assert datetime.date(2026, 12, 17) not in dip_prices._nse_state["days"]  # not kept: asked again next time


def test_nse_day_without_a_file_or_an_answer(nse_file, monkeypatch):
    day = datetime.date(2026, 12, 19)
    assert dip_prices.nse_day(day, log=lambda m: None) is None             # couldn't ask: asked again next time
    nse_file["text"] = ""
    assert dip_prices.nse_day(day, log=lambda m: None) == {}               # 404: no session that day
    assert nse_file["calls"] == 2
    monkeypatch.setenv("DIP_NSE_CHECK", "0")
    assert dip_prices.nse_day(datetime.date(2026, 12, 17), log=lambda m: None) is None and nse_file["calls"] == 2


def test_both_nse_sources_map_to_the_same_indices():
    assert dip_prices._BY_NSE[dip_prices._norm("NIFTY HEALTHCARE INDEX")] == "NIFTY_HEALTHCARE"
    assert dip_prices._BY_NSE[dip_prices._norm("Nifty Healthcare")] == "NIFTY_HEALTHCARE"
    assert dip_prices._BY_NSE[dip_prices._norm("Nifty Oil & Gas")] == "NIFTY_OIL_AND_GAS"
    assert len(dip_prices._BY_NSE) == len(dip_prices.NSE_NAMES)


class _Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


@pytest.mark.parametrize("answer, want", [(_Resp(404, "<html>"), ""), (_Resp(200, FILE), FILE),
                                          (_Resp(200, "<html>blocked</html>"), None), (_Resp(403, "denied"), None)])
def test_nse_day_file_tells_no_file_from_no_answer(monkeypatch, answer, want):
    import curl_cffi.requests

    class Session:
        def __init__(self, **kw):
            pass

        def get(self, url, timeout=None):
            assert url.endswith("ind_close_all_18122026.csv")
            return answer
    monkeypatch.setattr(curl_cffi.requests, "Session", Session)
    monkeypatch.delenv("RESIDENTIAL_PROXY_URL", raising=False)
    monkeypatch.setitem(dip_prices._nse_state, "proxy_first", False)
    assert dip_prices._nse_day_file(datetime.date(2026, 12, 18), log=lambda m: None) == want


# ---- the live run ----------------------------------------------------------------------------------------

def test_the_live_results_carry_what_the_price_check_did(monkeypatch):
    monkeypatch.setattr(dip_prices, "LAST_CHECK", {"checked_at": 1.0, "corrected": [], "held": []})
    assert dip_live.price_check() is None
    held = [{"index": "CNXIT", "days": ["2026-12-15"], "worst_pct": 2.0}]
    monkeypatch.setattr(dip_prices, "LAST_CHECK", {"checked_at": 1.0, "corrected": [], "held": held})
    assert dip_live.price_check() == {"checked_at": 1.0, "corrected": [], "held": held}


def test_a_fix_from_the_page_reaches_the_price_update(tmp_path, monkeypatch):
    """The held-prices note's button posts accept/replace; the worker gets them and passes them to fetch_all."""
    from agents.cosmic_backtest import routes
    monkeypatch.setattr(dip_live, "live_dir", lambda: str(tmp_path))
    monkeypatch.setattr(routes, "live_status", lambda: {})
    started = []

    class Popen:
        def __init__(self, cmd, **kw):
            started.append(cmd)
    monkeypatch.setattr(routes.subprocess, "Popen", Popen)
    assert routes.start_live_refresh(draws=200, replace=("CNXIT",), accept=("NIFTY",)) == (True, None)
    cmd = started[0]
    assert cmd[cmd.index("--accept") + 1] == "NIFTY" and cmd[cmd.index("--replace") + 1] == "CNXIT"
    assert "--fresh-prices" in cmd
    got = {}
    monkeypatch.setattr(dip_live, "execute", lambda **kw: got.update(kw))
    dip_live.main(cmd[cmd.index("--draws"):])
    assert got["accept"] == ("NIFTY",) and got["replace"] == ("CNXIT",) and got["fresh"] is True


def test_the_refresh_endpoint_only_takes_known_tickers(monkeypatch):
    from flask import Flask
    from agents.cosmic_backtest import routes
    app = Flask(__name__)
    routes.register_cosmic_backtest_routes(app, lambda: ("admin", None), start_schedulers=False)
    calls = []
    monkeypatch.setattr(routes, "start_live_refresh", lambda **kw: calls.append(kw) or (True, None))
    c = app.test_client()
    assert c.post("/api/admin/cosmic-dip/strategy", json={"replace": ["CNXIT"]}).status_code == 202
    assert calls[-1]["replace"] == ("CNXIT",) and calls[-1]["accept"] == ()
    assert c.post("/api/admin/cosmic-dip/strategy", json={"replace": ["../x"]}).status_code == 400
    assert c.post("/api/admin/cosmic-dip/strategy", json={"accept": "CNXIT"}).status_code == 400
    assert len(calls) == 1


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_fresh_prices_downloads_once(tmp_path, monkeypatch, fetch_fails):
    monkeypatch.setattr(dip_prices, "cache_dir", lambda: str(tmp_path))
    (tmp_path / "NIFTY.csv").write_text("Date,open,high,low,close\n2026-12-18,1,1,1,1\n")
    calls = []

    def fetch(**kw):
        calls.append("fetch_all")
        if fetch_fails:
            raise RuntimeError("TradingView down")
        return {"NIFTY": 1}
    monkeypatch.setattr(dip_prices, "fetch_all", fetch)
    monkeypatch.setattr(dip_live, "refresh_prices", lambda log: calls.append("refresh_prices"))
    dip_live.fresh_prices(lambda m: None)
    assert calls == (["fetch_all", "refresh_prices"] if fetch_fails else ["fetch_all"])
