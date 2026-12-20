"""One account running several rule sets: dip_lab.simulate with cfg["parts"] and dip_live.next_signal_combo."""

import numpy as np
import pandas as pd
import pytest

from agents.cosmic_backtest import dip_lab as lab, dip_live as live, dip_strategy as ds

B_RATE = ds.cost_model(lab.HS)[0](1.0)
PLAIN = dict(min_wlen=0, dip=-0.01, regime="none", mom="none", stop=None, voltarget=False, sec_cap=1.0,
             gross_cap=1.0, one_per_day=True)


def _data(n=8):
    prices = np.full((n, 4), 100.)
    return dict(cal=pd.bdate_range("2026-01-01", periods=n), names=["NIFTY", "A", "B", "C"], C=prices, O=prices,
                first_t=1)


def _events(rows):
    """rows: (col, fill session, exit session)."""
    return pd.DataFrame([dict(bucket=i, col=c, t=f - 1, fill=f, exit=e, is_open=0, dip=-0.02, wlen=365)
                         for i, (c, f, e) in enumerate(rows)])


def test_one_part_combo_is_the_strategy_alone():
    data, ev = _data(), _events([(1, 2, 5), (2, 3, 6)])
    cfg = dict(PLAIN, frac=0.3)
    a = lab.simulate(data, cfg, events=ev)
    b = lab.simulate(data, {"parts": [cfg]}, events=[ev])
    assert np.array_equal(a["equity"], b["equity"])


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_parts_share_the_cash_and_the_first_part_buys_first(order):
    data = _data()
    parts = [dict(PLAIN, frac=0.6), dict(PLAIN, frac=0.6)]
    evs = [_events([(1, 2, 6)]), _events([(2, 2, 6)])]
    out = lab.simulate(data, {"parts": [parts[k] for k in order]}, events=[evs[k] for k in order], record=True)
    first, second = sorted(out["trades"], key=lambda t: t["part"])
    equity = lab.CAPITAL * (1 + lab.RF_D) ** 2          # all cash at the second session's open
    assert first["amt"] == pytest.approx(0.6 * equity)
    assert second["amt"] == pytest.approx((equity - first["amt"] * (1 + B_RATE)) / (1 + B_RATE))   # cut to the cash left
    assert out["n_buys_part"] == [1, 1]


def test_hybrid_reads_only_its_own_holdings():
    data = _data()
    hybrid, other = dict(PLAIN, frac=0.02, sizing="hybrid"), dict(PLAIN, frac=0.35)
    out = lab.simulate(data, {"parts": [hybrid, other]}, events=[_events([(1, 3, 7)]), _events([(2, 2, 7)])],
                       record=True)
    assert out["exposure_series"][2] > 0.34                   # the other part's buy: the account is 35% invested
    assert out["part_exposure"][0][2] == 0.0                  # ... but none of it is the Hybrid part's
    h = next(t for t in out["trades"] if t["part"] == 0)
    assert h["amt"] / (out["equity"][2] * lab.CAPITAL) == pytest.approx(0.015, rel=1e-3)   # 0.75 x 2%, not 2.6%


