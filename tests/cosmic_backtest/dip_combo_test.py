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
