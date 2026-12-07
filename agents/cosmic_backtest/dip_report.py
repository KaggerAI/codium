"""
dip_report.py - compare dip-buy variants and write month / year tables, trade stats and Sharpe.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_report --draws 200

Variants (all fill at the dip day's close, 0.05% half-spread plus statutory charges):
  all_separate  every HIGH/MEDIUM bullish call is its own bucket (the baseline)
  high_separate HIGH confidence calls only
  all_cap1L     at most one Rs 1 lakh buy per sector index per day, however many calls are live
  high_cap1L    both

DEFINITIONS (also written into the workbook's Notes sheet)
  Month / year rows group trades by the month they were BOUGHT (a cohort): capital deployed = sum
  invested in that month's buys; P&L = what those buys made by their exit; return = P&L / deployed;
  XIRR = annualised IRR of those buys' cash flows. "Avg capital outstanding" is the average, over the
  month's trading days, of money tied up in open positions (any cohort).
  Sharpe: daily mark-to-market P&L of all open positions divided by the capital outstanding at the
  previous close, annualised with sqrt(252), over days with money deployed. Shown with risk-free 0 and
  with 6.5% (roughly the Indian 91-day T-bill average over 2008-2026). Nifty 50 buy-and-hold over the
  same span is given for scale.
  Random-window control: each closed bucket keeps its sector and window length (in sessions) but is
  moved to a random start in that index's tradeable history; same rules, same costs; N draws. The
  percentile is the share of random draws whose average trade return is below the real one.
  Every-dip benchmark ("Vs every dip" sheets): the cosmic signal removed, everything else kept. In each
  sector the variant traded, buy Rs 1 lakh on EVERY 1%-down close from 2008 (or the index's launch) and
  sell after the variant's own average holding period in that sector, same costs; sectors combined with
  the variant's sector weights. edge = cosmic average return per buy minus this.
"""

import argparse
import datetime
import os
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_strategy as ds
from agents.cosmic_backtest.dip_prices import load_closes

