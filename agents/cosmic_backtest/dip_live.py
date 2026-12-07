"""
dip_live.py - the two account strategies from dip_lab (frozen core + blended) for the admin "Dip strategy" tab,
run to the latest close, with the next session's signal and a forward log.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_live --draws 200
    (the admin page starts the same module as a child process)

One refresh:
  1. TradingView index prices are refreshed if older than 18 hours; the engine replay gets any new trading day
     (both from dip_runner, the same inputs the variant runs use).
  2. dip_lab.prepare rebuilds the events, so the backtest runs through the latest close.
  3. For each strategy: the account backtest (Rs 1 cr, idle cash at 6.5%), its trades and open positions,
     year and month tables, curves against Nifty 50 / Nifty 500, the random-timing control, the same filters
     with no Cosmic calls, and the signal for the next session.
  4. The next-session signal is appended to signal_log.jsonl once per close, so the page keeps a record of
     what the rules said on each day from the freeze date on.

The engine replay is a pure function of the date, so the backtest run through today IS the paper account:
trades filled after FROZEN_ON were never seen when the rules were chosen, and the page reports them apart.

Output: data/cosmic_backtest/dip_live/{status.json, latest.json, signal_log.jsonl, log.txt}
"""

import argparse
import datetime
import json
import os
import sys
import time
import traceback

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_lab as L, dip_prices, dip_strategy as ds
from agents.cosmic_backtest.dip_runner import Status, _clean, ensure_replay, read_json, refresh_prices, write_json
from agents.cosmic_backtest.prices import data_dir

FROZEN_ON = "2026-12-05"   # the rules were chosen on data up to this day; later trades are out of sample

# Each rule is {"rule": what it says, "why": the reason}. The figures in "why" come from re-running the
# 2008-2026 backtest with that one rule removed or changed (scratch ablation, 2026-12-05). The rules were picked
# on the same data, so they explain why a rule is there, not how much it will add from here on.
_R = lambda rule, why="": {"rule": rule, "why": why}

_VOL_RULE = ("The volatility multiplier is 20% divided by the index's volatility (how much it typically swings in "
             "a year, measured over the last 60 sessions), kept between 0.5x and 2x.")
_VOL_WHY = ("A rupee in a jumpy index moves the account more than a rupee in a calm one. The multiplier buys less of "
            "the jumpy one and more of the calm one, so each buy carries about the same risk. On a Rs 1 crore account "
            "a base buy of 5% is Rs 5 lakh; IT at 30% volatility gets 0.67x (Rs 3.3 lakh); Bank Nifty at 16% gets "
            "1.25x (Rs 6.25 lakh); any index at 20% gets exactly Rs 5 lakh. The 0.5x-2x limits stop a noisy estimate "
            "from producing a tiny or a huge buy.")