def test_combo_signal_runs_the_parts_in_order_on_one_account():
    names = lab.ETF17 + ["CNXENERGY"]
    cal = pd.bdate_range("2026-01-05", periods=2)
    close = np.full((2, len(names)), 100.)
    bank = names.index("BANKNIFTY")
    close[1, bank] = 97                                        # a 3% dip inside a long call
    feats = dict(above200=np.zeros_like(close, bool), has200=np.ones_like(close, bool),
                 mom_rel=np.full_like(close, -.1), vol60=np.full_like(close, .20))
    buckets = [dict(index="BANKNIFTY", window_start=cal[0], signal_day=cal[0], window_end=cal[0] + pd.Timedelta(days=365),
                    confidence="HIGH CONFIDENCE"),
               dict(index="CNXAUTO", window_start=cal[1], signal_day=cal[1], window_end=cal[1] + pd.Timedelta(days=182),
                    confidence="MEDIUM CONFIDENCE")]       # a 6-month call starting at the last close
    data = dict(cal=cal, names=names, C=close, feats=feats, buckets=buckets)
    units = np.zeros(len(names))
    units[0] = .95 * lab.CAPITAL / 100                        # 95% invested, all of it Scaled's
    out = dict(equity=np.ones(2), units=units, cash=.05 * lab.CAPITAL, part_exposure=np.array([[.95, .95], [0., 0.]]))
    spec = dict(id="wide_other", cfg=lab.COMBO_WIDE_OTHER, parts=["wide", "callstart6"])
    sig = live.next_signal_combo(data, spec, out, [])
    assert sig["invested"] == pytest.approx(.95) and sig["cash"] == pytest.approx(.05)
    assert sig["parts"][0]["base_pct"] == pytest.approx(.03)  # Hybrid at 95% of its own
    assert [(a["type"], a["index"], a["rules"]) for a in sig["actions"]] == [("BUY", "BANKNIFTY", "wide")]
    assert sig["actions"][0]["size_pct"] == pytest.approx(.03)
    # Scaled's buy took the cash first, so the new Auto call finds under its 2% minimum left
    skip = next(r["action"] for r in sig["parts"][1]["rows"] if r["index"] == "CNXAUTO")
    assert skip["type"] == "SKIP" and "cash" in skip["why"]
    assert sig["invested_after"] == pytest.approx(.98)


def _merged_data(index, days):
    names = lab.ETF17 + ["CNXENERGY"]
    cal = pd.bdate_range("2026-01-07", periods=145)
    close = np.full((len(cal), len(names)), 100.)
    feats = dict(above200=np.zeros_like(close, bool), has200=np.ones_like(close, bool),
                 mom_rel=np.full_like(close, -.1), vol60=np.full_like(close, .2), dd252=np.zeros_like(close))
    bucket = dict(id=0, index=index, window_start=cal[1], signal_day=cal[1],
                  window_end=cal[1] + pd.Timedelta(days=days), confidence="HIGH CONFIDENCE")
    return dict(cal=cal, last_day=cal[-1], names=names, first_t=1, C=close, O=close.copy(),
                feats=feats, buckets=[bucket])


def _signal(data, t=1, held=0., opened=()):
    # The live calculation sees prices only up to the signal close.
    view = dict(data, cal=data["cal"][:t + 1], C=data["C"][:t + 1])
    out = dict(equity=np.ones(t + 1), cash=(1 - held) * lab.CAPITAL, units=np.zeros(len(data["names"])),
               part_exposure=np.zeros((2, t + 1)))
    out["units"][data["names"].index("CNXAUTO")] = held * lab.CAPITAL / 100
    spec = next(s for s in live.STRATEGIES if s["id"] == "wide_other")
    return live.next_signal_combo(view, spec, out, opened)


def test_merged_rules_are_local_to_the_account():
    wide, other = lab.COMBO_WIDE_OTHER["parts"]
    assert wide == dict(lab.WIDE_STRATEGY, short_exclude=lab.OTHER6, tier_above200=True)
    assert other == dict(lab.CALLSTART_STRATEGY, hold=155, market_vol_target=.20, market_mult_cap=1.5,
                         ticket_cap=.20)
    assert "short_exclude" not in lab.WIDE_STRATEGY and "tier_above200" not in lab.WIDE_STRATEGY
    assert lab.CALLSTART_STRATEGY["hold"] == 182
    assert "market_vol_target" not in lab.CALLSTART_STRATEGY and "ticket_cap" not in lab.CALLSTART_STRATEGY


