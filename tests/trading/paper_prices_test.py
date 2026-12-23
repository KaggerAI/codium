"""The simulated broker prices holdings and closing orders at the market, not at their last fill."""

import datetime as dt

import pytest

from agents.cosmic_backtest import dip_gold as gold
from agents.trading import etfs, planner, service, store
from agents.trading.sim import Sim

CLOSE = dt.datetime(2026, 12, 23, 15, 15)


def report(open_positions=(), gold_target=0.):
    return {"label": "Paper", "open_positions": list(open_positions), "signal": {
        "as_of": "2026-12-22", "next_session": "2026-12-23",
        "parts": [{"part": 0, "actions": []}, {"part": 1, "actions": []}], "invested_after": gold_target,
        "gold": {"close": 100., "target": gold_target, "max_units": 8000, "projected": gold_target}}}


@pytest.fixture
def market(tmp_path, monkeypatch):
    """ETF prices the tests can move. A missing symbol is a failed lookup."""
    px = {}
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "trading.db"))
    monkeypatch.setattr(store, "_INIT", {"done": False})
    monkeypatch.setattr(service.notify, "send", lambda *a, **kw: None)
    monkeypatch.setattr(service, "ist", lambda: dt.datetime(2026, 12, 23, 9, 30))
    monkeypatch.setattr(service, "_gold_volume", lambda day: 10**6)

    def prices(symbols, held_ltp=None, **kw):
        found = {**px, **(held_ltp or {})}
        return {s.upper(): {"price": found[s.upper()], "source": "test"} for s in symbols if s.upper() in found}
    monkeypatch.setattr(etfs, "prices", prices)
    store.set_settings({"mode": "sim", "strategy": gold.STRATEGY, "capital": 1_000_000})
    return px


def hold(symbol, key, part, idx, bought_at=100., qty=1000):
    Sim().reset(500_000, {symbol: {"qty": qty, "avg_price": bought_at, "ltp": bought_at}})
    service._add_lot(gold.STRATEGY, dict(key=key, part=part, idx=idx), idx, symbol, "SIM-" + symbol, None, qty,
                     bought_at, "2026-12-01", "signal")


def approve_only_order(monkeypatch, s):
    monkeypatch.setattr(service, "load_report", lambda sid: s)
    bid = service.build_daily(send=False)
    order, = service.batch(bid)["orders"]
    service.approve(bid, [order["id"]])
    return order, lambda: service.batch(bid)["orders"][0]


def test_paper_holdings_follow_the_market_and_keep_the_last_fill_when_a_lookup_fails(market):
    hold("ITBEES", "0:NIFTY_IT:2026-12-01", 0, "NIFTY_IT")
    assert Sim().holdings()[0]["ltp"] == 100.
    market["ITBEES"] = 112.
    assert Sim().holdings()[0]["ltp"] == 112.
    st = store.get_settings()
    ctx = service.Ctx(st, st["strategy"])
    assert ctx.price("ITBEES") == 112. and ctx.holdings[0]["avg_price"] == 100.


@pytest.mark.parametrize("tonight, at_close", [(112., 108.), (80., 84.)])
def test_equity_sale_fills_at_the_closing_price_and_books_the_real_profit(market, monkeypatch, tonight, at_close):
    hold("ITBEES", "0:NIFTY_IT:2026-12-01", 0, "NIFTY_IT")
    market["ITBEES"] = tonight
    ends = dict(part=0, index="NIFTY_IT", etf="ITBEES", fill_day="2026-12-01", window_end="2026-12-23",
                weight=.1, entry=100., ret=tonight / 100 - 1, stop_level=None)
    order, now = approve_only_order(monkeypatch, report([ends]))
    assert order["timing"] == "close" and order["ref_price"] == tonight and now()["status"] == "scheduled"
    market["ITBEES"] = at_close
    service.place(now=CLOSE, buys=False, fill_now=True)
    service.sync()
    assert now()["status"] == "traded" and now()["avg_price"] == at_close
    lot, = service.all_lots(gold.STRATEGY)
    assert lot["status"] == "closed" and lot["exit_price"] == at_close
    assert lot["realized"] == pytest.approx(1000 * (at_close - 100), rel=.05)


def test_gold_sale_fills_at_the_closing_price(market, monkeypatch):
    hold("GOLDBEES", planner.GOLD_KEY, 2, "GOLD", bought_at=120.)
    order, now = approve_only_order(monkeypatch, report())
    assert order["side"] == "SELL" and order["limit_price"] == 99.5
    market["GOLDBEES"] = 97.
    service.place(now=CLOSE, buys=False, fill_now=True)
    service.sync()
    assert now()["status"] == "traded" and now()["avg_price"] == 97. and now()["limit_price"] == 96.51