STRATEGIES = [
    {"id": "core", "kind": "account", "label": "Core (frozen)", "cfg": L.FINAL_STRATEGY, "rules": [
        _R("Trade only the 17 NSE indices that have a liquid ETF. In practice 6 trade: Bank Nifty, Fin Services, Metal, "
           "IT, Pharma and Healthcare, the only sectors the engine has given long calls.",
           "An index you can't buy through an ETF can't be traded with real money. Using all 37 indices also did "
           "worse: Sharpe 0.78 instead of 0.90, worst fall -26% instead of -13%."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is "
           "made. The window comes from the call's horizon, worked out with astronomy, never from prices.",
           "Only the long calls (Saturn, Rahu/Ketu and Jupiter cycles) beat random timing; the 1-month tactical "
           "calls earned about nothing. Allowing any length: Sharpe 0.86, worst fall -20%."),
        _R("The index closes 3% or more below the previous session's close, on a day inside the window before its "
           "last session.",
           "A bigger fall is a cheaper entry. Buying 2% falls: Sharpe 0.79; 1% falls: 0.74."),
        _R("Nifty 50 closes below its 200-day average that day.",
           "Sector dips bought while the whole market is weak recovered better than dips in a strong market. "
           "Without this filter: Sharpe 0.77, worst fall -18%."),
        _R("The sector's return over the last 126 sessions (about 6 months) trails Nifty 50's.",
           "It favours sectors that have lagged, which had more room to catch up while the call ran. This filter "
           "matters most: without it Sharpe drops to 0.69 and the worst fall more than doubles, to -32%."),
        _R("Buy at the next session's open.",
           "The fall is known only at the close, so an order placed then fills at the next open. Buying at the "
           "dip day's own close would use a price nobody could trade at."),
        _R("Size: 5% of the account (valued at the previous close) x the volatility multiplier, so each buy is "
           "2.5% to 10% of the account. " + _VOL_RULE,
           _VOL_WHY + " Without it: Sharpe 0.87, worst fall -15%."),
        _R("At most 25% of the account in any one index; one buy per index per day; never more than the cash "
           "available (no borrowing).",
           "Keeps one sector from taking over the account. Without the cap the worst fall is -22%. Bank Nifty and "
           "Fin Services always get the same calls, so between them they can reach 50%."),
        _R("Skip a buy that comes to less than 1% of the account after those limits.",
           "Too small to matter once costs are paid."),
        _R("Sell each buy at the close of its call's last trading day.",
           "That is where the call's view ends."),
        _R("Stop: if a close is 25% or more below a buy's entry price, sell that buy at the next open. The call "
           "stays open, so a later dip that passes the rules can buy again.",
           "Insurance for a call that is wrong in a crash. It changes little in the backtest (no stop: Sharpe "
           "0.89, worst fall -14%); a tighter 15% stop cut returns more than it cut risk."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "Core is about 80% in cash on average, so what the cash earns matters."),
    ]},
    {"id": "blended", "kind": "account", "label": "Blended (sized by the drop)", "cfg": L.BLENDED_STRATEGY, "rules": [
        _R("Trade only the 17 NSE indices that have a liquid ETF (in practice the same 6 as Core).",
           "Tradable with real money. All 37 indices: Sharpe 0.71 instead of 0.875, worst fall -32% instead of -18.5%."),
        _R("Wait for a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is made.",
           "Same as Core: only the long calls beat random timing. Any length: Sharpe 0.82, worst fall -28%."),
        _R("The index closes 1.5% or more below the previous session's close, on a day inside the window before "
           "its last session.",
           "Half of Core's 3%, so more dips trade and less money sits idle. The sizing rule below keeps small dips small."),
        _R("Base size grows with the fall: 2% of the account for a 3% fall, in proportion (1.5% buys 1%, 6% buys "
           "4%), and stops growing at a 9% fall (6%).",
           "Bigger falls are better entries, so they get more money. A flat 2% for every dip: Sharpe 0.82."),
        _R("Full size when both of Core's filters hold (Nifty 50 below its 200-day average, and the sector trailing "
           "Nifty 50 over 126 sessions); a quarter of the size otherwise.",
           "Keeps most of the filters' edge while still putting idle cash to work. Skipping those dips, as Core "
           "does: Sharpe 0.91 but only 25% invested. Buying them at full size: Sharpe 0.59, worst fall -39%."),
        _R("Then x the volatility multiplier, as in Core. The largest possible buy is 12% of the account. " + _VOL_RULE,
           _VOL_WHY + " It matters more here than in Core: without it Sharpe 0.79, worst fall -32%."),
        _R("Buy at the next session's open.",
           "The fall is known only at the close, so the next open is the first price you can trade at."),
        _R("At most 50% of the account in any one index; one buy per index per day; never more than the cash "
           "available. If two calls on the same index qualify the same day, the one that passes the filters "
           "wins, and its window decides when that buy is sold.",
           "Blended buys more often than Core, so its cap is looser; in the backtest it was rarely hit."),
        _R("Skip a buy that comes to less than 0.4% of the account after those limits.",
           "Too small to matter once costs are paid. Small dips that fail the filters usually fall under this, so in "
           "practice they don't trade."),
        _R("Sell each buy at the close of its call's last trading day.",
           "That is where the call's view ends."),
        _R("Stop: if a close is 25% or more below a buy's entry price, sell that buy at the next open. The call "
           "stays open, so a later dip can buy again.",
           "Without it: Sharpe 0.85, worst fall -23%."),
        _R("Idle cash sits in a liquid fund (6.5% a year assumed) and holdings earn a 1% a year dividend allowance. "
           "Costs: about 0.07% per buy and 0.06% + Rs 15 per sell.",
           "Blended is about two-thirds in cash on average, so what the cash earns matters."),
    ]},
]

_B = STRATEGIES[1]["rules"]
STRATEGIES.append({
    "id": "wide", "kind": "account", "label": "Blended + shorter calls (half size)", "cfg": L.WIDE_STRATEGY, "rules": [
        _R("Trade only the 17 NSE indices that have a liquid ETF. The shorter calls bring in up to 11 of them; "
           "Blended trades 6.",
           "Tradable with real money. The shorter-call rule applies to every index alike: limiting it to the indices "
           "that never got a long call would use hindsight, since that is known only from the full history. This "
           "strategy is Blended plus the shorter calls, so the figures in the other 'why' lines are Blended's."),
        _R("Long calls: a bullish HIGH or MEDIUM Cosmic call whose window runs at least 201 days from the day it is "
           "made buys at the sizes below.", _B[1]["why"]),
        _R("Shorter calls: a window of 32 to 200 days also buys, at half the size a long call would. In practice "
           "these are the engine's 6-month 'sustained' calls and some Mars calls; 1-month tactical calls (28-31 days) "
           "and Moon calls (0-2 days) stay out.",
           "Spreads the account across more sectors. Minimums of 3, 28, 32, 60, 100 and 150 days were tested: 3 and "
           "28 days are the same as no minimum, and 32 to 150 days give nearly the same result, because the engine "
           "issues almost no calls between 50 and 150 days. Half size was the middle ground: quarter size adds only "
           "about 50 buys in 18 years, full size cuts Sharpe to 0.84 and deepens the worst fall to -30%. None of them "
           "beat Blended itself (Sharpe 0.863 here against 0.875, worst fall -24% against -18.5%)."),
    ] + _B[2:7] + [
        _R("At most 50% of the account in any one index; one buy per index per day; never more than the cash "
           "available. If several calls qualify on one index the same day, a long call wins over a shorter one, then "
           "one that passes the filters; that call's window decides when the buy is sold.", _B[7]["why"]),
    ] + _B[8:],
})

