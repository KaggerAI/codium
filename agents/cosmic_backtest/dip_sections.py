"""
dip_sections.py - the result sections of the account strategies (dip_live.py) on the admin "Dip strategy backtest" tab:
benchmarks, year by year, month by month, by sector, by group (rule set, call window, holding period, dip, size rule),
cost sensitivity, where the profit came from, and the .xlsx workbook.

The Flat Rs 1 lakh view (dip_runner.py) has the same sections, but it buys a fixed Rs 1 lakh whatever happens. An account
compounds, holds idle cash and sizes each buy, so here:
  - year and month returns are the account's own, cash interest included;
  - rupee profit leans to recent years, when the account was larger. `gain` corrects for that: each buy's profit as a
    share of the account on the day it was bought. Shares of profit use it;
  - "every dip" uses the strategy's own dip trigger. A strategy that buys when a call starts has no dip, so it is
    compared with buying the same sectors on any day;
  - "same buys in Nifty 50 / 500" is a full account: the same days, shares of the account and exits, in the broad index;
  - a merged account is also split by rule set and compared with each rule set alone; the gold one with no gold.

A `buys` table has one row per equity buy (see buy_table). Trade figures cover closed buys only, unless marked.
"""

import io

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_gold, dip_lab as L, dip_strategy as ds
from agents.cosmic_backtest.dip_runner import HOLD_BINS, WINDOW_BINS, bin_label

SPREADS = (0.0, 0.0005, 0.0015, 0.003)     # half-spreads of the cost table; L.HS (0.05%) is the one used everywhere else
DIP_BINS = [(0.0, 0.02, "Fell under 2%"), (0.02, 0.03, "Fell 2-3%"), (0.03, 0.05, "Fell 3-5%"), (0.05, 9.0, "Fell 5% or more")]
SIZE_LABELS = ["Full size, long call", "Quarter size, long call", "Full size, shorter call (half)",
               "Quarter size, shorter call (half)"]
OTHER_SIZE = "Call-start buys (volatility sizing)"
MIN_XIRR_HOLD = 30                         # annualising a few days' return gives absurd numbers


def is_start(p):
    return p.get("entry") == "call_start"


# ---------------------------------------------------------------------------
# One row per equity buy
# ---------------------------------------------------------------------------

def buy_table(data, cfg, out):
    """
    The recorded buys of an L.simulate(record=True) run. `gain` is the profit as a share of the account just before the
    buy. An open buy has exit_t = the last session and is valued there, before selling costs.
    """
    parts = cfg.get("parts") or [cfg]
    tr = out["trades"]
    last = len(data["cal"]) - 1
    b = pd.DataFrame({k: [t.get(k) for t in tr] for k in
                      ("n", "part", "col", "fill_t", "amt", "size_pct", "px", "exit_t", "proceeds", "wlen", "mult")})
    b["exit_open"] = [bool(t.get("exit_open")) for t in tr]
    S = out["selected"]
    for key, src in (("bucket", "bucket"), ("dip", "dip"), ("dip_t", "t"), ("core", "_core"), ("long", "_long")):
        b[key] = S[src].values[b["n"].astype(int).values] if len(b) else []
    b["open"] = b["exit_t"].isna()
    b["exit_t"] = b["exit_t"].fillna(last).astype(int)
    b["units"] = b["amt"] / b["px"]
    rate = ds.cost_model(cfg.get("half_spread", L.HS))[0](1.0)
    b["invested"] = b["amt"] * (1 + rate)
    mark = b["units"] * data["C"][last, b["col"].astype(int).values] if len(b) else b["units"]
    b["proceeds"] = b["proceeds"].astype(float).where(~b["open"], mark)
    b["pnl"] = b["proceeds"] - b["invested"]
    b["ret"] = b["pnl"] / b["invested"]
    b["gain"] = b["pnl"] / b["amt"] * b["size_pct"]
    cal = data["cal"]
    b["buy_day"] = cal[b["fill_t"].astype(int).values]
    b["exit_day"] = cal[b["exit_t"].values]
    b["hold"] = (b["exit_day"] - b["buy_day"]).dt.days
    b["start"] = [is_start(parts[k]) for k in b["part"]]
    b["tiered"] = [bool(parts[k].get("tier_w")) for k in b["part"]]
    return b


