"""
dip_runner.py - one full run of the Cosmic dip-buy strategy for the admin page.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_runner --draws 200
    (the admin page starts the same module as a child process with --run-dir)

What a run produces (run_dir/results.json, plus a workbook):
  * 12 variants = 4 strategies x 3 fill timings
      strategies: all calls / HIGH only  x  separate buckets / max Rs 1 lakh per sector per day
      fills:      same-day close / next-day open / next-day close
  * per variant: trade metrics (avg capital and return per trade, wins and losses, payoff, Sharpe,
    XIRR, peak and average capital, max drawdown), month and year tables, sector breakup, the
    random-timing control (overall and per sector), the every-dip benchmark (same sectors, same
    holding period, same fill, no cosmic signal), and the same buys made in Nifty 50 / Nifty 500
  * global benchmarks: buy every 1% dip in all 37 indices and hold to today; Nifty 50 and Nifty 500
    buy and hold; a cost-sensitivity table
  * equity curves (weekly): growth of Rs 100 (time-weighted), cumulative profit, capital deployed

Before computing, the run refreshes the TradingView index prices if they are more than 18 hours old or
lack the latest weekday's close (keeping the cache if TradingView fails; today's bar is left out until it
carries NSE's official close, see dip_prices) and replays any NSE trading day the engine-replay cache does
not have yet, so results run to the latest close. The engine replay is the same one the engine
backtest uses (agents/cosmic_backtest/replay.py): 08:00 IST, timestamp only, tape off.

Status goes to run_dir/status.json for the admin page to poll.
"""

import argparse
import datetime
import json
import os
import sys
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, as_completed, wait

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_prices, dip_report as rp, dip_strategy as ds
from agents.cosmic_backtest.prices import data_dir

HS = 0.0005
RF = 0.065
START = pd.Timestamp("2008-01-01")
CORES = {
    "all_separate": {"label": "Flat Rs 1L · HIGH + MEDIUM calls · one buy per call", "confs": ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), "cap": False},
    "high_separate": {"label": "Flat Rs 1L · HIGH calls · one buy per call", "confs": ("HIGH CONFIDENCE",), "cap": False},
    "all_cap1L": {"label": "Flat Rs 1L · HIGH + MEDIUM calls · one buy per index a day", "confs": ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), "cap": True},
    "high_cap1L": {"label": "Flat Rs 1L · HIGH calls · one buy per index a day", "confs": ("HIGH CONFIDENCE",), "cap": True},
}
FILLS = {"close": "Same close", "nextopen": "Next open", "next": "Next close"}


# ---------------------------------------------------------------------------
# Run bookkeeping (mirrors runner.py's layout for the engine backtest)
# ---------------------------------------------------------------------------

def runs_dir():
    d = os.path.join(data_dir(), "dip_runs")
    os.makedirs(d, exist_ok=True)
    return d


def new_run_id():
    return datetime.datetime.now().strftime("dip_%Y%m%d_%H%M%S")


def run_path(run_id):
    if not run_id or any(c in run_id for c in "/\\.") or not run_id.startswith("dip_"):
        raise ValueError("bad run id")
    return os.path.join(runs_dir(), run_id)


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, default=_jsonable, allow_nan=False)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _jsonable(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, (pd.Timestamp, datetime.date)):
        return o.isoformat()[:10]
    return str(o)


def _clean(obj):
    """Replace NaN/inf with None recursively so the JSON is strict."""
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (float, np.floating)):
        return float(obj) if np.isfinite(obj) else None
    if isinstance(obj, np.integer):
        return int(obj)
    return obj


def list_runs():
    out = []
    for name in sorted(os.listdir(runs_dir()), reverse=True):
        d = os.path.join(runs_dir(), name)
        st = read_json(os.path.join(d, "status.json"))
        if not name.startswith("dip_") or not os.path.isdir(d) or st is None:
            continue
        cfg = read_json(os.path.join(d, "config.json"), {}) or {}
        out.append({"run_id": name, "status": st, "config": cfg,
                    "has_results": os.path.exists(os.path.join(d, "results.json"))})
    return out