# The Rs 1 lakh-per-dip family as the backtest tab runs it (12 variants), for the rules list there.
LAKH_RULES = [
    _R("Any bullish Cosmic call with a time window, of any length, on any of the 37 NSE indices (each from its "
       "launch date).",
       "The plainest test of the calls: do dips bought inside them beat the same dips bought at random times?"),
    _R("Variant: HIGH and MEDIUM calls, or HIGH only.",
       "Tests whether HIGH confidence is worth more. HIGH-only earned more per trade (8.5% against 7.0%) but no "
       "better Sharpe."),
    _R("The index closes 1% or more below the previous session's close, on a day inside the window before its last session."),
    _R("Buy Rs 1 lakh. Variant: one Rs 1 lakh buy for every open call on that index ('separate buckets'), or at "
       "most one per index per day however many calls are open ('max Rs 1 lakh per sector per day').",
       "Overlapping calls on one sector multiply buys under 'separate'; the cap tests whether piling in helps. It "
       "doesn't: the cap earned more per rupee (9.6% per trade against 7.0%)."),
    _R("Variant: buy at the dip day's close, the next open or the next close.",
       "The dip day's close is the theoretical best but can't be traded, because the fall is known only at that "
       "close; the live tab leaves it out. The next open is what a real order gets, and earned about the same."),
    _R("Sell all of a call's buys at the close of its window's last trading day. No stop, no market filter, no "
       "volatility sizing, no limit on capital.",
       "It measures the calls' raw timing, not portfolio management, so it needs a lot of capital (several crore "
       "at its peak). Core and Blended are the versions built to trade from a fixed account."),
]

# The explorer's Rs 1 lakh-per-dip strategies, live. Same-day-close fills are left out: the signal is known only
# at that close, so no order could have filled there. Next-day close is the market-on-close equivalent.
LAKH_CORES = {
    "all_separate": ("HIGH + MEDIUM calls, separate buckets", ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), False),
    "high_separate": ("HIGH calls only, separate buckets", ("HIGH CONFIDENCE",), False),
    "all_cap1L": ("HIGH + MEDIUM calls, max Rs 1 lakh per sector per day", ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), True),
    "high_cap1L": ("HIGH calls only, max Rs 1 lakh per sector per day", ("HIGH CONFIDENCE",), True),
}
LAKH_FILLS = {"nextopen": "next open", "next": "next close"}
for _c, (_lab, _confs, _cap) in LAKH_CORES.items():
    for _f, _flab in LAKH_FILLS.items():
        STRATEGIES.append({
            "id": "%s__%s" % (_c, _f), "kind": "lakh", "core": _c, "fill": _f, "confs": _confs, "cap": _cap,
            "label": "Rs 1 lakh per dip: %s, bought at the %s" % (_lab, _flab),
            "rules": [
                _R("Any bullish %s Cosmic call with a time window, of any length, on any of the 37 NSE indices "
                   "(each from its launch date)." % ("HIGH" if len(_confs) == 1 else "HIGH or MEDIUM"),
                   "HIGH-only calls earned more per trade (8.5% against 7.0%) but no better Sharpe." if len(_confs) == 1
                   else "The plainest test of the calls: every confidence the engine stands behind."),
                _R("The index closes 1% or more below the previous session's close, on a day inside the window "
                   "before its last session."),
                _R("Buy Rs 1 lakh at the %s; %s." % (
                    _flab, "at most one Rs 1 lakh buy per index per day, however many calls are open" if _cap
                    else "one Rs 1 lakh buy for every open call on that index"),
                   ("Overlapping calls don't pile into one sector; the cap earned more per rupee (9.6% per trade "
                    "against 7.0%)." if _cap else "Overlapping calls on one sector each buy, so a sector the engine "
                    "likes from several angles gets more money.") + " " +
                   ("The next open is the first price you can trade at once the fall is known at the close."
                    if _f == "nextopen" else "NSE's closing price is the average of the last half hour's trades, so buying through the "
                    "last half hour of the next session gets close to it.")),
                _R("Sell all of that call's buys at the close of its window's last trading day. No stop, no market "
                   "filter, no volatility sizing, no limit on capital.",
                   "It measures the calls' raw timing, so it needs a lot of capital: several crore at its peak in the "
                   "backtest. Some of the 37 indices have no liquid ETF."),
            ]})
STRATEGY_IDS = [x["id"] for x in STRATEGIES]

