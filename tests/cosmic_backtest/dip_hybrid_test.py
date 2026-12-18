"""Hybrid sizing in the account replay and next-open paper signals."""

import numpy as np
import pandas as pd
import pytest

from agents.cosmic_backtest import dip_lab as lab, dip_live as live


@pytest.mark.parametrize("cfg", [lab.BLENDED_STRATEGY, lab.WIDE_STRATEGY])
def test_hybrid_resizes_in_both_directions(cfg):
    exposure = [0, .20, .25, .30, .35, .40, .80, .30, .10]
    expected = [.015, .015, .01875, .0225, .02625, .03, .03, .0225, .015]
    assert [lab.base_fraction(cfg, x) for x in exposure] == pytest.approx(expected)


def test_hybrid_only_applies_to_scaled():
    for spec in live.STRATEGIES:
        if spec["kind"] != "account":
            continue
        cfg = spec["cfg"]
        if "parts" in cfg:   # one account, several rule sets: each is one of the strategies here, unchanged
            by_id = {s["id"]: s["cfg"] for s in live.STRATEGIES if s["kind"] == "account"}
            assert cfg["parts"] == [by_id[i] for i in spec["parts"]]
            continue
        if spec["id"] in ("blended", "wide"):
            assert cfg["sizing"] == "hybrid"
            assert spec["frozen_on"] == "2026-12-14"
        else:
            assert lab.base_fraction(cfg, .35) == cfg["frac"]
    assert lab.WIDE_STRATEGY["short_w"] == .5


def test_replay_uses_one_closing_exposure_per_batch_and_resets_after_sales():
    # Three 9% purchases at the first open put the account inside the ramp.
    # The first batch exits at the close of session 4.
    cfg = lab.BLENDED_STRATEGY
    prices = np.full((8, len(lab.ETF17)), 100.)
    data = dict(cal=pd.bdate_range("2026-01-01", periods=8), names=lab.ETF17,
                C=prices, O=prices, first_t=1)
    events = pd.DataFrame([
        dict(bucket=c, col=c, fill=fill, exit=end, is_open=0, exit_s25=end,
             exitopen_s25=False, dip=dip, wlen=365, nifty_above200=False,
             mom_rel=-.1, vol60=vol)
        for fill, cols, end, dip, vol in [
            (2, [1, 2, 3], 4, -.09, .10), (3, [4, 5], 7, -.03, .20), (5, [6], 7, -.03, .20)
        ] for c in cols
    ])
    out = lab.simulate(data, cfg, events=events, record=True)
    invested = out["exposure_series"][2]
    assert .26 < invested < .28
    assert out["exposure_series"][4] < .20
    # Infer the base from the amounts at fill, including cash interest and dividends.
    tickets = []
    for tr in out["trades"]:
        t = tr["fill_t"] - 1
        x = out["exposure_series"][t]
        equity = out["equity"][t] * lab.CAPITAL * (1 + lab.RF_D * (1 - x) + lab.DIV_D * x)
        tickets.append(tr["amt"] / equity / tr["mult"])
    ramp = .015 + .075 * (invested - .20)
    assert tickets == pytest.approx([.015] * 3 + [ramp, ramp, .015])


@pytest.mark.parametrize("strategy,days,weight", [("blended", 365, 1.), ("wide", 182, .5)])
def test_signal_uses_closing_weights_and_dynamic_minimum(strategy, days, weight):
    spec = next(s for s in live.STRATEGIES if s["id"] == strategy)
    names = lab.ETF17
    cal = pd.bdate_range("2026-01-05", periods=2)
    close = np.full((2, len(names)), 100.)
    close[1, 1:4] = [97, 97, 98]
    feats = dict(above200=np.zeros_like(close, bool), has200=np.ones_like(close, bool),
                 mom_rel=np.full_like(close, -.1), vol60=np.full_like(close, .20))
    feats["mom_rel"][1, 3] = .1  # Quarter tier and 2% dip put this below the minimum.
    buckets = [dict(index=k, window_start=cal[0], signal_day=cal[0],
                    window_end=cal[0] + pd.Timedelta(days=days)) for k in names[1:4]]
    data = dict(cal=cal, names=names, C=close, feats=feats, buckets=buckets)
    units = np.zeros(len(names))
    units[0] = .30 * lab.CAPITAL / close[-1, 0]
    out = dict(equity=np.ones(2), units=units, cash=.70 * lab.CAPITAL)
    sig = live.next_signal(data, spec, out, [])
    assert sig["invested"] == pytest.approx(.30)
    assert sig["cash"] == pytest.approx(.70)
    assert sig["base_pct"] == pytest.approx(.0225)
    assert sig["min_buy_pct"] == pytest.approx(.0045)
    assert [a["size_pct"] for a in sig["actions"]] == pytest.approx([.0225 * weight] * 2)
    skipped = next(r["action"] for r in sig["rows"] if r["index"] == names[3])
    assert skipped["type"] == "SKIP" and "0.45%" in skipped["why"]
