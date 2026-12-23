"""GOLDBEES approval, execution and ledger tests with a temporary simulated account."""

import datetime as dt

import pandas as pd
import pytest

from agents.cosmic_backtest import dip_gold as gold
from agents.trading import etfs, planner, service, store
from agents.trading.sim import Sim


def report(target=1., session="2026-12-23", equity=0.):
    return {"label": "Gold", "open_positions": [], "signal": {
        "as_of": (dt.date.fromisoformat(session) - dt.timedelta(days=1)).isoformat(),
        "next_session": session, "parts": [{"part": 0, "actions": []}, {"part": 1, "actions": []}],
        "gold": {"close": 100., "target": target, "max_units": 8000, "projected": target},
        "invested_after": equity + target}}


@pytest.fixture
def sim(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", str(tmp_path / "trading.db"))
    monkeypatch.setattr(store, "_INIT", {"done": False})
    monkeypatch.setattr(service.notify, "send", lambda *a, **kw: None)
    monkeypatch.setattr(service, "ist", lambda: dt.datetime(2026, 12, 23, 9, 30))
    monkeypatch.setattr(service, "_gold_volume", lambda day: 1000)
    monkeypatch.setattr(service, "_every", lambda *a: False)
    monkeypatch.setattr(service.Ctx, "price", lambda self, sym: 100.)
    monkeypatch.setattr(etfs, "prices", lambda *a, **kw: {})   # no network: holdings keep the price they were given
    s = report()
    monkeypatch.setattr(service, "load_report", lambda sid: s)
    store.set_settings({"mode": "sim", "strategy": gold.STRATEGY, "capital": 1_000_000})
    Sim().reset(1_000_000)
    return s


def first(bid):
    return service.batch(bid)["orders"][0]


def test_approval_then_partial_buy_and_later_sale_only_at_the_close(sim):
    assert gold.STRATEGY in {s["id"] for s in service.account_strategies()}
    bid = service.build_daily(send=False)
    buy = first(bid)
    assert buy["timing"] == "close" and buy["side"] == "BUY"
    assert 740_000 < buy["value"] * (1 + planner.BUY_COST) <= 750_000
    assert not service.batch(bid)["info"]["cash"]["buys"]  # no morning top-up for gold
    other = service.build_realign()
    service.approve(bid, [buy["id"]])
    assert first(bid)["status"] == "scheduled" and not Sim().orders()
    with pytest.raises(ValueError, match="already approved"):
        service.approve(other, [first(other)["id"]])
    service.watcher_tick(dt.datetime(2026, 12, 23, 15, 14))
    assert not Sim().orders()
    service.watcher_tick(dt.datetime(2026, 12, 23, 15, 15))
    service.watcher_tick(dt.datetime(2026, 12, 23, 15, 16))
    assert len(Sim().orders()) == 1 and first(bid)["qty"] == 100
    Sim().fill_all()
    service.sync()
    lot, = service.open_lots(gold.STRATEGY)
    assert lot["model_key"] == planner.GOLD_KEY and lot["qty"] == 100
    sim.update(report(0., "2026-12-24"))
    sell_bid = service.build_daily(send=False)
    sell = first(sell_bid)
    assert sell["side"] == "SELL" and sell["qty"] == 100 and sell["timing"] == "close"
    assert service.batch(sell_bid)["info"]["cash"]["sells_free"] == 0
    service.approve(sell_bid, [sell["id"]])
    assert first(sell_bid)["status"] == "scheduled"
    service.place(now=dt.datetime(2026, 12, 24, 15, 15), buys=False, fill_now=True)
    service.sync()
    assert not service.open_lots(gold.STRATEGY) and not Sim().holdings()


def test_no_available_volume_expires_without_an_after_market_order(sim, monkeypatch):
    monkeypatch.setattr(service, "_gold_volume", lambda day: 0)
    bid = service.build_daily(send=False)
    service.approve(bid, [first(bid)["id"]])
    service.watcher_tick(dt.datetime(2026, 12, 23, 15, 15))
    assert first(bid)["status"] == "scheduled"
    service.watcher_tick(dt.datetime(2026, 12, 23, 15, 30))
    assert first(bid)["status"] == "expired" and not Sim().orders()


def test_available_cash_can_only_reduce_the_approved_gold_order(sim):
    Sim().reset(255_000)
    bid = service.build_daily(send=False)
    service.approve(bid, [first(bid)["id"]])
    service.place(now=dt.datetime(2026, 12, 23, 15, 16), buys=False, fill_now=True)
    assert first(bid)["qty"] == 49
    assert Sim().funds()["available"] >= 250_000


def test_external_gold_counts_as_exposure_but_is_never_sold(sim):
    Sim().reset(900_000, {"GOLDBEES": {"qty": 1000, "avg_price": 95., "ltp": 100.}})
    sim.update(report(.1))
    assert not service.batch(service.build_daily(send=False))["orders"]
    sim.update(report(0.))
    assert not service.batch(service.build_realign())["orders"]


def test_declining_a_rebalance_does_not_block_future_signals(sim):
    bid = service.build_daily(send=False)
    service.approve(bid, [], decline_unselected=True)
    assert not service.batch(service.build_daily(force=True, send=False))["orders"]
    sim.update(report(session="2026-12-24"))
    assert first(service.build_daily(send=False))["side"] == "BUY"


def test_simulated_proposal_cannot_cross_broker_modes(sim):
    bid = service.build_daily(send=False)
    store.set_settings({"mode": "off"})
    with pytest.raises(ValueError, match="selected trading account"):
        service.approve(bid, [first(bid)["id"]])
    assert first(bid)["status"] == "proposed"


def test_equity_first_and_pending_orders_reserve_capacity(sim):
    sig = report(1., equity=.50)
    plan = planner.daily_plan(sig, store.get_settings(), [], set(), set(), set(), None, None)
    assert 249_000 < plan["orders"][0]["value"] <= 250_000
    plan = planner.daily_plan(sig, store.get_settings(), [], set(), set(), set(), None, None, pending_value=800_000)
    assert not plan["orders"]


def test_execution_volume_must_be_from_the_order_session(monkeypatch):
    day = dt.date(2026, 12, 23)
    bars = pd.DataFrame({"volume": [9000.]}, index=pd.to_datetime(["2026-12-23"]))
    monkeypatch.setattr(service.dip_prices, "_download", lambda *a, **kw: bars)
    assert service._gold_volume(day) == 9000
    assert service._gold_volume(day + dt.timedelta(days=1)) == 0


class Live(Sim):
    """The simulated account behind the real-broker code path."""
    name = "dhan"


def gold_sale(sim, last_price):
    """An approved exit from 1,000 units, sized at a close of 100, sent at 15:15 the next day."""
    Sim().reset(500_000, {"GOLDBEES": {"qty": 1000, "avg_price": 95., "ltp": last_price}})
    service._add_lot(gold.STRATEGY, dict(key=planner.GOLD_KEY, part=2, idx="GOLD"), "GOLD", "GOLDBEES",
                     "SIM-GOLDBEES", None, 1000, 95., "2026-12-22", "signal")
    sim.update(report(0.))
    bid = service.build_daily(send=False)
    assert first(bid)["side"] == "SELL" and first(bid)["limit_price"] == 99.5
    service.approve(bid, [first(bid)["id"]])
    service.place(now=dt.datetime(2026, 12, 23, 15, 15), buys=False, fill_now=True)
    return first(bid)


@pytest.mark.parametrize("last_price, limit", [(98., 97.51), (90., 89.55), (103., 102.48)])
def test_live_gold_sale_uses_the_price_at_1515_not_yesterdays_close(sim, monkeypatch, last_price, limit):
    monkeypatch.setattr(service, "broker", lambda st: Live())
    monkeypatch.setattr(service, "ist", lambda: dt.datetime(2026, 12, 23, 15, 15))
    order = gold_sale(sim, last_price)
    assert order["status"] == "placed" and order["limit_price"] == limit < last_price
