"""Simulated orders sent while the market is shut fill at the next session's 9:15 price, like after-market orders."""

import datetime as dt

import pandas as pd
import pytest

from agents.cosmic_backtest import dip_gold as gold
from agents.trading import etfs, service, sim as simulator, store
from agents.trading.sim import Sim

EVENING = dt.datetime(2026, 12, 22, 20, 0)      # Tuesday
MORNING = dt.datetime(2026, 12, 23, 9, 35)


def minutes(day, first, *rest):
    """1-minute bars from 9:15, one per price: open, high and low all at that price."""
    px = [float(x) for x in (first, *rest)]
    return pd.DataFrame({"open": px, "high": px, "low": px, "close": px},
                        index=pd.date_range(day + " 09:15", periods=len(px), freq="min"))


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A clock and a minute feed the tests can move."""
    class Desk:
        now = EVENING
        bars = minutes("2026-12-21", 90.)
        quote = 100.
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "trading.db"))
    monkeypatch.setattr(store, "_INIT", {"done": False})
    monkeypatch.setattr(service.notify, "send", lambda *a, **kw: None)
    monkeypatch.setattr(service, "ist", lambda: Desk.now)
    monkeypatch.setattr(simulator, "_ist", lambda: Desk.now)
    monkeypatch.setattr(etfs, "_FAILED", {})
    stamp = lambda: Desk.now.replace(tzinfo=etfs.IST).timestamp()
    monkeypatch.setattr(etfs.time, "time", stamp)

    def download(symbol, n_bars, minutes=False):
        assert minutes, "an ETF's daily open is unreliable"
        return Desk.bars
    monkeypatch.setattr(etfs, "_download", download)
    monkeypatch.setattr(etfs, "prices", lambda symbols, *a, **kw: {s.upper(): {"price": Desk.quote} for s in symbols})
    Sim().reset(200_000, {"HELD": {"qty": 100, "avg_price": 100., "ltp": 100.}})
    return Desk


def add(desk, *bars):
    desk.bars = pd.concat([desk.bars, *bars])


def overnight(side):
    symbol, limit = ("NEW", 101.5) if side == "BUY" else ("HELD", 98.5)
    return Sim().place(side, "SIM-" + symbol, 100, limit, amo=True, ref=100., symbol=symbol)["order_id"]


@pytest.mark.parametrize("side, session, status, price", [
    ("BUY", (99.2, 103), "TRADED", 99.2),
    ("BUY", (101, 99), "TRADED", 101.),
    ("BUY", (102, 101), "TRADED", 101.5),         # opens above the limit, then trades down to it
    ("BUY", (103, 102), "EXPIRED", 0.),
    ("SELL", (104, 97), "TRADED", 104.),
    ("SELL", (97, 99), "TRADED", 98.5),
    ("SELL", (97, 98), "EXPIRED", 0.)])
def test_overnight_orders_fill_at_the_open_or_rest_at_their_limit(desk, side, session, status, price):
    oid = overnight(side)
    add(desk, minutes("2026-12-23", *session))
    desk.now = MORNING
    order = Sim().order(oid)
    assert order["status"] == ("PENDING" if status == "EXPIRED" else status) and order["avg_price"] == price
    desk.now = dt.datetime(2026, 12, 23, 16, 0)
    assert Sim().order(oid)["status"] == status
    if status == "EXPIRED":
        assert Sim().funds()["available"] == 200_000 and Sim().holdings()[0]["qty"] == 100


def test_an_overnight_order_waits_for_the_session_it_was_sent_for(desk):
    oid = overnight("BUY")
    add(desk, minutes("2026-12-22", 95.))                     # the session that ended before the order
    for now in (dt.datetime(2026, 12, 22, 23, 0), dt.datetime(2026, 12, 23, 8, 0), dt.datetime(2026, 12, 23, 9, 20)):
        desk.now = now
        assert Sim().order(oid)["status"] == "PENDING"
    add(desk, minutes("2026-12-24", 100.5))                   # the 23rd was a holiday
    desk.now = dt.datetime(2026, 12, 24, 9, 35)
    assert Sim().order(oid)["avg_price"] == 100.5


def test_friday_evening_orders_are_for_monday_and_early_morning_ones_for_today(desk):
    desk.now = dt.datetime(2026, 12, 25, 18, 0)
    oid = overnight("BUY")
    assert Sim().s["orders"][oid]["session"] == "2026-12-28"
    desk.now = dt.datetime(2026, 12, 23, 8, 40)
    oid = overnight("BUY")
    assert Sim().s["orders"][oid]["session"] == "2026-12-23"




def test_an_opening_the_feed_no_longer_covers_is_not_guessed(desk):
    oid = overnight("BUY")
    desk.bars = minutes("2026-12-23", 99.)                    # the window starts inside that session
    desk.now = dt.datetime(2027, 1, 20, 9, 35)
    assert Sim().order(oid)["status"] == "EXPIRED"


def test_proposal_to_ledger_uses_the_opening_price(desk, monkeypatch):
    store.set_settings({"mode": "sim", "strategy": gold.STRATEGY, "capital": 1_000_000})
    service._add_lot(gold.STRATEGY, dict(key="0:NIFTY_IT:2026-12-01", part=0, idx="NIFTY_IT"), "NIFTY_IT", "HELD",
                     "SIM-HELD", None, 100, 100., "2026-12-01", "signal")
    monkeypatch.setattr(service, "load_report", lambda sid: {"label": "Paper", "open_positions": [], "signal": {
        "as_of": "2026-12-22", "next_session": "2026-12-23", "parts": [{"part": 0, "actions": []}]}})
    bid = service.build_daily(send=False)
    order, = service.batch(bid)["orders"]
    assert order["side"] == "SELL" and order["timing"] == "open"
    service.approve(bid, [order["id"]])
    service.sync()
    assert service.batch(bid)["orders"][0]["status"] == "placed"
    add(desk, minutes("2026-12-23", 106., 120.))
    desk.now = MORNING
    service.sync()
    done = service.batch(bid)["orders"][0]
    assert done["status"] == "traded" and done["avg_price"] == 106.


def test_an_opening_order_approved_during_the_session_fills_at_the_price_then(desk):
    desk.now, desk.quote = dt.datetime(2026, 12, 23, 11, 0), 101.
    store.set_settings({"mode": "sim"})
    order = dict(id=1, batch_id=1, side="BUY", etf="NEW", qty=100, ref_price=100., limit_price=101.5, value=10150.,
                  timing="open", info={})
    assert service._place_one(Sim(), order, [], desk.now, fill_now=True)
    order, = Sim().orders()
    assert order["status"] == "TRADED" and order["avg_price"] == 101.


def test_a_slow_price_lookup_does_not_erase_an_order_sent_meanwhile(desk, monkeypatch):
    oid = overnight("BUY")
    add(desk, minutes("2026-12-23", 99.))
    desk.now, sent = MORNING, []

    def slow(symbol, n_bars, minutes=False):
        sent.append(Sim().place("SELL", "SIM-HELD", 100, 98.5, amo=True, ref=100., symbol="HELD")["order_id"])
        return desk.bars
    monkeypatch.setattr(etfs, "_download", slow)
    assert Sim().order(oid)["status"] == "TRADED"
    assert {o["side"] for o in (Sim().s["orders"][x] for x in (oid, sent[0]))} == {"BUY", "SELL"}