class Status:
    def __init__(self, run_dir):
        self.path = os.path.join(run_dir, "status.json")
        self.data = read_json(self.path, {}) or {}

    def update(self, **kw):
        self.data.update(kw)
        self.data["updated_at"] = time.time()
        write_json(self.path, self.data)


# ---------------------------------------------------------------------------
# Inputs: prices and engine replay, brought up to date
# ---------------------------------------------------------------------------

def refresh_prices(log):
    p = os.path.join(dip_prices.cache_dir(), "NIFTY.csv")
    # stale after 18 hours, or while the cache lacks the latest weekday's close (a download before 16:00 IST, or
    # before TradingView had NSE's official close, left it out; on an NSE holiday this downloads again harmlessly)
    stale = (not os.path.exists(p)) or (time.time() - os.path.getmtime(p) > 18 * 3600)
    if not stale:
        nifty = dip_prices.load_closes(["NIFTY"]).get("NIFTY")
        stale = nifty is None or not len(nifty) or nifty.index[-1].date() < dip_prices.last_final_close().date()
    missing = [t for t in dip_prices.TV_INDICES if not os.path.exists(os.path.join(dip_prices.cache_dir(), "%s.csv" % t))]
    if stale or missing:
        log("refreshing TradingView index prices (stale=%s, missing=%d)" % (stale, len(missing)))
        try:
            dip_prices.fetch_all(refresh=stale, log=log)
        except Exception as e:  # keep the cache rather than fail the run
            log("price refresh failed, using cached prices: %s" % e)
    if not os.path.exists(p):
        raise RuntimeError("no Nifty 50 price history (TradingView unreachable and nothing cached)")


def ensure_replay(status, log, workers):
    from agents.cosmic_backtest import replay
    closes = dip_prices.load_closes(["NIFTY"])["NIFTY"]
    days = [d.date() for d in closes.index if d >= START]
    cache = replay.ReplayCache(os.path.join(data_dir(), "replay_cache"), replay.engine_version())
    todo = [d for d in days if cache.get(d) is None]
    log("engine replay: %d of %d days cached, %d to replay" % (len(days) - len(todo), len(days), len(todo)))
    if not todo:
        return
    chunks = [todo[i:i + 60] for i in range(0, len(todo), 60)]
    done = 0
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(replay._worker_replay, (c, False, False)) for c in chunks]
        for f in as_completed(futs):
            items = f.result()
            cache.put_many(items)
            done += len(items)
            status.update(progress=10 + int(30 * done / len(todo)),
                          message="Replaying the engine: %d of %d new days (%ds)" % (done, len(todo), time.time() - t0))


# ---------------------------------------------------------------------------
# Curves and per-variant computation
# ---------------------------------------------------------------------------

def book(trades, market):
    """(capital outstanding, daily P&L) incl. open positions marked to market (they are never sold)."""
    if not trades:
        z = pd.Series(0.0, index=market.calendar)
        return z, z
    closed = [t for t in trades if not t["open"]]
    opened = [t for t in trades if t["open"]]
    cap, pnl = rp.daily_book(closed, market) if closed else (None, None)
    if opened:
        # an open position is held to the end: treat its "exit" as a day after the last close
        far = (market.last_day + pd.Timedelta(days=1)).date().isoformat()
        oc, op = rp.daily_book([dict(t, exit_day=far, proceeds=t["proceeds"]) for t in opened],
                               _ExtMarket(market))
        oc, op = oc.reindex(market.calendar.union(oc.index)), op.reindex(market.calendar.union(op.index))
        if cap is None:
            cap, pnl = oc.fillna(0.0), op.fillna(0.0)
        else:
            idx = cap.index.union(oc.index)
            cap = cap.reindex(idx).fillna(0.0) + oc.reindex(idx).fillna(0.0)
            pnl = pnl.reindex(idx).fillna(0.0) + op.reindex(idx).fillna(0.0)
    cap = cap[cap.index <= market.last_day]
    pnl = pnl[pnl.index <= market.last_day]
    return cap, pnl