# NSE ETF tracking each index (secondary-source check, Dec 2026: confirm liquidity before trading)
ETF = {
    "NIFTY": "NIFTYBEES", "BANKNIFTY": "BANKBEES", "NIFTYJR": "JUNIORBEES", "CNXPSUBANK": "PSUBNKBEES",
    "NIFTYPVTBANK": "PVTBANIETF", "CNXIT": "ITBEES", "CNXPHARMA": "PHARMABEES", "NIFTY_IND_DEFENCE": "MODEFENCE",
    "CNXFMCG": "FMCGIETF", "CNXREALTY": "MOREALTY", "CNXMETAL": "METALIETF", "CNXAUTO": "AUTOBEES",
    "NIFTY_HEALTHCARE": "HEALTHIETF", "CNXFINANCE": "FINIETF", "NIFTY_FINSEREXBNK": "BFSI",
    "NIFTY_OIL_AND_GAS": "OILIETF", "CNX500": "MONIFTY500",
}


def live_dir():
    d = os.path.join(data_dir(), "dip_live")
    os.makedirs(d, exist_ok=True)
    return d


def _d(ts):
    return pd.Timestamp(ts).date().isoformat()


def _next_weekday(day):
    n = pd.Timestamp(day) + pd.Timedelta(days=1)
    while n.weekday() >= 5:
        n += pd.Timedelta(days=1)
    return n


# ---------------------------------------------------------------------------
# Tables and curves
# ---------------------------------------------------------------------------

def _series(eq, data):
    return pd.Series(eq, index=data["cal"]).iloc[data["first_t"] - 1:]


def year_rows(series):
    out = []
    names = list(series)
    s0 = series[names[0]]
    for y in sorted(set(s0.index.year)):
        prev = s0.index[s0.index.year < y]
        if not len(prev):
            continue
        row = {"year": int(y)}
        for k in names:
            s = series[k]
            row[k] = float(s[s.index.year == y].iloc[-1] / s[s.index.year < y].iloc[-1] - 1)
        out.append(row)
    return out


def month_returns(s):
    m = s.resample("ME").last()
    r = m / m.shift(1) - 1
    return {d.strftime("%Y-%m"): float(v) for d, v in r.dropna().items()}


def weekly_curves(series, exposure, data):
    last = data["cal"][-1]
    dates = pd.date_range(L.START, last, freq="W-FRI")
    if not len(dates) or dates[-1] != last:
        dates = dates.append(pd.DatetimeIndex([last]))
    out = {"dates": [d.date().isoformat() for d in dates]}
    for k, s in series.items():
        out[k] = [round(float(x) * 100, 3) for x in s.reindex(dates, method="ffill").values]  # growth of Rs 100
    ex = pd.Series(exposure, index=data["cal"]).reindex(dates, method="ffill").values
    out["exposure"] = [round(float(x), 4) for x in ex]
    return out


# ---------------------------------------------------------------------------
# One strategy
# ---------------------------------------------------------------------------