@pytest.mark.parametrize("index,days,lagging,has200,above200,expected", [
    ("CNXAUTO", 200, True, True, True, None),          # reserved for Other sectors
    ("CNXAUTO", 201, True, True, False, .015),         # long calls and full size are exempt
    ("BANKNIFTY", 182, True, True, False, .0075),      # non-overlapping short call
    ("BANKNIFTY", 365, False, True, False, None),      # quarter tier fails the trend filter
    ("BANKNIFTY", 365, False, True, True, .00375),
    ("BANKNIFTY", 365, False, False, False, .00375),   # less than 200 sessions
])
def test_scaled_entries_match_replay(index, days, lagging, has200, above200, expected):
    data = _merged_data(index, days)
    c = data["names"].index(index)
    data["C"][1, c] = 97.
    f = data["feats"]
    f["mom_rel"][1:, c] = -.1 if lagging else .1
    f["has200"][1, c], f["above200"][1, c] = has200, above200
    ev = _events([(c, 2, 100)]).assign(dip=-.03, wlen=days)
    ev = lab._add_event_features(ev, data)
    out = lab.simulate(data, lab.COMBO_WIDE_OTHER["parts"][0], events=ev, record=True)
    sig = _signal(data)["parts"][0]
    if expected is not None:
        assert [a["size_pct"] for a in sig["actions"]] == pytest.approx([expected])
        assert [tr["size_pct"] for tr in out["trades"]] == pytest.approx([expected])
    else:
        assert sig["actions"] == [] and out["trades"] == []
        assert lab.simulate(data, lab.WIDE_STRATEGY, events=ev)["n_buys"] == 1
        if not lagging:
            row = next(r for r in sig["rows"] if r["index"] == index)
            assert row["action"]["type"] == "SKIP" and "200-day" in row["action"]["why"]
            f["above200"][2:, c] = True
            assert _signal(data, t=2)["parts"][0]["actions"] == []  # recovery alone
            data["C"][3, c] = 97.
            assert _signal(data, t=3)["parts"][0]["actions"][0]["size_pct"] == pytest.approx(.00375)


@pytest.mark.parametrize("nifty_vol,sector_vol,market_mult,expected", [
    (.10, .20, 1.5, .15), (.10, .10, 1.5, .20), (.40, .20, .5, .05),
    (.80, .40, .25, None), (np.nan, .20, 1., .10),
])
def test_other_sizing_and_deadline_match_replay(nifty_vol, sector_vol, market_mult, expected):
    data = _merged_data("CNXAUTO", 182)
    data["feats"]["vol60"][1, data["names"].index("NIFTY")] = nifty_vol
    data["feats"]["vol60"][1, data["names"].index("CNXAUTO")] = sector_vol
    other = lab.COMBO_WIDE_OTHER["parts"][1]
    out = lab.simulate(data, other, record=True)
    sig = _signal(data)["parts"][1]
    assert sig["market_mult"] == pytest.approx(market_mult)
    if expected is None:
        assert out["trades"] == [] and sig["actions"] == []
        skip = next(r["action"] for r in sig["rows"] if r["index"] == "CNXAUTO")
        assert "minimum" in skip["why"]
        return
    trade, = out["trades"]
    buy, = sig["actions"]
    assert trade["size_pct"] == pytest.approx(expected)
    assert buy["size_pct"] == pytest.approx(expected)
    deadline = data["cal"][2] + pd.Timedelta(days=155)
    assert buy["sell_by"] == deadline.date().isoformat()
    assert data["cal"][trade["exit_t"]] == deadline - pd.Timedelta(days=1)  # Saturday deadline
    assert _signal(data, held=.22)["parts"][1]["actions"][0]["size_pct"] == pytest.approx(.03)


def test_merged_sale_on_last_weekday_before_155_day_deadline():
    data = _merged_data("CNXAUTO", 182)
    buy, = _signal(data)["actions"]
    lot = dict(buy, part=1, weight=buy["size_pct"])
    # The fill is Friday 9 January. Day 155 falls on Saturday 13 June.
    assert buy["sell_by"] == "2026-06-13"
    t = data["cal"].get_loc("2026-06-11")
    assert _signal(data, t - 1, lot["weight"], [lot])["actions"] == []
    sell, = _signal(data, t, lot["weight"], [lot])["actions"]
    assert sell["type"] == "SELL" and sell["rules"] == "callstart6"
    assert sell["when"] == "at the close on 2026-06-12"