class _ExtMarket:
    """Market view with one extra (future) calendar day, so open positions are never 'sold' in-sample."""

    def __init__(self, m):
        self.closes = m.closes
        self.calendar = m.calendar.append(pd.DatetimeIndex([m.last_day + pd.Timedelta(days=1)]))


def twr(cap, pnl):
    prev = cap.shift(1)
    r = pd.Series(0.0, index=cap.index)
    live = prev > 1.0
    r[live] = pnl[live] / prev[live]
    return 100.0 * (1.0 + r).cumprod()


def max_drawdown(level):
    peak = level.cummax()
    return float((level / peak - 1.0).min())


def weekly(series, dates):
    s = series.sort_index()
    s = s[~s.index.duplicated(keep="last")]
    return s.reindex(s.index.union(dates)).ffill().reindex(dates).fillna(0.0 if s.empty else s.iloc[0])


def same_days_in(trades, market, idx_key, mode):
    """The same buys (dates, amounts, holding) made in a broad index instead of the sector."""
    s = market.closes[idx_key]
    o = market.opens.get(idx_key)
    _, sell_cost = ds.cost_model(HS)
    out = []
    idx = s.index
    for t in trades:
        b, e = pd.Timestamp(t["buy_day"]), pd.Timestamp(t["exit_day"])
        bi = idx.searchsorted(b, side="right") - 1   # last session on or before
        ei = idx.searchsorted(e, side="right") - 1
        if bi < 0 or ei < 0:
            continue
        bday, eday = idx[bi], idx[ei]
        px = float(o.loc[bday]) if (mode == "nextopen" and o is not None and bday in o.index) else float(s.loc[bday])
        gross = ds.BUY_AMOUNT / px * float(s.loc[eday])
        proceeds = gross if t["open"] else gross - sell_cost(gross)
        out.append({"index": idx_key, "buy_day": bday.date().isoformat(), "buy_px": px,
                    "exit_day": eday.date().isoformat(), "exit_px": float(s.loc[eday]),
                    "invested": t["invested"], "proceeds": proceeds, "ret": proceeds / t["invested"] - 1,
                    "open": t["open"]})
    return out


def sector_rows(closed, results_rows, bench_df, ctrl):
    t = pd.DataFrame(closed)
    t["pnl"] = t["proceeds"] - t["invested"]
    t["hold"] = (pd.to_datetime(t["exit_day"]) - pd.to_datetime(t["buy_day"])).dt.days
    r = pd.DataFrame(results_rows)
    bench = bench_df.set_index("index") if len(bench_df) else pd.DataFrame()
    rows = []
    for idx, g in t.groupby("index"):
        flows = [(pd.Timestamp(d), -a) for d, a in zip(g["buy_day"], g["invested"])] + \
                [(pd.Timestamp(d), a) for d, a in zip(g["exit_day"], g["proceeds"])]
        c = np.array(ctrl.get(idx, []))
        nb = int(((r["status"] == "closed") & (r["index"] == idx) & (r["buys"] > 0)).sum())
        wins = g["ret"][g["ret"] > 0]
        losses = g["ret"][g["ret"] <= 0]
        b = bench.loc[idx] if idx in bench.index else None
        rows.append({
            "index": idx, "calls_that_bought": nb, "buys": int(len(g)), "invested": float(g["invested"].sum()),
            "pnl": float(g["pnl"].sum()), "avg_return": float(g["ret"].mean()), "median_return": float(g["ret"].median()),
            "win_rate": float((g["ret"] > 0).mean()), "wins": int(len(wins)), "losses": int(len(losses)),
            "avg_win": float(wins.mean()) if len(wins) else None, "avg_loss": float(losses.mean()) if len(losses) else None,
            "avg_hold_days": float(g["hold"].mean()), "xirr": ds.xirr(flows), "first_buy": g["buy_day"].min(),
            "everydip_avg_return": None if b is None else b["everydip_avg_return"],
            "edge_vs_everydip": None if b is None else b["edge"],
            "random_median": float(np.median(c)) if len(c) else None,
            "random_percentile": float((c < g["ret"].mean()).mean() * 100) if len(c) else None,
        })
    return sorted(rows, key=lambda x: -x["pnl"])


