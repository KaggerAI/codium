"""The account strategies' result sections (dip_sections) on small synthetic accounts."""

import io

import numpy as np
import openpyxl
import pandas as pd
import pytest

from agents.cosmic_backtest import dip_lab as lab, dip_live as live, dip_sections as sec, dip_strategy as ds

PLAIN = dict(min_wlen=0, dip=-0.015, regime="none", mom="none", stop=None, voltarget=False, sec_cap=1.0, gross_cap=1.0,
             one_per_day=True)
START = dict(PLAIN, entry="call_start", hold=60, dip=0.0)
NAMES = ["CNX500", "NIFTY", "A", "B"]


@pytest.fixture
def data():
    n, rng = 500, np.random.default_rng(4)
    cal = pd.bdate_range("2023-06-01", periods=n)
    r = rng.normal(0.0005, 0.012, (n, 4))
    C = 100 * np.exp(np.cumsum(r, axis=0))
    O = np.vstack([C[:1], C[:-1]]) * np.exp(rng.normal(0, 0.003, (n, 4)))
    rows = [(-1, i, t, t + 1, C[t, i] / C[t - 1, i] - 1, n - 1, 1, h, 0, h) for i in range(4) for t in range(30, n - 1)
            for h in lab.NOCOSMIC_HOLDS if C[t, i] / C[t - 1, i] - 1 <= -0.01]
    nc = pd.DataFrame(rows, columns=["bucket", "col", "t", "fill", "dip", "exit", "is_open", "wlen", "high", "hold"])
    vol = np.full((n, 4), 1e8)
    gold = pd.DataFrame(dict(close=50 * np.exp(np.cumsum(rng.normal(0.0004, 0.008, n))), volume=1e8, median_volume=1e8,
                             target=np.repeat([0.3, 0.6, 0.1, 0.4, 0.0], n // 5)), index=cal)
    gold["base"] = gold["target"]
    assert vol.shape == C.shape
    return dict(cal=cal, names=NAMES, C=C, O=O, first_t=30, nocosmic=nc, gold=gold, last_day=cal[-1],
                buckets=[dict(id=i, index="A", signal_day="2023-09-01", window_end="2024-09-01") for i in range(40)])


def events(data, n, seed, cols=(2, 3), wlens=(20, 150, 300, 500)):
    rng = np.random.default_rng(seed)
    rows = []
    for b in range(n):
        f = int(rng.integers(35, 440))
        e = f + int(rng.integers(3, 160))
        rows.append(dict(bucket=b, col=int(rng.choice(cols)), t=f - 1, fill=f, exit=min(e, 499), is_open=int(e >= 499),
                         dip=-float(rng.uniform(0.015, 0.07)), wlen=int(rng.choice(wlens)), _full=bool(rng.integers(2))))
    return pd.DataFrame(rows).sort_values(["fill", "col"], kind="stable").reset_index(drop=True)


def run(data, gold=False):
    cfg = dict(parts=[dict(PLAIN, frac=0.05), dict(START, frac=0.15)], **({"gold": True} if gold else {}))
    ev = [events(data, 30, 1, cols=(2,)), events(data, 8, 2, cols=(3,)).assign(dip=0.0)]
    return cfg, lab.simulate(data, cfg, events=ev, record=True)


@pytest.mark.parametrize("gold", [False, True])
def test_replaying_the_same_buys_rebuilds_the_account(data, gold):
    cfg, out = run(data, gold)
    b = sec.buy_table(data, cfg, out)
    eq, rets, made = sec.replay(data, cfg, b)
    assert np.allclose(eq, out["equity"], rtol=1e-12)
    assert made == len(b) and np.allclose(np.sort(rets), np.sort(b.loc[~b["open"], "ret"]))
    other, _, _ = sec.replay(data, cfg, b, NAMES.index("NIFTY"))
    assert not np.allclose(other, out["equity"])


@pytest.mark.parametrize("gold", [False, True])
def test_profit_sources_and_periods_add_up_to_the_account(data, gold):
    cfg, out = run(data, gold)
    b = sec.buy_table(data, cfg, out)
    src = sec.profit_sources(data, cfg, out, b)
    assert src["total"] == pytest.approx((out["equity"][-1] - 1) * lab.CAPITAL)
    assert sum(r["pnl"] for r in src["rows"]) == pytest.approx(src["total"], abs=0.01)
    assert ("gold" in [r["key"] for r in src["rows"]]) == gold
    bench = {"nifty50": lab.buy_and_hold(data, "NIFTY")}
    for freq in "YM":
        rows = sec.period_rows(data, out, b, bench, freq)
        assert np.prod([1 + r["return"] for r in rows]) == pytest.approx(out["equity"][-1], rel=1e-4)
        assert np.prod([1 + r["nifty50"] for r in rows]) == pytest.approx(bench["nifty50"][-1], rel=1e-4)
        assert sum(r["profit"] for r in rows) == pytest.approx(src["total"], abs=1)
        assert sum(r["buys"] for r in rows) == len(b)
    if gold:
        assert sum(r["gold_pnl"] for r in rows) == pytest.approx(next(r["pnl"] for r in src["rows"] if r["key"] == "gold"), abs=1)


def test_holdings_match_the_simulated_exposure(data):
    cfg, out = run(data)
    b = sec.buy_table(data, cfg, out)
    for part in (0, 1):
        held = sum(v for (k, _), v in sec.holdings(data, b).items() if k == part)
        assert np.allclose(held, out["part_exposure"][part] * out["equity"] * lab.CAPITAL, atol=0.01)


def test_every_dip_uses_the_strategys_trigger_and_any_day_for_call_starts(data):
    cal, C, O = data["cal"], data["C"], data["O"]
    g = pd.DataFrame(dict(part=[0, 0], col=[2, 2], hold=[30, 32], amt=[1e5, 1e5]))
    buy, sell = ds.cost_model(lab.HS)

    def by_hand(fills):
        out = []
        for f in fills:
            end = cal[f] + pd.Timedelta(days=31)
            if end > cal[-1]:
                continue
            e = np.nonzero(cal <= end)[0][-1]
            gross = 1e5 / O[f, 2] * C[e, 2]
            out.append((gross - sell(gross)) / (1e5 + buy(1e5)) - 1)
        return out

    falls = C[1:, 2] / C[:-1, 2] - 1
    dips = [t + 1 for t in range(30, 499) if falls[t - 1] <= -0.015]
    ev = sec.every_dip(data, PLAIN, g)
    assert ev["buys"] == len(by_hand(dips)) > 0 and ev["avg"] == pytest.approx(np.mean(by_hand(dips)))
    g.attrs["dips"] = (0.02, 0.03)
    mid = by_hand([t + 1 for t in range(30, 499) if -0.03 < falls[t - 1] <= -0.02])
    assert sec.every_dip(data, PLAIN, g)["avg"] == pytest.approx(np.mean(mid))
    g.attrs.clear()
    ev = sec.every_dip(data, START, g)
    assert ev["buys"] == len(by_hand(range(30, 500))) and ev["avg"] == pytest.approx(np.mean(by_hand(range(30, 500))))


def test_groups_follow_the_strategys_rules():
    specs = {s["id"]: s for s in live.STRATEGIES}
    dims = {k: list(sec.dimensions(specs[k]["cfg"], specs[k].get("parts"))) for k in
            ("core", "blended", "wide", "balanced15", "callstart6", "wide_other", "wide_other_gold")}
    assert dims["core"] == dims["balanced15"] == ["window", "hold", "dip"]
    assert dims["blended"] == dims["wide"] == ["window", "hold", "dip", "size"]
    assert dims["callstart6"] == ["window", "hold"]                       # buys when a call starts: no dip to split by
    assert dims["wide_other"] == dims["wide_other_gold"] == ["rules", "window", "hold", "dip", "size"]


def test_group_and_sector_rows_cover_every_closed_buy(data):
    cfg, out = run(data)
    spec = dict(id="x", cfg=cfg, parts=["wide", "callstart6"])
    dims = sec.dimensions(cfg, spec["parts"])
    b = sec.add_labels(sec.buy_table(data, cfg, out), dims)
    rand = sec.RandomTrades(dims)
    rand.add(data, cfg, out)
    closed = int((~b["open"]).sum())
    groups = sec.group_rows(data, spec, b, dims, rand)
    assert set(groups) == {"rules", "window", "hold", "dip"}
    for rows in groups.values():
        assert sum(r["buys"] for r in rows) == closed
        assert sum(r["share_of_gain"] for r in rows) == pytest.approx(1)
        assert all(r["random_median"] == pytest.approx(r["avg_return"]) for r in rows)
    assert next(r for r in groups["dip"] if r["group"].startswith("No dip"))["buys"] == int((~b["open"] & b["start"]).sum())
    sectors = sec.sector_rows(data, spec, out, b, rand)
    assert sum(r["buys"] for r in sectors) == len(b)
    assert {(r["index"], r["rules"]) for r in sectors} == {("A", "wide"), ("B", "callstart6")}


def test_costs_lower_the_result_and_the_base_row_is_the_strategy(data, monkeypatch):
    ev = events(data, 30, 1)
    simulate = lab.simulate
    monkeypatch.setattr(lab, "simulate", lambda d, c, **kw: simulate(d, c, events=ev, **kw))
    cfg = dict(PLAIN, frac=0.05)
    rows = sec.cost_rows(data, cfg)
    assert [r["half_spread"] for r in rows] == [0.0, 0.0005, 0.0015, 0.003]
    assert all(a["final"] > b["final"] for a, b in zip(rows, rows[1:]))
    assert rows[1]["final"] == pytest.approx(lab.metrics(simulate(data, cfg, events=ev)["equity"], data)["final"])


def test_skipped_buys_split_by_reason(data):
    ev = pd.DataFrame([dict(bucket=k, col=2 + k % 2, t=40 + k, fill=41 + k, exit=300, is_open=0, dip=d, wlen=300)
                       for k, d in enumerate([-0.03, -0.03, -0.004, -0.03])])
    cfg = dict(PLAIN, dip=-0.001, frac=0.6, prop=1, prop_ref=-0.03, prop_cap=3.0)
    out = lab.simulate(data, cfg, events=ev, record=True)
    assert sec.skipped(out) == {"signals": 4, "bought": 2, "too_small": 1, "limits": 1}


def test_workbook_opens_with_or_without_the_new_sections(data):
    cfg, out = run(data, gold=True)
    spec = dict(id="x", cfg=cfg, parts=["wide", "callstart6"])
    dims = sec.dimensions(cfg, spec["parts"])
    b = sec.add_labels(sec.buy_table(data, cfg, out), dims)
    x = dict(yearly=sec.period_rows(data, out, b, {}, "Y"), monthly=[], costs=[], benchmarks=[], sectors=[],
             groups=sec.group_rows(data, spec, b, dims, sec.RandomTrades(dims)), stats=sec.trade_stats(b))
    report = dict(label="X", metrics=dict(cagr=0.2, sharpe=1.1), stats=dict(buys=3, win_rate=0.5, indices=["A"]), rules=[{"rule": "r", "why": "w"}],
                  curves=dict(dates=["2024-01-05"], strategy=[100.0]), trades=[dict(fill_day="2024-01-01", ret=0.1)], nocosmic=[])
    old = openpyxl.load_workbook(io.BytesIO(sec.workbook(report, dict(prices_last_day="2024-01-05", capital=1e7)).read()))
    assert old.sheetnames == ["Summary", "Trades", "Weekly curves", "Rules", "Notes"]
    wb = openpyxl.load_workbook(io.BytesIO(sec.workbook(dict(report, sections=x), {}).read()))
    assert {"Years", "By rule set", "By call window", "By holding period", "By dip"} <= set(wb.sheetnames)
    head = [c.value for c in wb["Years"][1]]
    assert wb["Years"].cell(2, head.index("return") + 1).number_format == "0.00%"
    assert wb["Years"].cell(2, head.index("profit") + 1).number_format != "0.00%"


def test_an_account_that_never_buys_still_gets_its_sections(data):
    cfg = dict(PLAIN, frac=0.05, dip=-0.9)
    data["events"] = events(data, 5, 1)
    out = lab.simulate(data, cfg, record=True)
    assert not out["trades"]
    rand = sec.RandomTrades(sec.dimensions(cfg))
    rand.add(data, cfg, out)
    bench = {"nifty50": lab.buy_and_hold(data, "NIFTY"), "nifty500": lab.buy_and_hold(data, "CNX500")}
    x, _ = sec.build(data, dict(id="x", cfg=cfg), out, bench, (30, out, cfg), rand, {})
    assert x["stats"]["buys"] == 0 and x["sectors"] == [] and x["groups"] == {"window": []}
    assert x["sources"]["rows"][-1]["pnl"] == pytest.approx(x["sources"]["total"], abs=0.01)      # all interest


def test_a_failing_section_never_blocks_the_signal(data, monkeypatch):
    data["events"], logged = events(data, 5, 1), []
    monkeypatch.setattr(sec, "build", lambda *a: 1 / 0)
    monkeypatch.setattr(live, "next_signal", lambda *a: {"as_of": "today"})
    spec = dict(id="x", label="X", rules=[], cfg=dict(PLAIN, frac=0.05))
    r = live.strategy_report(data, None, spec, 0, logged.append)
    assert r["signal"] == {"as_of": "today"} and r["trades"] and "sections" not in r
    assert r["sections_error"].startswith("ZeroDivisionError") and "result sections failed" in logged[0]