def dimensions(cfg, rule_ids=None):
    """The ways this strategy's buys can be split: {name: [labels in display order]}."""
    parts = cfg.get("parts") or [cfg]
    dims = {}
    if len(parts) > 1:
        dims["rules"] = list(rule_ids)
    dims["window"] = [x[2] for x in WINDOW_BINS]
    dims["hold"] = [x[2] for x in HOLD_BINS]
    if not all(is_start(p) for p in parts):
        dims["dip"] = [x[2] for x in DIP_BINS] + (["No dip needed (call start)"] if any(is_start(p) for p in parts) else [])
    if any(p.get("tier_w") for p in parts):
        dims["size"] = SIZE_LABELS + ([OTHER_SIZE] if not all(p.get("tier_w") for p in parts) else [])
    return dims


def add_labels(b, dims):
    if "rules" in dims:
        b["g_rules"] = [dims["rules"][k] for k in b["part"]]
    b["g_window"] = [bin_label(x, WINDOW_BINS) for x in b["wlen"]]
    b["g_hold"] = [bin_label(x, HOLD_BINS) for x in b["hold"]]
    if "dip" in dims:
        b["g_dip"] = [dims["dip"][-1] if s else next(n for lo, hi, n in DIP_BINS if lo <= -d < hi)
                      for d, s in zip(b["dip"], b["start"])]
    if "size" in dims:
        b["g_size"] = [OTHER_SIZE if not t else SIZE_LABELS[(0 if c else 1) + (0 if lg else 2)]
                       for t, c, lg in zip(b["tiered"], b["core"], b["long"])]
    return b


# ---------------------------------------------------------------------------
# Random timing, per trade (the draws themselves run in dip_live.strategy_report)
# ---------------------------------------------------------------------------

class RandomTrades:
    """Average return per closed buy in each random-timing draw: overall, per sector and per group."""

    def __init__(self, dims):
        self.dims, self.all, self.groups, self.error = dims, [], {}, None

    def add(self, data, cfg, out):
        b = add_labels(buy_table(data, cfg, out), self.dims)
        b = b[~b["open"]]
        if not len(b):
            return
        self.all.append(float(b["ret"].mean()))
        for key, col in [("sector", ["part", "col"])] + [(d, "g_" + d) for d in self.dims]:
            for lbl, x in b.groupby(col)["ret"].mean().items():
                self.groups.setdefault((key, lbl), []).append(float(x))

    @staticmethod
    def rank(draws, actual):
        d = np.asarray(draws, dtype=float)
        if not len(d) or actual is None:
            return {"random_median": None, "random_percentile": None}
        return {"random_median": float(np.median(d)), "random_percentile": float(100 * (d < actual).mean())}

    def of(self, key, lbl, actual):
        return self.rank(self.groups.get((key, lbl), []), actual)


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------

