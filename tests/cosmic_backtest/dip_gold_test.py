"""Merged accounts with a GOLDBEES position and an equity cash reserve."""

import numpy as np
import pandas as pd
import pytest

from agents.cosmic_backtest import dip_gold as gold, dip_lab as lab, dip_live as live


def test_gold_is_a_separate_choice_with_identical_equity_rules():
    specs = {s["id"]: s for s in live.STRATEGIES}
    merged, revised = specs["wide_other"], specs[gold.STRATEGY]
    assert revised["cfg"] == dict(merged["cfg"], gold=True)
    assert revised["parts"] == merged["parts"]
    assert gold.STRATEGY in live.STRATEGY_IDS
    assert "gold" not in merged["cfg"]


def test_trend_votes_stick_between_thresholds_and_astro_only_changes_size():
    cal = pd.bdate_range("2023-01-02", periods=270)
    px = np.full(len(cal), 100.)
    px[254:258] = [104, 101, 97, 101]
    bars = pd.DataFrame(dict(close=px, volume=500), index=cal)
    net = pd.Series(0., index=cal)
    net.iloc[254] = -3
    x = gold.indicators(cal, bars, net)
    assert cal[254].weekday() == 4
    assert x.weekly.iloc[254:258].tolist() == [1, 1, 1, 1]
    assert x.above.iloc[254:258].tolist() == [1, 1, 0, 0]
    assert x.breakout.iloc[254:258].tolist() == [1, 1, 0, 0]
    assert x.astro.iloc[254] == 1 and x.astro.iloc[259] == .5
    assert x.target.iloc[254] == pytest.approx(min(1., .15 / x.vol60.iloc[254]))
    assert x.target.iloc[256] == pytest.approx(min(1., .15 / x.vol60.iloc[256]) / 3)
    assert x.weekly.iloc[259] == 0


def test_friday_holiday_does_not_rewrite_the_last_live_signal():
    cal = pd.bdate_range("2023-01-02", periods=260).delete(254)
    assert cal[253].weekday() == 3 and cal[254].weekday() == 0
    bars = pd.DataFrame(dict(close=100., volume=1000.), index=cal)
    bars.loc[cal[253], "close"] = 107.
    net = pd.Series(0., index=cal)
    then = gold.indicators(cal[:254], bars.iloc[:254], net.iloc[:254])
    full = gold.indicators(cal, bars, net)
    pd.testing.assert_frame_equal(then, full.iloc[:254])
    assert full.weekly.iloc[253:255].tolist() == [0., 1.]


def test_reserve_and_band_do_not_block_a_small_exit():
    assert gold.order_value(1., 10000, 0, 7000, 10000) == 4500
    assert gold.order_value(1., 10000, 0, 2200, 10000) == 0
    assert gold.order_value(.40, 10000, 4100, 5900, 10000) == 0
    assert gold.order_value(.40, 10000, 4200, 5800, 10000) == -200
    assert gold.order_value(0., 10000, 100, 9900, 10000) == -100
    assert gold.order_value(.8, 10000, 2000, 1000, 300) == -300


def test_next_close_applies_both_volume_limits_and_reassesses_remaining_units():
    frame = pd.DataFrame(dict(close=[100, 105, 110, 115, 120], volume=[500, 200, 1000, 0, 1000],
                              median_volume=[500, 500, 500, 1000, 1000], target=[1., 1., 0., 0., 1.]))
    book = gold.Book({"gold": frame}, {}, True)
    cash = 100_000.
    for t in range(1, len(frame)):
        cash = book.rebalance(t, 100_000., cash, lambda x: 1., lambda x: 2.)
    assert [f["t"] for f in book.fills] == [1, 2, 4]
    assert [f["units"] for f in book.fills] == [20, 70, 0]
    assert cash == pytest.approx(100_000 - 20 * 105 - 50 * 110 + 70 * 120 - 4)
    assert book.value == 0


def test_morning_equity_can_use_the_reserve_but_not_that_evenings_gold_sale():
    cal = pd.bdate_range("2026-01-05", periods=5)
    px = np.full((5, 2), 100.)
    frame = pd.DataFrame(dict(close=100., volume=1e8, median_volume=1e8, target=[1., 0., 0., 0., 0.]), index=cal)
    data = dict(C=px, O=px, first_t=1, cal=cal, names=["NIFTY", "A"], gold=frame)
    cfg = dict(min_wlen=0, dip=-.01, regime="none", mom="none", stop=None, voltarget=False,
               sec_cap=1., gross_cap=1., one_per_day=True, frac=.6)
    events = pd.DataFrame([dict(bucket=1, col=1, t=1, fill=2, exit=4, is_open=0, dip=-.02, wlen=365)])
    out = lab.simulate(data, dict(parts=[cfg], gold=True), events=[events], record=True)
    assert .24 < out["trades"][0]["size_pct"] < .251
    assert out["gold"].fills[1]["t"] == 2 and out["gold"].fills[1]["units"] == 0
    assert out["exposure_series"].max() <= 1
    assert out["n_buys"] == 2 and out["n_buys_part"] == [1]


def test_bad_or_missing_latest_gold_bar_cannot_create_a_stale_signal(tmp_path, monkeypatch):
    through = pd.Timestamp("2024-05-03")
    bars = pd.DataFrame(dict(close=[100., 101.], volume=[1000, 0]), index=[pd.Timestamp("2007-03-30"), through])
    monkeypatch.setattr(gold.dip_prices, "_download", lambda *a, **kw: bars)
    with pytest.raises(gold.Unavailable):
        gold.prices(tmp_path, through)
    assert not (tmp_path / "GOLDBEES.csv").exists()