def strategy_report(data, market, spec, draws, log):
    cfg = spec["cfg"]
    cal, names, C = data["cal"], data["names"], data["C"]
    T, t0 = len(cal), data["first_t"]
    out = L.simulate(data, cfg, record=True)
    eq = out["equity"]
    m = L.metrics(eq, data)
    m.update(exposure=out["exposure"], buys=out["n_buys"],
             turnover_pa=out["turnover"] / ((T - t0) / L.SESSIONS))
    bh = {"nifty50": L.buy_and_hold(data, "NIFTY"), "nifty500": L.buy_and_hold(data, "CNX500")}
    bench = {k: L.metrics(v, data) for k, v in bh.items()}

    # forward period: sessions after the freeze day
    f_t = int(cal.searchsorted(pd.Timestamp(FROZEN_ON), side="right"))
    fwd = {"from": FROZEN_ON, "sessions": int(max(0, T - f_t))}
    if T - f_t >= 1:
        fwd["return"] = float(eq[-1] / eq[f_t - 1] - 1)
        fwd["nifty50"] = float(bh["nifty50"][-1] / bh["nifty50"][f_t - 1] - 1)
        fwd["nifty500"] = float(bh["nifty500"][-1] / bh["nifty500"][f_t - 1] - 1)
        fwd["max_dd"] = float((eq[f_t - 1:] / np.maximum.accumulate(eq[f_t - 1:]) - 1).min())

    series = {"strategy": _series(eq, data), "nifty50": _series(bh["nifty50"], data),
              "nifty500": _series(bh["nifty500"], data)}

    # trades
    S = out["selected"]
    stop = cfg.get("stop")
    skey = None if stop is None else "exitopen_s%d" % int(-stop * 100)
    buckets = data["buckets"]
    buy_cost = ds.cost_model(L.HS)[0](1.0)
    trades, opened = [], []
    for tr in out["trades"]:
        n = tr["n"]
        row = S.iloc[n]
        b = buckets[int(row["bucket"])]
        i = int(tr["col"])
        k = names[i]
        eq_before = eq[tr["fill_t"] - 1] * L.CAPITAL
        rec = {
            "fill_day": _d(cal[tr["fill_t"]]), "dip_day": _d(cal[int(row["t"])]), "index": k, "etf": ETF.get(k, ""),
            "dip": float(row["dip"]), "size_pct": float(tr["amt"] / eq_before), "mult": float(tr["mult"]),
            "full_size": bool(row["_core"]), "short_call": int(tr["wlen"]) < cfg.get("min_wlen", 0),
            "entry": float(tr["px"]), "window_end": b["window_end"],
            "window_days": int(tr["wlen"]), "driver": b.get("driver"), "target": b.get("target"),
            "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", ""),
            "forward": _d(cal[tr["fill_t"]]) > FROZEN_ON,
        }
        if tr["proceeds"] is not None:
            rec["exit_day"] = _d(cal[int(tr["exit_t"])])
            rec["ret"] = float(tr["proceeds"] / (tr["amt"] * (1 + buy_cost)) - 1)
            rec["exit_reason"] = "stop" if (skey and bool(row[skey]) and int(tr["exit_t"]) == int(row["exit_s%d" % int(-stop * 100)])) \
                else "window end"
            rec["hold_days"] = int((cal[int(tr["exit_t"])] - cal[tr["fill_t"]]).days)
        else:
            units = tr["amt"] / tr["px"]
            rec["exit_reason"] = "open"
            rec["ret"] = float(C[T - 1, i] / tr["px"] - 1)
            rec["weight"] = float(units * C[T - 1, i] / (eq[T - 1] * L.CAPITAL))
            rec["stop_level"] = float(tr["px"] * (1 + stop)) if stop is not None else None
            rec["hold_days"] = int((cal[T - 1] - cal[tr["fill_t"]]).days)
            opened.append(rec)
        trades.append(rec)

    closed = [t for t in trades if t["exit_reason"] != "open"]
    fills = pd.to_datetime(pd.Series([t["fill_day"] for t in trades])).sort_values()
    stats = {
        "buys": len(trades), "closed": len(closed),
        "win_rate": float(np.mean([t["ret"] > 0 for t in closed])) if closed else None,
        "avg_ret": float(np.mean([t["ret"] for t in closed])) if closed else None,
        "median_hold": float(np.median([t["hold_days"] for t in closed])) if closed else None,
        "episodes": int((fills.diff().dt.days.fillna(999) > 30).sum()) if len(fills) else 0,
        "months_active": int(fills.dt.to_period("M").nunique()) if len(fills) else 0,
        "indices": sorted({t["index"] for t in trades}),
    }

    # same filters, no Cosmic calls: best of the fixed holds (generous to the comparison)
    nocosmic = []
    for h in L.NOCOSMIC_HOLDS:
        c2 = dict(cfg, hold=h, nocosmic=True)
        for key in ("min_wlen", "conf", "short_w", "short_min"):
            c2.pop(key, None)
        o2 = L.simulate(data, c2, events=data["nocosmic"])
        m2 = L.metrics(o2["equity"], data)
        nocosmic.append({"hold": h, "buys": o2["n_buys"], "sharpe": m2["sharpe"], "cagr": m2["cagr"], "max_dd": m2["max_dd"]})

    # random timing: the same windows moved to random dates
    placebo = None
    if draws:
        rng = np.random.default_rng(23)
        sh = []
        for d in range(draws):
            o = L.simulate(data, cfg, events=L.placebo_events(data, market, rng, cfg))
            mm = L.metrics(o["equity"], data)
            sh.append(mm["sharpe"] if mm else 0.0)
            if (d + 1) % 25 == 0:
                log("%s: random timing %d/%d" % (spec["id"], d + 1, draws))
        sh = np.array(sh)
        placebo = {"draws": draws, "median": float(np.median(sh)), "p5": float(np.percentile(sh, 5)),
                   "p95": float(np.percentile(sh, 95)), "max": float(sh.max()),
                   "percentile": float(100 * (sh < m["sharpe"]).mean()),
                   "hist": np.histogram(sh, bins=24)[0].tolist(),
                   "hist_edges": [float(x) for x in np.histogram(sh, bins=24)[1]]}

    return {
        "id": spec["id"], "kind": "account", "label": spec["label"], "rules": spec["rules"],
        "cfg": {k: v for k, v in cfg.items()},
        "metrics": m, "benchmarks": bench, "forward": fwd, "stats": stats,
        "years": year_rows(series), "months": month_returns(series["strategy"]),
        "curves": weekly_curves(series, out["exposure_series"], data),
        "trades": trades, "open_positions": opened,
        "nocosmic": nocosmic, "placebo": placebo,
        "signal": next_signal(data, spec, out, opened),
    }