def every_dip(data, cfg, g):
    """
    The closed buys `g` with the calls ignored: in each sector, buy at the next open after EVERY fall as large as the
    strategy's own trigger and hold for the group's average holding period there. A call-start rule set buys on every
    session instead. Sectors are weighted by the strategy's buys, so the mix matches; no stop, no market filter.
    Buys that would still be held after the last close are left out. A group limited to one dip size is compared with
    dips of that size (g.attrs["dips"] = (smallest, largest) fall).
    """
    parts = cfg.get("parts") or [cfg]
    cal, C, O, t0 = data["cal"], data["C"], data["O"], data["first_t"]
    N = data["nocosmic"]
    N = N[N["hold"] == N["hold"].min()]
    buy, sell = ds.cost_model(L.HS)
    lo, hi = g.attrs.get("dips", (0.0, np.inf))
    n_all, wins, avg, weight = 0, 0.0, 0.0, 0
    for (k, i), s in g.groupby(["part", "col"]):
        if is_start(parts[k]):
            f = np.nonzero(np.isfinite(O[:, i]))[0]
            f = f[f >= t0]
        else:
            x = N[N["col"] == i]
            fell = -x["dip"].values
            f = np.sort(x["fill"].values[(x["dip"].values <= parts[k].get("dip", -0.01)) & (fell >= lo) & (fell < hi)])
        end = cal[f] + pd.Timedelta(days=int(round(s["hold"].mean())))
        f, end = f[end <= cal[-1]], end[end <= cal[-1]]
        e = cal.searchsorted(end, side="right") - 1
        f, e = f[e > f], e[e > f]
        if not len(f):
            continue
        amt = float(s["amt"].median())
        gross = amt / O[f, i] * C[e, i]
        r = (gross - sell(gross)) / (amt + buy(amt)) - 1
        n_all += len(r)
        wins += len(s) * float((r > 0).mean())
        avg += len(s) * float(r.mean())
        weight += len(s)
    if not weight:
        return {"avg": None, "win_rate": None, "buys": 0}
    return {"avg": avg / weight, "win_rate": wins / weight, "buys": n_all}


def replay(data, cfg, buys, col=None):
    """
    The same account with the same buys (days, share of the account, exits) in the index column `col` instead of each
    buy's own sector. Gold, if the strategy holds it, keeps its own rules. With col=None this rebuilds the strategy's
    own equity curve. A buy that finds no cash left is not made. Returns (equity as a multiple of the start,
    closed-trade returns, buys made).
    """
    C, O, T, t0 = data["C"], data["O"], len(data["cal"]), data["first_t"]
    buy_cost, sell_cost = ds.cost_model(cfg.get("half_spread", L.HS))
    rate = buy_cost(1.0)
    gold = dip_gold.Book(data, cfg, False) if cfg.get("gold") else None
    cols = buys["col"].astype(int).values if col is None else np.full(len(buys), col)
    size, fill, ex = buys["size_pct"].values, buys["fill_t"].astype(int).values, buys["exit_t"].astype(int).values
    is_open, at_open = buys["open"].values, buys["exit_open"].values
    buys_at, sell_open, sell_close = {}, {}, {}
    for n in range(len(buys)):
        buys_at.setdefault(fill[n], []).append(n)
        if not is_open[n]:
            (sell_open if at_open[n] else sell_close).setdefault(ex[n], []).append(n)
    units, pos, paid, got = np.zeros(C.shape[1]), np.zeros(len(buys)), np.zeros(len(buys)), np.full(len(buys), np.nan)
    capital = float(cfg.get("capital", L.CAPITAL))
    cash, eq = capital, np.full(T, capital)
    prev = np.nan_to_num(C[t0 - 1])

    def sell(ns, px):
        for n in ns:
            g = pos[n] * px[cols[n]]
            got[n] = g - sell_cost(g)
            units[cols[n]] -= pos[n]
        return sum(got[n] for n in ns)

    for t in range(t0, T):
        close = np.nan_to_num(C[t])
        opn = np.where(np.isfinite(O[t]), O[t], close)
        held = float(units @ prev)
        cash = cash * (1 + L.RF_D) + L.DIV_D * held
        account = cash + held + (gold.value if gold else 0.0)
        cash += sell(sell_open.get(t, ()), opn)
        equity = account if gold else cash + float(units @ prev)
        for n in buys_at.get(t, ()):
            amt = min(size[n] * equity, cash / (1 + rate))
            if amt < 1.0:
                continue
            pos[n] = amt / opn[cols[n]]
            units[cols[n]] += pos[n]
            paid[n] = amt * (1 + rate)
            cash -= paid[n]
        if gold:
            cash = gold.rebalance(t, account, cash, buy_cost, sell_cost)
        cash += sell(sell_close.get(t, ()), close)
        eq[t] = cash + float(units @ close) + (gold.value if gold else 0.0)
        prev = close
    done = ~is_open & (paid > 0)
    return eq / capital, got[done] / paid[done] - 1, int((paid > 0).sum())