# Groups for the "by call window length" breakdown. Window length is known the day the call is made, so it is a
# fair way to split the calls. Holding period depends on when the dip came inside the window (after the fact),
# so its groups describe the result rather than offer a rule.
WINDOW_BINS = [(-10, 3, "0-3 days (Moon sign)"), (4, 35, "4-35 days (~1 month)"), (36, 100, "36-100 days"),
               (101, 200, "101-200 days (~6 months)"), (201, 400, "201-400 days"), (401, 10 ** 6, "Over 400 days")]
HOLD_BINS = [(-10, 30, "Up to 30 days"), (31, 90, "31-90 days"), (91, 180, "91-180 days"),
             (181, 365, "181-365 days"), (366, 10 ** 6, "Over 1 year")]


def window_days(b):
    """Calendar days from the call's first tradeable day to its window end."""
    start = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))
    return (pd.Timestamp(b["window_end"]) - start).days


def bin_label(x, bins):
    for lo, hi, name in bins:
        if lo <= x <= hi:
            return name
    return None


def hold_days(t):
    return (pd.Timestamp(t["exit_day"]) - pd.Timestamp(t["buy_day"])).days


def group_rows(closed, results_rows, market, fill, key_fn, bins, rand, with_calls):
    """One row per group: strategy stats, every-dip benchmark matched to the group, random-timing rank."""
    by_call = {r["id"]: r for r in results_rows}
    groups = {}
    for t in closed:
        groups.setdefault(key_fn(t), []).append(t)
    calls = {}
    if with_calls:
        for r in results_rows:
            if r["status"] == "closed":
                c = calls.setdefault(key_fn({"bucket": r["id"]}), [0, 0])
                c[0] += 1
                c[1] += r["buys"] > 0
    rows = []
    for _, _, name in bins:
        g = groups.get(name)
        if not g:
            continue
        r = np.array([t["ret"] for t in g])
        holds = np.array([hold_days(t) for t in g])
        pnl = float(sum(t["proceeds"] - t["invested"] for t in g))
        ev_avg, _ = rp.matched_hold_benchmark(g, market, mode=fill)
        # how much the group leans on its best calls
        per_call = {}
        for t in g:
            per_call[t["bucket"]] = per_call.get(t["bucket"], 0.0) + t["proceeds"] - t["invested"]
        ranked = sorted(per_call.items(), key=lambda kv: -kv[1])
        top_id, top_pnl = ranked[0]
        rest = [t for t in g if t["bucket"] != top_id]
        edge_ex_top = None
        if len(rest) >= 20:
            ev_rest, _ = rp.matched_hold_benchmark(rest, market, mode=fill)
            edge_ex_top = float(np.mean([t["ret"] for t in rest]) - ev_rest)
        tb = by_call.get(top_id, {})
        flows = [(pd.Timestamp(t["buy_day"]), -t["invested"]) for t in g] + \
                [(pd.Timestamp(t["exit_day"]), t["proceeds"]) for t in g]
        rd = np.array(rand.get(name, []))
        row = {
            "group": name, "buys": len(g), "avg_return": float(r.mean()), "median_return": float(np.median(r)),
            "win_rate": float((r > 0).mean()), "avg_hold_days": float(holds.mean()), "pnl": pnl,
            # annualising a few days' return gives absurd numbers, so XIRR only where holds are a month or more
            "xirr": ds.xirr(flows) if holds.mean() >= 30 and len(g) >= 30 else None,
            "everydip_avg_return": ev_avg, "edge_vs_everydip": float(r.mean() - ev_avg),
            "random_median": float(np.median(rd)) if len(rd) else None,
            "random_percentile": float((rd < r.mean()).mean() * 100) if len(rd) else None,
            "random_draws": int(len(rd)),
            "top3_share_of_pnl": float(sum(v for _, v in ranked[:3]) / pnl) if pnl > 0 else None,
            "edge_without_top_call": edge_ex_top,
            "top_call": {"index": tb.get("index"), "signal_day": tb.get("signal_day"), "window_end": tb.get("window_end"),
                         "rule": tb.get("window_rule"), "buys": sum(1 for t in g if t["bucket"] == top_id), "pnl": top_pnl},
        }
        if with_calls:
            row["calls"], row["calls_that_bought"] = calls.get(name, [0, 0])
        rows.append(row)
    total = sum(x["pnl"] for x in rows)
    for x in rows:
        x["share_of_pnl"] = x["pnl"] / total if total else None
    return rows