def next_signal(data, spec, out, opened):
    """What the rules say for the next session, from the last close. Sizes are % of the account."""
    cfg = spec["cfg"]
    cal, names, C, F = data["cal"], data["names"], data["C"], data["feats"]
    T = len(cal)
    t = T - 1
    last = cal[t]
    nxt = _next_weekday(last)
    nifty = names.index("NIFTY")
    nifty_below = not (bool(F["above200"][t, nifty]) and bool(F["has200"][t, nifty]))
    equity = out["equity"][t] * L.CAPITAL
    held_w = out["units"] * np.nan_to_num(C[t]) / equity
    cash_w = out["cash"] / equity
    gross_w = float(held_w.sum())
    b_rate = ds.cost_model(L.HS)[0](1.0)
    frac, dip = cfg.get("frac", 0.05), cfg.get("dip", -0.01)
    rows, actions = [], []
    for k in sorted(L.ETF17):  # column order, as the backtest processes same-day buys
        i = names.index(k)
        ret = float(C[t, i] / C[t - 1, i] - 1) if np.isfinite(C[t - 1, i]) and C[t - 1, i] else None
        wins = []
        for b in data["buckets"]:
            if b["index"] != k:
                continue
            if cfg.get("conf") == "high" and b["confidence"] != "HIGH CONFIDENCE":
                continue
            eff = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))
            end = pd.Timestamp(b["window_end"])
            if eff > last or end <= nxt:   # a buy must fill before the window's last session
                continue
            wlen = (end - eff).days
            is_long = wlen >= cfg.get("min_wlen", 0)
            if not is_long and not (cfg.get("short_w") and wlen >= cfg.get("short_min", 0)):
                continue
            wins.append({"end": b["window_end"], "days": wlen, "driver": b.get("driver"), "target": b.get("target"),
                         "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", ""), "long": is_long})
        wins.sort(key=lambda w: (w["long"], w["end"]), reverse=True)   # a long call wins, as in the backtest
        mom = F["mom_rel"][t, i]
        lagging = bool(np.isfinite(mom) and mom < 0) if cfg.get("mom") == "neg" else True
        regime_ok = nifty_below if cfg.get("regime") == "nifty_down" else True
        core = regime_ok and lagging
        vol = F["vol60"][t, i]
        row = {"index": k, "etf": ETF.get(k, ""), "close": float(C[t, i]), "ret": ret, "window": wins[0] if wins else None,
               "windows": len(wins), "lagging": lagging, "mom_rel": None if not np.isfinite(mom) else float(mom),
               "vol60": None if not np.isfinite(vol) else float(vol), "full_size": core, "held": float(held_w[i]),
               "trigger_close": float(C[t, i] * (1 + dip)), "action": None}
        if wins and ret is not None and ret <= dip and (core or cfg.get("tier_w")):
            mult = 1.0 if core else float(cfg.get("tier_w"))
            short_call = not wins[0]["long"]
            if short_call:
                mult *= float(cfg["short_w"])
            if cfg.get("prop"):
                mult *= float(np.clip((ret / cfg.get("prop_ref", -0.03)) ** cfg["prop"], 0, cfg.get("prop_cap", 3.0)))
            if cfg.get("voltarget"):
                v = 0.2 if not np.isfinite(vol) else vol
                mult *= float(np.clip(0.20 / max(v, 0.05), 0.5, 2.0))
            amt = frac * mult
            amt = min(amt, cfg.get("sec_cap", 0.25) - held_w[i], cfg.get("gross_cap", 1.0) - gross_w, cash_w / (1 + b_rate))
            if amt >= 0.2 * frac:
                row["action"] = {"type": "BUY", "size_pct": float(amt), "when": "next open", "full_size": core,
                                 "short_call": short_call}
                actions.append({"type": "BUY", "index": k, "etf": ETF.get(k, ""), "size_pct": float(amt),
                                "dip": ret, "full_size": core, "short_call": short_call})
                held_w[i] += amt
                gross_w += amt
                cash_w -= amt * (1 + b_rate)
            else:
                row["action"] = {"type": "SKIP", "why": "sector or account limit reached"}
        rows.append(row)
    for p in opened:  # exits due at the next session
        i = names.index(p["index"])
        if p.get("stop_level") is not None and C[t, i] <= p["stop_level"]:
            actions.append({"type": "SELL", "index": p["index"], "etf": p["etf"], "why": "stop: closed 25% below entry",
                            "when": "next open", "weight": p["weight"]})
        elif pd.Timestamp(p["window_end"]) < _next_weekday(nxt):   # the next session is the window's last
            actions.append({"type": "SELL", "index": p["index"], "etf": p["etf"], "why": "window ends",
                            "when": "at the close on %s" % _d(nxt), "weight": p["weight"]})
    return {"as_of": _d(last), "next_session": _d(nxt), "nifty_below_200dma": nifty_below,
            "invested": float(held_w.sum()), "cash": float(cash_w), "actions": actions, "rows": rows}