def _account_row(key, label, note, eq, data, rets=None, buys=None):
    m = L.metrics(eq, data) or {}
    rets = None if rets is None or not len(rets) else np.asarray(rets, dtype=float)
    return {"key": key, "label": label, "note": note, "buys": buys,
            "avg_return": None if rets is None else float(rets.mean()),
            "win_rate": None if rets is None else float((rets > 0).mean()),
            **{k: m.get(k) for k in ("cagr", "sharpe", "sharpe_rf0", "max_dd", "final")}}


def benchmark_rows(data, spec, out, b, no_calls, labels):
    """
    -> (rows, {curve name: equity}). `no_calls`: (hold, simulate output, its cfg) of the best fixed hold without Cosmic
    calls. `labels`: strategy id -> name, for the rule sets of a merged account.
    """
    cfg = spec["cfg"]
    parts = cfg.get("parts") or [cfg]
    closed = b[~b["open"]]
    names = data["names"]
    start_all, start_any = all(is_start(p) for p in parts), any(is_start(p) for p in parts)
    equity_word = "equity buys" if cfg.get("gold") else "buys"
    rows = [_account_row("strategy", "Strategy (selected)", "The rules as listed under Rules.",
                         out["equity"], data, closed["ret"], len(b))]
    curves = {}

    h, o2, c2 = no_calls
    x = buy_table(data, c2, o2)
    rows.append(_account_row("nocalls", "Same rules without Cosmic calls (best hold: %d days)" % h,
                             "Buys every qualifying dip in the same sectors%s, holding each buy a fixed time. The best of %d holding "
                             "periods is shown, which favours this row. Tests the calls."
                             % (" (every 1.5%+ dip, as this strategy has no dip rule)" if start_all else "", len(L.NOCOSMIC_HOLDS)),
                             o2["equity"], data, x.loc[~x["open"], "ret"], len(x)))
    curves["nocalls"] = o2["equity"]

    ev = every_dip(data, cfg, closed) if len(closed) else {"avg": None, "win_rate": None, "buys": 0}
    rows.append({"key": "everydip", "label": "Any day, same sectors, same hold" if start_all else "Every dip, same sectors, same hold",
                 "note": ("Ignores the calls: buys the same sectors at every session's open" if start_all else
                          "Ignores the calls and filters: buys the same sectors at the open after every fall as large as the strategy's trigger"
                          + (" (on every session for the call-start sectors)" if start_any else ""))
                 + " and holds each buy as long as the strategy's average buy there. Per trade only: it is not a fixed account.",
                 "buys": ev["buys"], "avg_return": ev["avg"], "win_rate": ev["win_rate"]})

    for key, name, idx in (("n50_same", "Nifty 50", "NIFTY"), ("n500_same", "Nifty 500", "CNX500")):
        eq, rets, made = replay(data, cfg, b, names.index(idx))
        rows.append(_account_row(key, "Same %s in the %s" % (equity_word, name),
                                 "Same days, sizes (share of the account) and exits, but in the %s instead of the sector%s. Tests sector choice."
                                 % (name, "; gold unchanged" if cfg.get("gold") else ""), eq, data, rets, made))
        curves[key] = eq

    if len(parts) > 1:
        for k, p in enumerate(parts):
            o = L.simulate(data, p, record=True)
            x = buy_table(data, p, o)
            rows.append(_account_row("part%d" % k, "%s, on its own" % labels.get(spec["parts"][k], spec["parts"][k]).split(":")[0],
                                     "That rule set, as adjusted for this merged account, on a separate Rs 1 crore account.",
                                     o["equity"], data, x.loc[~x["open"], "ret"], len(x)))
    if cfg.get("gold"):
        c3 = {k: v for k, v in cfg.items() if k != "gold"}
        o = L.simulate(data, c3, record=True)
        x = buy_table(data, c3, o)
        rows.append(_account_row("nogold", "Same account without gold", "The equity rules with idle cash left in the liquid fund. Shows what gold adds.",
                                 o["equity"], data, x.loc[~x["open"], "ret"], len(x)))
        close = data["gold"]["close"].to_numpy(dtype=float)
        eq = np.ones(len(close))
        eq[data["first_t"]:] = close[data["first_t"]:] / close[data["first_t"]]
        rows.append(_account_row("goldbees", "GOLDBEES buy & hold", "Lump sum held since 2008.", eq, data))
        curves["goldbees"] = eq
    for key, name, idx in (("nifty50", "Nifty 50", "NIFTY"), ("nifty500", "Nifty 500", "CNX500")):
        rows.append(_account_row(key, "%s buy & hold" % name, "Lump sum held since 2008, with a 1% a year dividend allowance.",
                                 L.buy_and_hold(data, idx), data))
    T, t0 = len(data["cal"]), data["first_t"]
    cash = np.ones(T)
    cash[t0:] = (1 + L.RF_D) ** np.arange(1, T - t0 + 1)
    rows.append({"key": "cash", "label": "Liquid fund only", "note": "What the idle cash earns, 6.5% a year, with no trades.",
                 "cagr": L.CASH_RATE, "final": float(cash[-1])})
    return rows, curves