def run_variant(args):
    core, fill, draws, buckets, skipped = args
    cfg = CORES[core]
    market = ds.Market(dip_prices.load_closes(), opens=dip_prices.load_opens())
    trades, results = ds.simulate(buckets, market, mode=fill, half_spread=HS, cap_per_index_day=cfg["cap"])
    closed = [t for t in trades if not t["open"]]
    opened = [t for t in trades if t["open"]]

    cap_c, pnl_c = rp.daily_book(closed, market)
    stats = rp.trade_stats(closed, cap_c, pnl_c)
    cap_a, pnl_a = book(trades, market)
    curve = twr(cap_a, pnl_a)
    stats["max_drawdown"] = max_drawdown(curve)
    stats["open_buys"] = len(opened)
    stats["open_invested"] = sum(t["invested"] for t in opened)
    stats["open_mtm_pnl"] = sum(t["proceeds"] - t["invested"] for t in opened)
    stats["calls"] = int(sum(1 for r in results if r["status"] == "closed"))
    stats["calls_that_bought"] = int(sum(1 for r in results if r["status"] == "closed" and r["buys"] > 0))

    # every-dip benchmark (no cosmic signal)
    ev_avg, ev_df, ev_trades = rp.matched_hold_benchmark(closed, market, mode=fill, return_trades=True)
    ev_cap, ev_pnl = rp.daily_book(ev_trades, market)
    ev_stats = rp.trade_stats(ev_trades, ev_cap, ev_pnl)
    ev_stats["max_drawdown"] = max_drawdown(twr(ev_cap, ev_pnl))
    stats["everydip_same_sectors_avg_return"] = ev_avg
    stats["edge_vs_everydip"] = stats["avg_return_per_trade"] - ev_avg

    # random-timing control (same offset per sector), overall and per sector
    used = [r for r in results if r["status"] == "closed"]
    wlen = {b["id"]: window_days(b) for b in buckets}
    groupers = {"window": lambda t: bin_label(wlen[t["bucket"]], WINDOW_BINS),
                "hold": lambda t: bin_label(hold_days(t), HOLD_BINS)}
    pl = ds.placebo(used, market, fill, HS, draws=draws, cap_per_index_day=cfg["cap"], method="shift", per_index=True,
                    groupers=groupers)
    grand = {"window": {}, "hold": {}}
    for p in pl:
        for gname, means in p[4].items():
            for lbl, m in means.items():
                grand[gname].setdefault(lbl, []).append(m)
    mtr = np.array([p[1] for p in pl if p[1] is not None])
    ctrl = {}
    for p in pl:
        for k, v in p[3].items():
            ctrl.setdefault(k, []).append(v)
    random = {"draws": int(len(mtr)), "median": float(np.median(mtr)), "p05": float(np.percentile(mtr, 5)),
              "p95": float(np.percentile(mtr, 95)),
              "percentile": float((mtr < stats["avg_return_per_trade"]).mean() * 100)}

    # the same buys made in Nifty 50 / Nifty 500
    same = {}
    for key, label in (("NIFTY", "n50"), ("CNX500", "n500")):
        st = same_days_in(trades, market, key, fill)
        stc = [t for t in st if not t["open"]]
        c, p = book(st, market)
        same[label] = {"avg_return": float(np.mean([t["ret"] for t in stc])) if stc else None,
                       "pnl": float(sum(t["proceeds"] - t["invested"] for t in stc)),
                       "win_rate": float(np.mean([t["ret"] > 0 for t in stc])) if stc else None,
                       "curve_pnl": p.cumsum(), "curve_twr": twr(c, p)}

    return {
        "id": "%s__%s" % (core, fill), "core": core, "fill": fill,
        "label": "%s · buys %s" % (cfg["label"], FILLS[fill].lower()),
        "stats": stats, "random": random,
        "everydip": {"avg_return": ev_avg, "stats": ev_stats},
        "same_days": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("curve")} for k, v in same.items()},
        "monthly": rp.period_table(closed, cap_c, "M").to_dict("records"),
        "yearly": rp.period_table(closed, cap_c, "Y").to_dict("records"),
        "sectors": sector_rows(closed, results, ev_df, ctrl),
        "groups": {
            "window": group_rows(closed, results, market, fill, groupers["window"], WINDOW_BINS, grand["window"], True),
            "hold": group_rows(closed, results, market, fill, groupers["hold"], HOLD_BINS, grand["hold"], False),
        },
        "skipped_calls": skipped,
        "_curves": {"strategy_twr": curve, "strategy_pnl": pnl_a.cumsum(), "strategy_cap": cap_a,
                    "everydip_twr": twr(ev_cap, ev_pnl), "everydip_pnl": ev_pnl.cumsum(), "everydip_cap": ev_cap,
                    "n50_same_pnl": same["n50"]["curve_pnl"], "n500_same_pnl": same["n500"]["curve_pnl"],
                    "n50_same_twr": same["n50"]["curve_twr"], "n500_same_twr": same["n500"]["curve_twr"]},
    }