def lakh_report(spec, buckets, market):
    """A Rs 1 lakh-per-dip strategy: summary, open lots, trades since the freeze, next-session signal."""
    trades, _ = ds.simulate(buckets, market, mode=spec["fill"], half_spread=L.HS, cap_per_index_day=spec["cap"])
    last = market.last_day
    nxt = _next_weekday(last)
    for t in trades:
        t["etf"] = ETF.get(t["index"], "")
        t["forward"] = t["buy_day"] > FROZEN_ON
        b = buckets[t["bucket"]]
        t["window_end"], t["driver"] = b["window_end"], b.get("driver")
        if t["open"]:
            t["now_px"] = float(market.closes[t["index"]].iloc[-1])
            t["value"] = ds.BUY_AMOUNT / t["buy_px"] * t["now_px"]
            t["ret"] = float(t["value"] / t["invested"] - 1)
    summary = ds.summarize(trades)
    open_lots = [t for t in trades if t["open"]]
    fwd = [t for t in trades if t["forward"]]
    closed = sorted([t for t in trades if not t["open"]], key=lambda t: t["exit_day"])

    # next session: Rs 1 lakh per open window (or per index, with the cap) on a close down 1%+
    conf_ok = set(spec["confs"])
    rows, actions = {}, []
    for b in buckets:
        k = b["index"]
        if b["confidence"] not in conf_ok or k not in market.closes:
            continue
        eff = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[k])
        end = pd.Timestamp(b["window_end"])
        if eff > last or end <= nxt:   # a buy must fill before the window's last session
            continue
        r = market.daily_return(k)
        ret = float(r.iloc[-1]) if len(r) and r.index[-1] == last and np.isfinite(r.iloc[-1]) else None
        c = float(market.closes[k].iloc[-1])
        row = rows.setdefault(k, {"index": k, "etf": ETF.get(k, ""), "close": c, "ret": ret, "windows": 0, "window": None,
                                  "trigger_close": c * (1 + ds.DIP)})
        row["windows"] += 1
        w = {"end": b["window_end"], "days": int((end - eff).days), "driver": b.get("driver"),
             "confidence": (b.get("confidence") or "").replace(" CONFIDENCE", "")}
        if row["window"] is None or w["end"] > row["window"]["end"]:
            row["window"] = w
    for k, row in sorted(rows.items()):
        row["action"] = None
        if row["ret"] is not None and row["ret"] <= ds.DIP:
            n = 1 if spec["cap"] else row["windows"]
            row["action"] = {"type": "BUY", "lots": n}
            actions.append({"type": "BUY", "index": k, "etf": row["etf"], "lots": n, "amount": n * ds.BUY_AMOUNT,
                            "dip": row["ret"], "when": "at the " + LAKH_FILLS[spec["fill"]]})
    ends = {}
    for t in open_lots:   # lots of a call whose window's last session is the next one are sold at that close
        if pd.Timestamp(t["window_end"]) < _next_weekday(nxt):
            e = ends.setdefault((t["index"], t["window_end"]), {"type": "SELL", "index": t["index"], "etf": t["etf"], "lots": 0,
                                                                 "why": "window ends", "when": "at the close on %s" % _d(nxt)})
            e["lots"] += 1
    actions += list(ends.values())
    held = {}
    for t in open_lots:
        held[t["index"]] = held.get(t["index"], 0) + 1
    for k, row in rows.items():
        row["held_lots"] = held.get(k, 0)

    value = sum(t["value"] for t in open_lots)
    cost = sum(t["invested"] for t in open_lots)
    fwd_pnl = sum((t["proceeds"] - t["invested"]) if not t["open"] else (t["value"] - t["invested"]) for t in fwd)
    keep = ("bucket", "index", "etf", "buy_day", "buy_px", "exit_day", "exit_px", "invested", "ret", "open", "forward",
            "window_end", "driver", "confidence", "now_px")

    def slim(ts):
        return [{k: t.get(k) for k in keep} for t in ts]

    recent = closed[-60:][::-1]
    return {
        "id": spec["id"], "kind": "lakh", "label": spec["label"], "rules": spec["rules"], "core": spec["core"],
        "fill": spec["fill"], "summary": summary,
        "open": {"lots": len(open_lots), "cost": cost, "value": value, "pnl": value - cost},
        "forward": {"from": FROZEN_ON, "buys": len(fwd), "closed": sum(1 for t in fwd if not t["open"]),
                    "invested": sum(t["invested"] for t in fwd), "pnl": fwd_pnl},
        "open_positions": slim(sorted(open_lots, key=lambda t: t["buy_day"], reverse=True)),
        "trades": slim(sorted(fwd, key=lambda t: t["buy_day"], reverse=True)) + slim([t for t in recent if not t["forward"]]),
        "signal": {"as_of": _d(last), "next_session": _d(nxt), "actions": actions,
                   "rows": sorted(rows.values(), key=lambda r: r["index"])},
    }


# ---------------------------------------------------------------------------
# Which strategy is being forward tested
# ---------------------------------------------------------------------------

def read_active():
    cfg = read_json(os.path.join(live_dir(), "config.json"), {}) or {}
    if cfg.get("active") not in STRATEGY_IDS:
        cfg = {"active": "core", "history": [{"id": "core", "from": FROZEN_ON, "set_at": None}]}
    return cfg