# ---------------------------------------------------------------------------
# Tables from the strategy's own buys
# ---------------------------------------------------------------------------

def _xirr(g):
    if not len(g) or g["hold"].mean() < MIN_XIRR_HOLD:
        return None
    return ds.xirr(list(zip(g["buy_day"], -g["invested"])) + list(zip(g["exit_day"], g["proceeds"])))


def trade_stats(g):
    """Figures of a set of buys: `buys` and `bought` count all of them, everything else the closed ones."""
    c = g[~g["open"]]
    r = c["ret"]
    win, loss = r[r > 0], r[r <= 0]
    mean = lambda s: float(s.mean()) if len(s) else None
    return {
        "buys": int(len(g)), "open": int(g["open"].sum()), "bought": float(g["invested"].sum()), "avg_size": mean(g["size_pct"]),
        "pnl": float(c["pnl"].sum()), "gain": float(c["gain"].sum()),
        "avg_return": mean(r), "median_return": float(r.median()) if len(r) else None,
        "win_rate": mean((r > 0).astype(float)), "wins": int(len(win)), "losses": int(len(loss)),
        "avg_win": mean(win), "avg_loss": mean(loss), "avg_hold_days": mean(c["hold"]), "xirr": _xirr(c),
        "calls_that_bought": int(g["bucket"].nunique()),
    }


def overall_stats(data, out, b):
    """The extra headline figures for the compare table and the answer text."""
    s = trade_stats(b)
    inv = np.asarray(out["exposure_series"])
    t0 = data["first_t"]
    s["payoff"] = s["avg_win"] / -s["avg_loss"] if s["avg_win"] and s["avg_loss"] else None
    o = b[b["open"]]
    s["open_value"], s["open_pnl"] = float(o["proceeds"].sum()), float(o["pnl"].sum())
    s["peak_invested"] = float(inv[t0:].max())
    s["peak_invested_day"] = data["cal"][t0 + int(inv[t0:].argmax())].date().isoformat()
    return s


def holdings(data, b):
    """Rupee value of the equity holdings at each close, by (part, index column)."""
    v = {}
    for k, i, f, e, op, u in zip(b["part"], b["col"].astype(int), b["fill_t"].astype(int), b["exit_t"], b["open"], b["units"]):
        s = v.setdefault((int(k), int(i)), np.zeros(len(data["cal"])))
        s[f:e + int(op)] += u * data["C"][f:e + int(op), i]   # a closed buy is gone by the close of its exit day
    return v