def global_benchmarks(market):
    """Buy every 1% dip in all 37 indices and hold; Nifty 50 / Nifty 500 buy and hold."""
    buy_cost, _ = ds.cost_model(HS)
    fee = buy_cost(ds.BUY_AMOUNT)
    trades = []
    for idx in market.closes:
        if idx not in ds.LAUNCH_DATES:
            continue
        s = market.closes[idx]
        r = market.daily_return(idx)
        last = float(s.iloc[-1])
        for d in r[(r.index >= START) & (r <= ds.DIP)].index:
            px = float(s.loc[d])
            val = ds.BUY_AMOUNT / px * last
            trades.append({"index": idx, "buy_day": d.date().isoformat(), "buy_px": px,
                           "exit_day": s.index[-1].date().isoformat(), "exit_px": last,
                           "invested": ds.BUY_AMOUNT + fee, "proceeds": val, "ret": val / (ds.BUY_AMOUNT + fee) - 1,
                           "open": True})
    cap, pnl = book(trades, market)
    curve = twr(cap, pnl)
    inv = sum(t["invested"] for t in trades)
    val = sum(t["proceeds"] for t in trades)
    flows = [(pd.Timestamp(t["buy_day"]), -t["invested"]) for t in trades] + [(market.last_day, val)]
    s0, _ = rp.sharpe(cap, pnl, 0.0)
    s1, _ = rp.sharpe(cap, pnl, RF)
    bh = {"label": "Buy every 1% dip in all 37 indices, hold to today", "buys": len(trades), "invested": inv,
          "value": val, "pnl": val - inv, "gain": val / inv - 1, "xirr": ds.xirr(flows),
          "sharpe_rf0": s0, "sharpe_rf6.5": s1, "max_drawdown": max_drawdown(curve),
          "avg_return_per_trade": float(np.mean([t["ret"] for t in trades])), "peak_capital": float(cap.max())}
    curves = {"dipshold_twr": curve, "dipshold_pnl": pnl.cumsum(), "dipshold_cap": cap}

    idxs = {}
    for key, label in (("NIFTY", "Nifty 50"), ("CNX500", "Nifty 500")):
        s = market.closes[key]
        s = s[s.index >= START]
        r = s.pct_change().dropna()
        lvl = 100.0 * s / s.iloc[0]
        cagr = (s.iloc[-1] / s.iloc[0]) ** (365.25 / (s.index[-1] - s.index[0]).days) - 1
        idxs[key] = {"label": "%s buy & hold" % label, "cagr": float(cagr),
                     "sharpe_rf0": float(r.mean() / r.std() * np.sqrt(252)),
                     "sharpe_rf6.5": float((r - RF / 252).mean() / (r - RF / 252).std() * np.sqrt(252)),
                     "max_drawdown": max_drawdown(lvl), "total_return": float(s.iloc[-1] / s.iloc[0] - 1)}
        curves["%s_twr" % key.lower()] = lvl
    return bh, idxs, curves