def test_gold_sale_falls_back_to_the_close_it_was_sized_at_not_the_purchase_price(market, monkeypatch):
    hold("GOLDBEES", planner.GOLD_KEY, 2, "GOLD", bought_at=120.)
    order, now = approve_only_order(monkeypatch, report())
    service.place(now=CLOSE, buys=False, fill_now=True)
    service.sync()
    assert now()["status"] == "traded" and now()["avg_price"] == 100.


@pytest.mark.parametrize("at_close, status", [(101., "traded"), (103., "expired")])
def test_gold_buy_pays_the_closing_price_or_lapses_above_its_limit(market, monkeypatch, at_close, status):
    Sim().reset(1_000_000)
    order, now = approve_only_order(monkeypatch, report(gold_target=.5))
    assert order["side"] == "BUY" and order["limit_price"] == 101.5
    market["GOLDBEES"] = at_close
    service.place(now=CLOSE, buys=False, fill_now=True)
    service.sync()
    assert now()["status"] == status
    if status == "traded":
        assert now()["avg_price"] == at_close
    else:   # a lapsed order must not keep cash blocked
        assert not Sim().holdings() and Sim().funds()["available"] == 1_000_000


def test_a_price_is_reused_only_while_it_is_recent_or_the_market_has_not_traded():
    at = lambda *x: dt.datetime(*x, tzinfo=etfs.IST).timestamp()
    tue_mid, tue_night, wed_early = at(2026, 12, 22, 14, 0), at(2026, 12, 22, 16, 0), at(2026, 12, 23, 8, 0)
    assert etfs.current(tue_mid, tue_mid + 200)
    assert not etfs.current(tue_mid, tue_mid + 400)
    assert not etfs.current(tue_mid, tue_night)                  # fetched before the close
    assert etfs.current(tue_night, wed_early)                    # nothing has traded overnight
    assert not etfs.current(tue_night, at(2026, 12, 23, 9, 20))   # the next session is open
    fri_night = at(2026, 12, 25, 18, 0)
    assert etfs.current(fri_night, at(2026, 12, 27, 12, 0)) and etfs.current(fri_night, at(2026, 12, 28, 9, 0))
    assert not etfs.current(fri_night, at(2026, 12, 28, 9, 20))


def test_paper_prices_refresh_after_the_close_while_other_lookups_keep_their_cache(tmp_path, monkeypatch):
    import pandas as pd
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "trading.db"))
    now, close = [dt.datetime(2026, 12, 22, 14, 0, tzinfo=etfs.IST).timestamp()], [100.]
    monkeypatch.setattr(etfs.time, "time", lambda: now[0])
    monkeypatch.setattr(etfs, "_download", lambda s, n: pd.DataFrame(
        {"close": [close[0]]}, index=pd.to_datetime(["2026-12-22"])))
    assert etfs.prices(["ITBEES"])["ITBEES"]["price"] == 100.
    now[0] += 2 * 3600 + 600
    close[0] = 104.
    assert etfs.prices(["ITBEES"])["ITBEES"]["price"] == 100.
    assert etfs.prices(["ITBEES"], live=True)["ITBEES"]["price"] == 104.


def test_a_feed_outage_is_not_retried_for_every_holding_on_every_page_load(tmp_path, monkeypatch):
    import pandas as pd
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "trading.db"))
    monkeypatch.setattr(etfs, "_FAILED", {})
    monkeypatch.setattr(etfs, "metrics", lambda: {"etfs": {}})
    now, asked, working = [dt.datetime(2026, 12, 22, 11, 0, tzinfo=etfs.IST).timestamp()], [], {"GOOD"}
    monkeypatch.setattr(etfs.time, "time", lambda: now[0])

    def download(s, n):
        asked.append(s)
        return pd.DataFrame({"close": [50.]}, index=pd.to_datetime(["2026-12-22"])) if s in working else None
    monkeypatch.setattr(etfs, "_download", download)
    for s in ("BAD", "GOOD", "BAD"):   # one unknown symbol does not hold up the others
        etfs.prices([s], live=True)
    assert asked == ["BAD", "GOOD"]
    for s in ("A", "B", "C", "D"):
        etfs.prices([s], live=True)
    assert asked == ["BAD", "GOOD", "A"]
    now[0] += 301
    working |= {"A", "B"}
    assert etfs.prices(["A"], live=True)["A"]["price"] == 50. and etfs.prices(["B"], live=True)["B"]["price"] == 50.