def sector_rows(data, spec, out, b, rand):
    cfg = spec["cfg"]
    eq = out["equity"] * L.CAPITAL
    t0 = data["first_t"]
    held = holdings(data, b)
    rows = []
    for (k, i), g in b.groupby(["part", "col"]):
        c = g[~g["open"]]
        ev = every_dip(data, cfg, c)["avg"] if len(c) else None
        st = trade_stats(g)
        share = held[(int(k), int(i))][t0:] / eq[t0:]
        rows.append(dict(st, index=data["names"][int(i)], rules=spec["parts"][k] if cfg.get("parts") else None,
                         avg_share=float(share.mean()), peak_share=float(share.max()),
                         everydip_avg_return=ev, edge_vs_everydip=st["avg_return"] - ev if ev is not None else None,
                         first_buy=g["buy_day"].min().date().isoformat(), **rand.of("sector", (k, i), st["avg_return"])))
    total = sum(r["gain"] for r in rows)
    for r in rows:
        r["share_of_gain"] = r["gain"] / total if total else None
    return sorted(rows, key=lambda r: -r["gain"])


def group_rows(data, spec, b, dims, rand):
    """{dimension: rows}, closed buys only. A dimension with a single group says nothing, so it is left out (except window)."""
    c = b[~b["open"]]
    res = {}
    for d, order in dims.items():
        rows = []
        for lbl in order:
            g = c[c["g_" + d] == lbl]
            if not len(g):
                continue
            g = g.copy()
            if d == "dip" and not g["start"].iloc[0]:
                g.attrs["dips"] = next((lo, hi) for lo, hi, n in DIP_BINS if n == lbl)
            st = trade_stats(g)
            ev = every_dip(data, spec["cfg"], g)["avg"]
            calls = g.groupby("bucket")["gain"].sum().sort_values(ascending=False)
            top = g[g["bucket"] == calls.index[0]]
            rest = g[g["bucket"] != calls.index[0]].copy()
            rest.attrs = dict(g.attrs)
            edge_rest = None
            if len(rest) >= 20:
                e2 = every_dip(data, spec["cfg"], rest)["avg"]
                edge_rest = float(rest["ret"].mean() - e2) if e2 is not None else None
            call = data["buckets"][int(calls.index[0])]
            rows.append(dict(st, group=lbl, everydip_avg_return=ev, edge_vs_everydip=st["avg_return"] - ev if ev is not None else None,
                             top3_share=float(calls.iloc[:3].sum() / st["gain"]) if st["gain"] > 0 else None,
                             edge_without_top_call=edge_rest,
                             top_call={"index": data["names"][int(top["col"].iloc[0])], "signal_day": call["signal_day"],
                                       "window_end": call["window_end"], "buys": int(len(top)), "gain": float(calls.iloc[0])},
                             **rand.of(d, lbl, st["avg_return"])))
        total = sum(r["gain"] for r in rows)
        for r in rows:
            r["share_of_gain"] = r["gain"] / total if total else None
        if len(rows) > 1 or d == "window":
            res[d] = rows
    return res


def profit_sources(data, cfg, out, b):
    """Where the account's profit came from, in rupees. The parts add up to the final value less the starting capital."""
    t0, T = data["first_t"], len(data["cal"])
    eq = out["equity"] * L.CAPITAL
    equity_held = out["part_exposure"].sum(axis=0) * eq        # without gold
    cash_held = (1 - np.asarray(out["exposure_series"])) * eq
    o = b["open"]
    rows = [{"key": "closed", "label": "Closed equity buys" if cfg.get("gold") else "Closed buys", "pnl": float(b.loc[~o, "pnl"].sum())},
            {"key": "open", "label": "Buys still open, at the last close", "pnl": float(b.loc[o, "pnl"].sum())}]
    if cfg.get("gold"):
        rows.append({"key": "gold", "label": "Gold (GOLDBEES)", "pnl": float(gold_pnl(data, out).sum())})
    rows += [{"key": "dividends", "label": "Dividend allowance (1% a year)", "pnl": float(L.DIV_D * equity_held[t0:T - 1].sum())},
             {"key": "interest", "label": "Interest on idle cash (6.5% a year)",
              "pnl": float(L.RF_D * (L.CAPITAL + cash_held[t0:T - 1].sum()))}]
    total = float(eq[-1] - L.CAPITAL)
    for r in rows:
        r["share"] = r["pnl"] / total if total else None
    return {"rows": rows, "total": total}