def set_active(sid):
    if sid not in STRATEGY_IDS:
        raise ValueError("unknown strategy")
    cfg = read_active()
    if cfg["active"] != sid:
        cfg["active"] = sid
        ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        cfg.setdefault("history", []).append({"id": sid, "from": ist.date().isoformat(), "set_at": time.time()})
        write_json(os.path.join(live_dir(), "config.json"), cfg)
    return cfg


# ---------------------------------------------------------------------------
# The refresh job
# ---------------------------------------------------------------------------

def append_signal_log(res):
    path = os.path.join(live_dir(), "signal_log.jsonl")
    active = read_active()["active"]
    seen = set()
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    seen.add((r["strategy"], r["as_of"]))
                except Exception:
                    continue
    with open(path, "a", encoding="utf-8") as f:
        for s in res["strategies"]:
            sig = s["signal"]
            if (s["id"], sig["as_of"]) in seen or sig["as_of"] <= FROZEN_ON:
                continue
            f.write(json.dumps(_clean({"strategy": s["id"], "as_of": sig["as_of"], "logged_at": time.time(),
                                       "trigger": res.get("trigger"), "active": s["id"] == active,
                                       "nifty_below_200dma": sig.get("nifty_below_200dma"), "actions": sig["actions"]})) + "\n")


def read_signal_log(limit=3000):
    path = os.path.join(live_dir(), "signal_log.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    return rows[-limit:][::-1]


def fresh_prices(log):
    """Re-download the traded indices now (the scheduled run must see today's close even if the cache is from
    this morning). Falls back to the usual 18-hour rule if TradingView fails; a failed index keeps its cache."""
    try:
        got = dip_prices.fetch_all(refresh=True, log=log, tickers=L.ETF17)
        log("re-downloaded %d of %d traded indices" % (len(got), len(L.ETF17)))
    except Exception as e:
        log("fresh price download failed, using the cache: %s" % e)
    refresh_prices(log)


def execute(draws=200, workers=None, log=print, fresh=False, trigger="manual"):
    d = live_dir()
    status = Status(d)
    workers = workers or max(1, min(6, (os.cpu_count() or 2) - 1))
    t0 = time.time()
    status.update(state="running", progress=1, message="Updating index prices", started_at=t0, error=None,
                  draws=draws, trigger=trigger)
    try:
        if fresh:
            fresh_prices(log)
        else:
            refresh_prices(log)
        status.update(progress=10, message="Checking the engine replay")
        ensure_replay(status, log, workers)
        status.update(progress=40, message="Building events from the engine replay")
        data = L.prepare(refresh=True, log=log)
        market = ds.Market(dip_prices.load_closes(), opens=dip_prices.load_opens())
        reports = []
        acct = [x for x in STRATEGIES if x["kind"] == "account"]
        for n, spec in enumerate(acct):
            status.update(progress=45 + int(42 * n / len(acct)), message="%s: backtest and %d random-timing draws (%ds)"
                          % (spec["label"], draws, time.time() - t0))
            reports.append(strategy_report(data, market, spec, draws, log))
        status.update(progress=88, message="Rs 1 lakh-per-dip strategies (%ds)" % (time.time() - t0))
        bucket_sets = {}
        for spec in (x for x in STRATEGIES if x["kind"] == "lakh"):
            if spec["confs"] not in bucket_sets:
                bucket_sets[spec["confs"]] = ds.build_buckets(ds.load_bullish_days(confidences=spec["confs"]))[0]
            reports.append(lakh_report(spec, bucket_sets[spec["confs"]], market))
        res = _clean({
            "generated_at": time.time(), "prices_last_day": _d(data["cal"][-1]), "frozen_on": FROZEN_ON,
            "lakh_rules": LAKH_RULES,
            "engine_replay": os.path.basename(ds.replay_file()), "capital": L.CAPITAL, "cash_rate": L.CASH_RATE,
            "div_yield": L.DIV_YIELD, "draws": draws, "trigger": trigger, "strategies": reports,
        })
        write_json(os.path.join(d, "latest.json"), res)
        append_signal_log(res)
        status.update(state="complete", progress=100, finished_at=time.time(),
                      message="Complete in %ds" % int(time.time() - t0))
        log("complete in %ds" % int(time.time() - t0))
        return res
    except Exception as e:
        log("FAILED: %s: %s" % (type(e).__name__, e))
        log(traceback.format_exc())
        status.update(state="error", error="%s: %s" % (type(e).__name__, e), finished_at=time.time(), message="Failed")
        raise


def main(argv=None):
    p = argparse.ArgumentParser(description="Cosmic dip account strategies: backtest to the latest close + signal")
    p.add_argument("--draws", type=int, default=200)
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--fresh-prices", action="store_true", help="re-download the traded indices first")
    p.add_argument("--trigger", default="manual", help="manual or schedule (shown on the page)")
    args = p.parse_args(argv)

    def log(m):
        print("DIP_LIVE: %s" % str(m).encode("ascii", "replace").decode("ascii"), file=sys.stderr, flush=True)

    execute(draws=args.draws, workers=args.workers, log=log, fresh=args.fresh_prices, trigger=args.trigger)
    return 0


if __name__ == "__main__":
    sys.exit(main())