def cost_sensitivity(market, bucket_sets):
    rows = []
    for core, cfg in CORES.items():
        buckets = bucket_sets[cfg["confs"]][0]
        for hs in (0.0, 0.0005, 0.0015):
            tr, _ = ds.simulate(buckets, market, mode="close", half_spread=hs, cap_per_index_day=cfg["cap"])
            s = ds.summarize(tr)
            rows.append({"core": core, "label": cfg["label"], "half_spread": hs,
                         "avg_return_per_trade": s["mean_trade_ret"], "pnl": s["pnl"], "win_rate": s["win_rate"]})
    return rows


# ---------------------------------------------------------------------------
# Workbook
# ---------------------------------------------------------------------------

def write_workbook(path, res):
    from openpyxl.styles import Font
    pct_cols = {"return", "xirr", "win_rate", "avg_return", "median_return", "avg_win", "avg_loss",
                "everydip_avg_return", "edge_vs_everydip", "random_median", "share_of_pnl", "top3_share_of_pnl",
                "edge_without_top_call"}
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        summ = pd.DataFrame([dict(variant=v["label"], **{k: x for k, x in v["stats"].items()},
                                  random_median=v["random"]["median"], random_percentile=v["random"]["percentile"])
                             for v in res["variants"]])
        summ.to_excel(xw, sheet_name="Variants", index=False)
        bench = [dict(name=res["benchmarks"]["dips_hold"]["label"], **res["benchmarks"]["dips_hold"])]
        bench += [dict(name=v["label"], **v) for v in res["benchmarks"]["indices"].values()]
        pd.DataFrame(bench).to_excel(xw, sheet_name="Benchmarks", index=False)
        pd.DataFrame(res["cost_sensitivity"]).to_excel(xw, sheet_name="Cost sensitivity", index=False)
        for v in res["variants"]:
            short = "%s %s" % ({"all_separate": "AllSep", "high_separate": "HighSep", "all_cap1L": "AllCap",
                                "high_cap1L": "HighCap"}[v["core"]], {"close": "close", "nextopen": "nxtopen", "next": "nxtclose"}[v["fill"]])
            grp = v.get("groups") or {}
            for kind, rows in (("Yr", v["yearly"]), ("Mo", v["monthly"]), ("Sec", v["sectors"]),
                               ("Win", grp.get("window") or []), ("Hold", grp.get("hold") or [])):
                if not rows:
                    continue
                df = pd.DataFrame([{k: (x if not isinstance(x, dict) else
                                        "%s %s..%s Rs %.0f" % (x.get("index"), x.get("signal_day"), x.get("window_end"), x.get("pnl") or 0))
                                    for k, x in row.items()} for row in rows])
                sh = ("%s %s" % (short, kind))[:31]
                df.to_excel(xw, sheet_name=sh, index=False)
                ws = xw.sheets[sh]
                for j, col in enumerate(df.columns, start=1):
                    ws.cell(1, j).font = Font(bold=True)
                    ws.column_dimensions[ws.cell(1, j).column_letter].width = 15
                    if col in pct_cols:
                        for i in range(2, len(df) + 2):
                            ws.cell(i, j).number_format = "0.00%"
        notes = (__doc__ or "").strip().splitlines() + [""] + (rp.__doc__ or "").strip().splitlines()
        pd.DataFrame({"Notes": notes}).to_excel(xw, sheet_name="Notes", index=False)


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def execute(run_dir, draws=200, workers=None, log=print):
    os.makedirs(run_dir, exist_ok=True)
    status = Status(run_dir)
    workers = workers or max(1, min(6, (os.cpu_count() or 2) - 1))
    status.update(state="running", progress=1, message="Updating index prices", started_at=time.time(), error=None)
    t0 = time.time()
    try:
        refresh_prices(log)
        status.update(progress=10, message="Checking the engine replay")
        ensure_replay(status, log, workers)
        market = ds.Market(dip_prices.load_closes(), opens=dip_prices.load_opens())

        # only two distinct bucket lists (all calls / HIGH only): build each once, share with workers
        status.update(progress=38, message="Building call windows from the engine replay")
        bucket_sets = {}
        for cfg in CORES.values():
            if cfg["confs"] not in bucket_sets:
                bucket_sets[cfg["confs"]] = ds.build_buckets(ds.load_bullish_days(confidences=cfg["confs"]))
        jobs = [(c, f, draws) + bucket_sets[CORES[c]["confs"]] for c in CORES for f in FILLS]
        variants = []
        status.update(progress=40, message="Computing 12 variants with the random-timing control (0 of 12)")
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            pending = {pool.submit(run_variant, j) for j in jobs}
            while pending:
                # wake every 30 s even if nothing finished, so the page never mistakes a slow run for a dead one
                done, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
                for f in done:
                    variants.append(f.result())
                    log("variant %s done" % variants[-1]["id"])
                status.update(progress=40 + int(50 * len(variants) / len(jobs)),
                              message="Computing 12 variants with the random-timing control (%d of 12, %ds)"
                                      % (len(variants), time.time() - t0))
        order = {(j[0], j[1]): i for i, j in enumerate(jobs)}
        variants.sort(key=lambda v: order[(v["core"], v["fill"])])

        status.update(progress=91, message="Benchmarks and cost sensitivity")
        dips_hold, indices, gcurves = global_benchmarks(market)
        costs = cost_sensitivity(market, bucket_sets)

        status.update(progress=96, message="Writing results")
        dates = pd.date_range(START, market.last_day, freq="W-FRI")
        if dates[-1] != market.last_day:
            dates = dates.append(pd.DatetimeIndex([market.last_day]))
        curves = {"dates": [d.date().isoformat() for d in dates], "global": {}, "variants": {}}
        for k, s in gcurves.items():
            curves["global"][k] = [round(float(x), 2) for x in weekly(s, dates)]
        for v in variants:
            c = v.pop("_curves")
            curves["variants"][v["id"]] = {k: [round(float(x), 2) for x in weekly(s, dates)] for k, s in c.items()}

        res = {
            "run_id": os.path.basename(run_dir), "generated_at": time.time(), "draws": draws,
            "prices_last_day": market.last_day.date().isoformat(),
            "engine_replay": os.path.basename(ds.replay_file()),
            "cores": CORES, "fills": FILLS,
            "variants": variants,
            "benchmarks": {"dips_hold": dips_hold, "indices": indices},
            "cost_sensitivity": costs,
            "curves": curves,
        }
        res = _clean(res)
        write_json(os.path.join(run_dir, "results.json"), res)
        try:
            write_workbook(os.path.join(run_dir, "cosmic_dip_strategy.xlsx"), res)
        except Exception as e:
            log("workbook failed (results are still saved): %s" % e)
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
    p = argparse.ArgumentParser(description="Cosmic dip-buy strategy: all variants and benchmarks")
    p.add_argument("--run-dir", default=None)
    p.add_argument("--draws", type=int, default=200)
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--label", default="")
    args = p.parse_args(argv)
    run_dir = args.run_dir or run_path(new_run_id())
    os.makedirs(run_dir, exist_ok=True)
    if not os.path.exists(os.path.join(run_dir, "config.json")):
        write_json(os.path.join(run_dir, "config.json"), {"draws": args.draws, "label": args.label})

    def log(m):
        print("DIP_RUN: %s" % str(m).encode("ascii", "replace").decode("ascii"), file=sys.stderr, flush=True)

    execute(run_dir, draws=args.draws, workers=args.workers, log=log)
    log("run directory: %s" % os.path.abspath(run_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