def gold_pnl(data, out):
    """Gold's rupee profit on each session: change in value, less what was bought, less fees."""
    book = out["gold"]
    value = book.weights * out["equity"] * L.CAPITAL
    pnl = np.diff(value, prepend=0.0)
    for f in book.fills:
        pnl[f["t"]] -= f["value"] + f["fee"]
    return pnl


def period_rows(data, out, b, bench, freq):
    """
    One row per calendar year ("Y") or month ("M"): what the account and the indices did in it, and the buys made in it.
    `bench`: {name: equity array}. Profit is the account's own change, so interest and open positions count.
    """
    cal, t0 = data["cal"], data["first_t"]
    eq = out["equity"]
    per = cal[t0:].to_period(freq)
    ends = np.append(np.nonzero(per[1:] != per[:-1])[0], len(per) - 1) + t0
    gold = gold_pnl(data, out) if out.get("gold") is not None else None
    of = b["buy_day"].dt.to_period(freq) if len(b) else pd.Series(dtype=object)
    groups = {p: g for p, g in b.groupby(of)} if len(b) else {}
    rows, prev = [], t0 - 1
    for e in ends:
        path = eq[prev:e + 1]
        g = groups.get(cal[e].to_period(freq), b.iloc[:0])
        row = {"period": str(cal[e].to_period(freq)), "return": eq[e] / eq[prev] - 1, "profit": (eq[e] - eq[prev]) * L.CAPITAL,
               "invested": np.asarray(out["exposure_series"])[prev + 1:e + 1].mean()}
        row.update({k: v[e] / v[prev] - 1 for k, v in bench.items()})
        s = trade_stats(g)
        row.update({k: s[k] for k in ("buys", "open", "bought", "pnl", "avg_return", "win_rate")})
        if gold is not None:
            row["gold_pnl"] = gold[prev + 1:e + 1].sum()
        if freq == "Y":
            row.update(max_dd=(path / np.maximum.accumulate(path) - 1).min(), xirr=s["xirr"], avg_hold_days=s["avg_hold_days"])
        rows.append({k: round(float(v), 6) if isinstance(v, (float, np.floating)) else v for k, v in row.items()})
        prev = e
    return rows


def cost_rows(data, cfg):
    rows = []
    for hs in SPREADS:
        c = dict(cfg, half_spread=hs)
        o = L.simulate(data, c, record=True)
        m = L.metrics(o["equity"], data)
        b = buy_table(data, c, o)
        rows.append({"half_spread": hs, "avg_return": float(b.loc[~b["open"], "ret"].mean()) if (~b["open"]).any() else None,
                     **{k: m[k] for k in ("cagr", "sharpe", "max_dd", "final")}})
    return rows


def skipped(out):
    """Buys the rules asked for that the account did not make (simulate skips anything under a fifth of the base size)."""
    bought = {t["n"] for t in out["trades"]}
    small = np.asarray(out["mult"]) < 0.2
    miss = np.array([n not in bought for n in range(len(small))], dtype=bool)
    return {"signals": int(len(small)), "bought": int(len(bought)), "too_small": int((miss & small).sum()),
            "limits": int((miss & ~small).sum())}


def build(data, spec, out, bench, no_calls, rand, labels):
    """Everything the page and the workbook need beyond the older report -> (sections, extra weekly curves)."""
    cfg = spec["cfg"]
    dims = dimensions(cfg, spec.get("parts"))
    b = add_labels(buy_table(data, cfg, out), dims)
    rows, curves = benchmark_rows(data, spec, out, b, no_calls, labels)
    st = overall_stats(data, out, b)
    return {
        "stats": st, "random": dict(RandomTrades.rank(rand.all, st["avg_return"]), draws=len(rand.all)),
        "benchmarks": rows,
        "yearly": period_rows(data, out, b, bench, "Y"), "monthly": period_rows(data, out, b, bench, "M"),
        "sectors": sector_rows(data, spec, out, b, rand), "groups": group_rows(data, spec, b, dims, rand),
        "sources": profit_sources(data, cfg, out, b), "skipped": skipped(out), "costs": cost_rows(data, cfg),
    }, curves