HS = 0.0005
RF = 0.065
VARIANTS = {
    "all_separate": (("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), False),
    "high_separate": (("HIGH CONFIDENCE",), False),
    "all_cap1L": (("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"), True),
    "high_cap1L": (("HIGH CONFIDENCE",), True),
}


def daily_book(trades, market):
    """Daily capital outstanding (at close) and mark-to-market P&L for closed trades, net of costs."""
    # A few index sessions are missing from Nifty's calendar (and vice versa): use the union.
    extra = pd.DatetimeIndex([pd.Timestamp(t[k]) for t in trades for k in ("buy_day", "exit_day")])
    cal = market.calendar.union(extra.unique()).unique().sort_values()
    cap = pd.Series(0.0, index=cal)
    pnl = pd.Series(0.0, index=cal)
    by_idx = {}
    for t in trades:
        by_idx.setdefault(t["index"], []).append(t)
    for idx, ts in by_idx.items():
        px = market.closes[idx].reindex(cal).ffill()
        units = pd.Series(0.0, index=cal)
        inv = pd.Series(0.0, index=cal)
        fees = pd.Series(0.0, index=cal)
        for t in ts:
            b, e = pd.Timestamp(t["buy_day"]), pd.Timestamp(t["exit_day"])
            u = ds.BUY_AMOUNT / t["buy_px"]
            units[b] += u
            units[e] -= u
            inv[b] += t["invested"]
            inv[e] -= t["invested"]
            fees[b] += t["invested"] - ds.BUY_AMOUNT
            # an open fill also earns (or loses) the move from the fill price to that day's close
            fees[b] -= u * (float(px[b]) - t["buy_px"])
            fees[e] += u * t["exit_px"] - t["proceeds"]
        held = units.cumsum()                       # units held after each close
        pnl += (held.shift(1).fillna(0.0) * px.diff().fillna(0.0)) - fees
        cap += inv.cumsum()
    return cap, pnl


def sharpe(cap, pnl, rf):
    prev = cap.shift(1)
    live = prev > 1.0
    r = (pnl[live] / prev[live])
    ex = r - rf / 252.0
    return float(ex.mean() / ex.std() * np.sqrt(252)) if len(ex) > 2 and ex.std() > 0 else None, int(live.sum())


def period_table(trades, cap, freq):
    df = pd.DataFrame(trades)
    df["buy_ts"] = pd.to_datetime(df["buy_day"])
    df["period"] = df["buy_ts"].dt.to_period(freq)
    rows = []
    out_cap = cap.groupby(cap.index.to_period(freq)).mean()
    for p, g in df.groupby("period"):
        flows = [(pd.Timestamp(d), -a) for d, a in zip(g["buy_day"], g["invested"])] + \
                [(pd.Timestamp(d), a) for d, a in zip(g["exit_day"], g["proceeds"])]
        inv = g["invested"].sum()
        pl = (g["proceeds"] - g["invested"]).sum()
        rows.append({"period": str(p), "buys": len(g), "capital_deployed": inv, "pnl": pl,
                     "return": pl / inv, "xirr": ds.xirr(flows), "win_rate": (g["ret"] > 0).mean(),
                     "avg_hold_days": (pd.to_datetime(g["exit_day"]) - g["buy_ts"]).dt.days.mean(),
                     "avg_capital_outstanding": float(out_cap.get(p, 0.0))})
    return pd.DataFrame(rows)


def trade_stats(trades, cap, pnl):
    r = np.array([t["ret"] for t in trades])
    wins, losses = r[r > 0], r[r <= 0]
    s0, ndays = sharpe(cap, pnl, 0.0)
    s_rf, _ = sharpe(cap, pnl, RF)
    s = ds.summarize(trades)
    return {
        "buys": len(r), "avg_capital_per_trade": float(np.mean([t["invested"] for t in trades])),
        "avg_return_per_trade": float(r.mean()), "median_return_per_trade": float(np.median(r)),
        "std_return_per_trade": float(r.std(ddof=1)),
        "avg_profit_per_trade_rs": float(np.mean([t["proceeds"] - t["invested"] for t in trades])),
        "wins": int(len(wins)), "losses": int(len(losses)), "win_rate": float(len(wins) / len(r)),
        "win_loss_count_ratio": float(len(wins) / max(1, len(losses))),
        "avg_win": float(wins.mean()) if len(wins) else None, "avg_loss": float(losses.mean()) if len(losses) else None,
        "payoff_ratio_avgwin_over_avgloss": float(wins.mean() / -losses.mean()) if len(wins) and len(losses) else None,
        "avg_hold_days": s["mean_hold_days"], "total_invested": s["invested"], "total_pnl": s["pnl"],
        "return_on_invested": s["return_on_invested"], "xirr_all": s["xirr"],
        "peak_capital": s["peak_capital"], "peak_capital_day": s["peak_capital_day"],
        "avg_capital_outstanding_when_invested": float(cap[cap > 1].mean()),
        "days_with_money_deployed": ndays,
        "sharpe_rf0": s0, "sharpe_rf6.5": s_rf,
    }


def matched_hold_benchmark(closed, market, mode="close", return_trades=False):
    """
    Cosmic signal removed, everything else kept: for each sector the variant traded, buy Rs 1 lakh on
    EVERY 1%-down close from 2008 (or the index's launch) and sell after the variant's own average
    holding period in that sector (calendar days; exit at the last close on or before). Same costs and
    the same fill timing as the variant (`mode`: close / next / nextopen). Buys whose exit would fall
    after the last price day are left out. Sectors are combined with the variant's own sector weights
    (share of its buys), so the mix matches.
    Returns (weighted average return per buy, per-sector DataFrame[, trades]).
    """
    buy_cost, sell_cost = ds.cost_model(HS)
    fee = buy_cost(ds.BUY_AMOUNT)
    t = pd.DataFrame(closed)
    t["hold"] = (pd.to_datetime(t["exit_day"]) - pd.to_datetime(t["buy_day"])).dt.days
    start, last = pd.Timestamp("2008-01-01"), market.last_day
    rows, trades = [], []
    for idx, g in t.groupby("index"):
        hold = int(round(g["hold"].mean()))
        s = market.closes[idx]
        o = market.opens.get(idx)
        r = market.daily_return(idx)
        rets, flows = [], []
        for d in r[(r.index >= start) & (r <= ds.DIP)].index:
            fill = d
            if mode in ("next", "nextopen"):
                later = s.index[s.index > d]
                if not len(later):
                    break
                fill = later[0]
            end = d + pd.Timedelta(days=hold)
            if end > last:
                break
            e = s.index[s.index <= end][-1]
            if e <= fill:
                continue
            if mode == "nextopen":
                if o is None or fill not in o.index:
                    continue
                px = float(o.loc[fill])
            else:
                px = float(s.loc[fill])
            gross = ds.BUY_AMOUNT / px * float(s.loc[e])
            proceeds = gross - sell_cost(gross)
            ret = proceeds / (ds.BUY_AMOUNT + fee) - 1
            rets.append(ret)
            flows += [(fill, -(ds.BUY_AMOUNT + fee)), (e, proceeds)]
            if return_trades:
                trades.append({"index": idx, "buy_day": fill.date().isoformat(), "buy_px": px,
                               "exit_day": e.date().isoformat(), "exit_px": float(s.loc[e]),
                               "invested": ds.BUY_AMOUNT + fee, "proceeds": proceeds, "ret": ret, "open": False})
        rows.append({"index": idx, "cosmic_buys": len(g), "avg_hold_days": hold,
                     "cosmic_avg_return": g["ret"].mean(), "cosmic_win_rate": (g["ret"] > 0).mean(),
                     "everydip_buys": len(rets),
                     "everydip_avg_return": float(np.mean(rets)) if rets else np.nan,
                     "everydip_win_rate": float(np.mean(np.array(rets) > 0)) if rets else np.nan,
                     "everydip_xirr": ds.xirr(flows)})
    df = pd.DataFrame(rows)
    df["edge"] = df["cosmic_avg_return"] - df["everydip_avg_return"]
    df = df.sort_values("cosmic_buys", ascending=False)
    ok = df["everydip_avg_return"].notna()
    w = df.loc[ok, "cosmic_buys"] / df.loc[ok, "cosmic_buys"].sum()
    avg = float((w * df.loc[ok, "everydip_avg_return"]).sum())
    return (avg, df, trades) if return_trades else (avg, df)


def run_variant(name, draws):
    confs, cap1 = VARIANTS[name]
    market = ds.Market(load_closes())
    buckets, _ = ds.build_buckets(ds.load_bullish_days(confidences=confs))
    trades, results = ds.simulate(buckets, market, mode="close", half_spread=HS, cap_per_index_day=cap1)
    closed = [t for t in trades if not t["open"]]
    opened = [t for t in trades if t["open"]]
    cap, pnl = daily_book(closed, market)
    stats = trade_stats(closed, cap, pnl)
    bench_avg, bench_df = matched_hold_benchmark(closed, market)
    stats["everydip_same_sectors_avg_return"] = bench_avg
    stats["edge_vs_everydip"] = stats["avg_return_per_trade"] - bench_avg
    used =[r for r in results if r["status"] == "closed"]
    pl = ds.placebo(used, market, "close", HS, draws=draws, cap_per_index_day=cap1, method="shift")
    mtr = np.array([p[1] for p in pl if p[1] is not None])
    stats["random_windows"] = {"method": "same random offset for every call on a sector (overlaps kept)",
                               "draws": len(mtr), "median": float(np.median(mtr)),
                               "p05": float(np.percentile(mtr, 5)), "p95": float(np.percentile(mtr, 95)),
                               "real_percentile": float((mtr < stats["avg_return_per_trade"]).mean() * 100)}
    stats["open_now"] = {"buys": len(opened), "invested": sum(t["invested"] for t in opened),
                         "mtm_pnl": sum(t["proceeds"] - t["invested"] for t in opened)}
    return name, stats, period_table(closed, cap, "M"), period_table(closed, cap, "Y"), closed, bench_df


def nifty_sharpe(start, end):
    s = load_closes(["NIFTY"])["NIFTY"]
    s = s[(s.index >= start) & (s.index <= end)]
    r = s.pct_change().dropna()
    cagr = (s.iloc[-1] / s.iloc[0]) ** (365.25 / (s.index[-1] - s.index[0]).days) - 1
    return {"cagr": float(cagr), "sharpe_rf0": float(r.mean() / r.std() * np.sqrt(252)),
            "sharpe_rf6.5": float((r - RF / 252).mean() / (r - RF / 252).std() * np.sqrt(252))}


def write_xlsx(path, results, bench):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    pct = {"return", "xirr", "win_rate", "cosmic_avg_return", "cosmic_win_rate", "everydip_avg_return",
           "everydip_win_rate", "everydip_xirr", "edge"}
    rupee = {"capital_deployed", "pnl", "avg_capital_outstanding"}
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        summ = pd.DataFrame({n: {k: v for k, v in r[1].items() if not isinstance(v, dict)} for n, r in results.items()})
        rw = pd.DataFrame({n: r[1]["random_windows"] for n, r in results.items()})
        summ.to_excel(xw, sheet_name="Summary", startrow=1)
        rw.to_excel(xw, sheet_name="Summary", startrow=len(summ) + 5)
        pd.DataFrame([bench], index=["Nifty 50 buy & hold"]).to_excel(xw, sheet_name="Summary", startrow=len(summ) + len(rw) + 9)
        ws = xw.sheets["Summary"]
        ws["A1"] = "Variant comparison (closed trades, 2008-2026)"
        ws["A%d" % (len(summ) + 5)] = "Random-window control (avg return per trade)"
        ws["A%d" % (len(summ) + len(rw) + 9)] = "Benchmark, same span"
        for c in ("A1", "A%d" % (len(summ) + 5), "A%d" % (len(summ) + len(rw) + 9)):
            ws[c].font = Font(bold=True, size=12)
        ws.column_dimensions["A"].width = 40
        for col in range(2, 7):
            ws.column_dimensions[get_column_letter(col)].width = 18
        for n, r in results.items():
            for kind, df in (("Monthly", r[2]), ("Yearly", r[3]), ("Vs every dip", r[4])):
                sh = "%s %s" % (kind, n)[:31]
                df.to_excel(xw, sheet_name=sh, index=False)
                w = xw.sheets[sh]
                head = PatternFill("solid", fgColor="DDE4EE")
                for j, col in enumerate(df.columns, start=1):
                    w.cell(1, j).font = Font(bold=True)
                    w.cell(1, j).fill = head
                    w.cell(1, j).alignment = Alignment(wrap_text=True)
                    w.column_dimensions[get_column_letter(j)].width = 16
                    fmt = "0.00%" if col in pct else ("#,##0" if col in rupee else ("0.0" if col == "avg_hold_days" else None))
                    if fmt:
                        for i in range(2, len(df) + 2):
                            w.cell(i, j).number_format = fmt
                w.freeze_panes = "B2"
        notes = (__doc__ or "").strip().splitlines()
        pd.DataFrame({"Notes": notes}).to_excel(xw, sheet_name="Notes", index=False)
        xw.sheets["Notes"].column_dimensions["A"].width = 120


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--draws", type=int, default=200)
    p.add_argument("--out", default=None)
    args = p.parse_args(argv)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    out = args.out or os.path.join(root, "data", "cosmic_backtest", "dip_runs", "variants")
    os.makedirs(out, exist_ok=True)
    with ProcessPoolExecutor(max_workers=len(VARIANTS)) as pool:
        futs = [pool.submit(run_variant, n, args.draws) for n in VARIANTS]
        results = {}
        for f in futs:
            n, stats, mon, yr, closed, bench_df = f.result()
            results[n] = (n, stats, mon, yr, bench_df)
            pd.DataFrame(closed).to_csv(os.path.join(out, "trades_%s.csv" % n), index=False)
            print("%-14s buys %5d avg %.2f%% everydip %.2f%% win %.1f%% sharpe %.2f rw-pct %.0f" % (
                n, stats["buys"], 100 * stats["avg_return_per_trade"],
                100 * stats["everydip_same_sectors_avg_return"], 100 * stats["win_rate"],
                stats["sharpe_rf0"], stats["random_windows"]["real_percentile"]), flush=True)
    first = min(r[2]["period"].iloc[0] for r in results.values())
    bench = nifty_sharpe(pd.Timestamp(first + "-01"), pd.Timestamp("2026-12-04"))
    xl = os.path.join(out, "cosmic_dip_buy_variants.xlsx")
    write_xlsx(xl, results, bench)
    import json
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump({"variants": {n: r[1] for n, r in results.items()}, "nifty": bench}, f, indent=1, default=str)
    print("written %s" % xl)
    return 0


if __name__ == "__main__":
    sys.exit(main())