# ---------------------------------------------------------------------------
# Workbook
# ---------------------------------------------------------------------------

_PCT = {"cagr", "vol", "max_dd", "exposure", "win_rate", "avg_ret", "avg_return", "median_return", "avg_win", "avg_loss", "xirr",
        "avg_size", "gain", "share", "share_of_gain", "avg_share", "peak_share", "everydip_avg_return", "edge_vs_everydip",
        "random_median", "top3_share", "edge_without_top_call", "half_spread", "return", "nifty50", "nifty500", "invested",
        "size_pct", "dip", "ret", "invested_before", "base_pct", "weight", "peak_invested"}


def workbook(report, res):
    """The selected strategy's tables as an .xlsx file in memory. `res` is latest.json, `report` its strategy entry."""
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter
    x = report.get("sections") or {}
    flat = lambda rows: pd.DataFrame([{k: ("%s, %s to %s, %d buys, %.2f%% of the account" % (v["index"], v["signal_day"], v["window_end"], v["buys"], 100 * v["gain"])
                                           if k == "top_call" and v else v) for k, v in r.items()} for r in rows])
    summary = [("Strategy", report["label"]), ("Prices through", res.get("prices_last_day")), ("Starting capital, Rs", res.get("capital"))]
    summary += [(k, v) for part in (report["metrics"], report["stats"], x.get("stats") or {}) for k, v in part.items()
                if not isinstance(v, (list, dict))]
    sheets = [("Summary", pd.DataFrame(dict(summary).items(), columns=["figure", "value"]))]
    tables = [("Benchmarks", x.get("benchmarks")), ("Years", x.get("yearly")), ("Months", x.get("monthly")), ("Sectors", x.get("sectors"))]
    names = {"rules": "By rule set", "window": "By call window", "hold": "By holding period", "dip": "By dip", "size": "By size rule"}
    tables += [(names[k], v) for k, v in (x.get("groups") or {}).items()]
    tables += [("Costs", x.get("costs")), ("Profit sources", (x.get("sources") or {}).get("rows")), ("Without calls", report.get("nocosmic")),
               ("Trades", report.get("trades")), ("Gold trades", (report.get("gold") or {}).get("fills"))]
    sheets += [(name, flat(rows)) for name, rows in tables if rows]
    curves = report["curves"]
    sheets.append(("Weekly curves", pd.DataFrame(dict({"date": curves["dates"]}, **{k: v for k, v in curves.items() if k != "dates"}))))
    sheets.append(("Rules", pd.DataFrame([r if isinstance(r, dict) else {"rule": r} for r in report["rules"]])))
    sheets.append(("Notes", pd.DataFrame({"notes": __doc__.strip().splitlines()})))
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for name, df in sheets:
            df = df.dropna(axis=1, how="all")
            df = df[sorted(df.columns, key=lambda c: c not in ("index", "rules", "group"))]   # what a row is about comes first
            df.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            ws.freeze_panes = "A2"
            for j, col in enumerate(df.columns, start=1):
                ws.cell(1, j).font = Font(bold=True)
                longest = max([len(str(col))] + [len(str(v)) for v in df[col].head(60) if isinstance(v, str)])
                ws.column_dimensions[get_column_letter(j)].width = min(60, max(12, longest + 2))
                if name in ("Weekly curves", "Rules", "Notes"):
                    continue
                for i, key in enumerate(df["figure"] if name == "Summary" else [col] * len(df), start=2):
                    cell = ws.cell(i, j)
                    if isinstance(cell.value, float):
                        cell.number_format = ("0.00%" if key in _PCT else "#,##0" if cell.value.is_integer() or abs(cell.value) >= 1000
                                              else "#,##0.00")
    buf.seek(0)
    return buf
