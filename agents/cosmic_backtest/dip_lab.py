"""
dip_lab.py - search for the best version of the dip-buy strategy on a fixed-capital account.

Why a separate harness: dip_strategy.py measures the strategy per Rs 1 lakh trade with unlimited money. A real
account has a fixed amount of capital, idle cash that earns a liquid-fund rate, and position limits. Here every buy
is a fraction of the account's current value, idle cash earns CASH_RATE, and the score is the account's daily
return, so Sharpe here means "return above a liquid fund per unit of account volatility".

No look-ahead, by construction:
  * Calls come from the engine replay (08:00 IST, timestamp only); windows end on ephemeris dates (dip_strategy).
  * Every filter and sizing input is computed from closes up to and including the dip day t.
  * The buy fills at the OPEN of the next session (t+1). Stops trigger on a close and sell at the next open.
  * Position size uses the account value at the previous close.

Layers searched (all optional):
  calls      confidence, minimum window length, one buy per sector per day vs one per call
  entry      dip threshold
  regime     Nifty 50 / sector above or below its 200-day average
  momentum   sector's 6-month return vs the Nifty 50
  exits      stop-loss (or the window end, as before)
  sizing     fraction of the account per buy, x2 amplifiers (long windows, market crash, deep dip),
             volatility targeting, per-sector cap
The same layers can run on "every dip, fixed hold" events (no Cosmic calls) to see what the calls add.

Prices are price indices (no dividends); positions accrue DIV_YIELD a year as a stand-in for ETF dividends
net of expenses.
"""

import itertools
import math
import os
import pickle
import sys
import time

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_gold, dip_prices, dip_strategy as ds

CASH_RATE = 0.065                    # liquid fund, also the Sharpe risk-free rate
DIV_YIELD = 0.010                    # index dividends net of ETF expense, per year
SESSIONS = 252
RF_D = (1 + CASH_RATE) ** (1 / SESSIONS) - 1
DIV_D = (1 + DIV_YIELD) ** (1 / SESSIONS) - 1
START = pd.Timestamp("2008-01-01")
HS = 0.0005
CAPITAL = 1e7                        # Rs 1 crore account by default
STOPS = (None, -0.15, -0.25)
NOCOSMIC_HOLDS = (30, 91, 182, 365, 548)

# The 17 index symbols judged on 2026-12-05 to have a liquid NSE ETF; the frozen Selective/Scaled strategies trade only
# these. A full recheck on 2026-12-13 (dip_live.ETFS) found 6 more with liquid ETFs (CNXINFRA, CNXMIDCAP, CNXSMALLCAP,
# CNXCONSUMPTION, CNXENERGY, NIFTY_EV) and 4 with thin ones. Adding the 6 lowers all three frozen strategies' Sharpe
# (core 0.90 -> 0.78, blended 0.875 -> 0.71, wide 0.86 -> 0.69), almost all via CNXINFRA. The list stays as frozen.
ETF17 = ["NIFTY", "BANKNIFTY", "NIFTYJR", "CNXPSUBANK", "NIFTYPVTBANK", "CNXIT", "CNXPHARMA", "NIFTY_IND_DEFENCE",
         "CNXFMCG", "CNXREALTY", "CNXMETAL", "CNXAUTO", "NIFTY_HEALTHCARE", "CNXFINANCE", "NIFTY_FINSEREXBNK",
         "NIFTY_OIL_AND_GAS", "CNX500"]

# Frozen 2026-12-05 for the forward test; do not tune it after this. Selected on 2008-2026 at once,
# from ~100k setups, picked off a flat neighbourhood. Full period: CAGR 14.1%, vol 8.1%, Sharpe 0.90 over 6.5%
# cash, max DD -13.3%; random timing of the same windows ranks it at the 99th percentile (200 draws).
# Rules: a bullish HIGH/MEDIUM call whose window runs >= 201 days from the signal day; the sector index
# closes down >= 3% inside the window; NIFTY closes below its 200-day average; the sector's 126-day return
# trails NIFTY's. Buy at the next open, 5% of equity scaled by 20%/60-day vol (0.5x-2x), at most 25% per
# sector, one buy per index per day, no leverage. Sell at the window's last close, or at the next open after
# a close 25% below the entry.
FINAL_STRATEGY = {"conf": "all", "min_wlen": 201, "one_per_day": True, "dip": -0.03, "regime": "nifty_down",
                  "mom": "neg", "stop": -0.25, "frac": 0.05, "sec_cap": 0.25, "voltarget": True, "amp": "none",
                  "universe": "etf17"}

# Scaled and Scaled + 6-month calls switched to Hybrid on 2026-12-14. The original 2% reference
# is multiplied by 0.75–1.5 at the previous close, before dip depth, tier and volatility.
BLENDED_STRATEGY = {"conf": "all", "min_wlen": 201, "one_per_day": True, "dip": -0.015, "regime": "nifty_down",
                    "mom": "neg", "stop": -0.25, "frac": 0.02, "sizing": "hybrid", "prop": 1, "prop_ref": -0.03, "prop_cap": 3.0,
                    "tier_w": 0.25, "sec_cap": 0.5, "voltarget": True, "amp": "none", "universe": "etf17"}

# The 32–200 day calls still buy at half size on the same 17 eligible indices.
WIDE_STRATEGY = dict(BLENDED_STRATEGY, short_min=32, short_w=0.5)

# "Balanced, 1.5% trigger, ticket grows" (2026-12-13, at the user's request): the Flat Rs 1 lakh 'Balanced' rule with
# each buy a fixed share of the account instead of a fixed Rs 1 lakh. Buys 1.5%+ dips at 1x, growing in proportion to
# 6x at a 9% fall; one buy per index a day, the longest call taking it; no market/sector filter, no volatility sizing,
# no stop, no sector cap (cash is the only limit), all 37 indices. frac 0.21175% = Rs 1 lakh / Rs 4.72 cr, the most the
# 400-day fixed-ticket rule ever had invested, so the size uses hindsight. Picked as the best of many Flat sizing rules
# on 2008-2026 with 400+ day calls (Sharpe 0.69, CAGR 12.97%, max DD -16.6%, 1,568 buys on 5 indices).
# 2026-12-14, at the user's request, the minimum window moved from 400 to 365 days to bring in the engine's 1-year
# Jupiter calls on Bank Nifty and Fin Services; re-frozen that day. Full period: Sharpe 0.746, CAGR 14.48%, max DD
# -18.5%, 33.7% invested, 2,329 buys on 7 indices. Knife-edge: the Jupiter calls are mostly exactly 365 days, so 366
# gives Sharpe 0.68; and the one shorter Jupiter call on banks (337 days, Jan-Dec 2008) is what sinks a 201-day cut-off.
BALANCED15_GROW_STRATEGY = {"conf": "all", "min_wlen": 365, "one_per_day": True, "longest_wins": True, "dip": -0.015,
                            "regime": "none", "mom": "none", "stop": None, "frac": 0.0021175, "prop": 1,
                            "prop_ref": -0.015, "prop_cap": 6.0, "sec_cap": 1.0, "gross_cap": 1.0, "voltarget": False,
                            "amp": "none", "universe": None}

# "Other sectors: buy when a 6-month call starts" (2026-12-14, at the user's request): a strategy for the sectors the
# strategies above never trade, because the engine gives them no calls of 201+ days. No dip needed: buy the sector at the
# next open after a bullish HIGH/MEDIUM call of 32+ days starts (in practice the engine's ~182-day calls, plus Mars calls
# on Defence), 10% of equity scaled by 20%/60-day vol (0.5x-2x), at most 25% per sector, one buy per index a day; sell
# at the close of the last session on or before 182 days after the buy; no stop, no market filter. Universe: Auto, FMCG,
# Realty, Energy, Oil & Gas and Defence (the user's list of missing sectors that have a liquid ETF; Chemicals and Railways
# have no index, Tourism and Commodities thin ETFs, Housing none). Picked from ~35,000 setups on 2008-2026 (34k dip-buy
# setups, which were weaker, and 1,152 call-start ones). Full period: Sharpe 0.86, CAGR 10.3%, max DD -5.9%, XIRR 22%,
# 19% invested, 74 buys; each half 0.61 / 1.05; random timing (each sector's call starts shifted) beats 200 of 200 draws;
# deflated Sharpe 0.85; daily correlation 0.33 with WIDE. Without Defence (trades from 2022 only) Sharpe 0.65.
OTHER6 = ["CNXAUTO", "CNXENERGY", "CNXFMCG", "CNXREALTY", "NIFTY_IND_DEFENCE", "NIFTY_OIL_AND_GAS"]
CALLSTART_STRATEGY = {"entry": "call_start", "hold": 182, "conf": "all", "min_wlen": 32, "one_per_day": True,
                      "longest_wins": True, "dip": 0.0, "regime": "none", "mom": "none", "stop": None, "frac": 0.10,
                      "prop": 0, "sec_cap": 0.25, "gross_cap": 1.0, "voltarget": True, "amp": "none",
                      "universe": OTHER6}

# The merged account shares cash and index caps. Scaled buys first and uses only its own exposure for Hybrid.
# These overrides apply only to the merged account. The standalone strategies keep their original rules.
COMBO_WIDE_OTHER = {"parts": [
    dict(WIDE_STRATEGY, short_exclude=OTHER6, tier_above200=True),
    dict(CALLSTART_STRATEGY, hold=155, market_vol_target=0.20, market_mult_cap=1.5, ticket_cap=0.20),
]}


COMBO_WIDE_OTHER_GOLD = dict(COMBO_WIDE_OTHER, gold=True)


def lab_dir():
    from agents.cosmic_backtest.prices import data_dir
    d = os.path.join(data_dir(), "dip_lab")
    os.makedirs(d, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Data preparation (once, cached)
# ---------------------------------------------------------------------------

def _features(C, nifty_col):
    """Per-day features from closes up to and including that day. C is a DataFrame (calendar x index)."""
    sma200 = C.rolling(200, min_periods=200).mean()
    ret = C / C.shift(1) - 1
    mom126 = C / C.shift(126) - 1
    vol60 = ret.rolling(60, min_periods=40).std() * math.sqrt(SESSIONS)
    hi252 = C.rolling(252, min_periods=60).max()
    return {
        "above200": (C > sma200).values,
        "has200": sma200.notna().values,
        "mom_rel": (mom126.sub(mom126[nifty_col], axis=0)).values,
        "vol60": vol60.values,
        "dd252": (C / hi252 - 1).values,
    }


def prepare(refresh=False, log=print):
    path = os.path.join(lab_dir(), "prepared.pkl")
    if os.path.exists(path) and not refresh:
        with open(path, "rb") as f:
            return pickle.load(f)
    t0 = time.time()
    closes, opens = dip_prices.load_closes(), dip_prices.load_opens()
    market = ds.Market(closes, opens=opens)
    cal = market.calendar[market.calendar >= START - pd.Timedelta(days=420)]
    names = sorted(k for k in closes if k in ds.LAUNCH_DATES)
    col = {k: i for i, k in enumerate(names)}
    C = pd.DataFrame({k: closes[k].reindex(cal) for k in names}, index=cal)
    O = pd.DataFrame({k: opens[k].reindex(cal) for k in names}, index=cal)
    for k in names:  # nothing before launch; carry the last close over gaps for valuation only
        launch = pd.Timestamp(ds.LAUNCH_DATES[k])
        C.loc[C.index < launch, k] = np.nan
        O.loc[O.index < launch, k] = np.nan
    Cv = C.ffill()
    feats = _features(Cv, "NIFTY")
    tpos = {d: i for i, d in enumerate(cal)}
    first_t = int(cal.searchsorted(START))
    dret = {k: market.daily_return(k) for k in names}

    def fill_after(t):
        """Next session after t with an open price for this column, or None."""
        return t + 1 if t + 1 < len(cal) else None

    # Cosmic events: every dip inside every call's window (all confidences; filters pick later)
    buckets, _ = ds.build_buckets(ds.load_bullish_days(confidences=("HIGH CONFIDENCE", "MEDIUM CONFIDENCE")))
    ev = []
    for b in buckets:
        k = b["index"]
        if k not in col:
            continue
        i = col[k]
        s = closes[k]
        start = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[k], START)
        end = pd.Timestamp(b["window_end"])
        inside = s.index[(s.index >= start) & (s.index <= end)]
        if not len(inside) or inside[-1] not in tpos:
            continue
        exit_t = tpos[inside[-1]]
        # still open only if a session can fall between the last close and the window end (a window ending
        # on the weekend after the last close is over: its last session was the last close)
        nxt = market.last_day + pd.Timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += pd.Timedelta(days=1)
        is_open = end >= nxt
        wlen = (end - max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))).days
        r = dret[k]
        for d in r[(r.index >= start) & (r.index < inside[-1]) & (r <= -0.01)].index:
            if d not in tpos:
                continue
            t = tpos[d]
            f = fill_after(t)
            if f is None or f >= exit_t or not np.isfinite(O.values[f, i]):
                continue
            ev.append((b["id"], i, t, f, float(r.loc[d]), exit_t, int(is_open), wlen,
                       1 if b["confidence"] == "HIGH CONFIDENCE" else 0))
    E = pd.DataFrame(ev, columns=["bucket", "col", "t", "fill", "dip", "exit", "is_open", "wlen", "high"])

    # No-Cosmic events: every dip in every index, held a fixed number of calendar days
    nc = []
    for k in names:
        i = col[k]
        r = dret[k]
        for d in r[(r.index >= START) & (r <= -0.01)].index:
            if d not in tpos:
                continue
            t = tpos[d]
            f = fill_after(t)
            if f is None or not np.isfinite(O.values[f, i]):
                continue
            for h in NOCOSMIC_HOLDS:
                end = cal[f] + pd.Timedelta(days=h)
                if end > market.last_day:
                    e, op = len(cal) - 1, 1
                else:
                    e, op = int(cal.searchsorted(end, side="right")) - 1, 0
                if e <= f:
                    continue
                nc.append((-1, i, t, f, float(r.loc[d]), e, op, h, 0, h))
    N = pd.DataFrame(nc, columns=["bucket", "col", "t", "fill", "dip", "exit", "is_open", "wlen", "high", "hold"])

    data = {"cal": cal, "names": names, "C": Cv.values, "O": O.values, "feats": feats, "first_t": first_t,
            "events": E, "nocosmic": N, "buckets": buckets, "last_day": market.last_day}
    for key in ("events", "nocosmic"):
        data[key] = _add_event_features(data[key], data)
    with open(path, "wb") as f:
        pickle.dump(data, f)
    log("prepared %d cosmic events, %d no-cosmic events in %.0fs" % (len(E), len(N), time.time() - t0))
    return data


def _add_event_features(E, data):
    C, O, F = data["C"], data["O"], data["feats"]
    t, i = E["t"].values, E["col"].values
    nifty = data["names"].index("NIFTY")
    E = E.copy()
    E["nifty_above200"] = F["above200"][t, nifty] & F["has200"][t, nifty]
    E["sec_above200"] = F["above200"][t, i]
    E["sec_has200"] = F["has200"][t, i]
    E["mom_rel"] = F["mom_rel"][t, i]
    E["vol60"] = F["vol60"][t, i]
    E["nifty_dd"] = F["dd252"][t, nifty]
    E["entry"] = O[E["fill"].values, i]
    # stop exits: first close at or below entry*(1+s) after the fill, sold at the next open
    for s in STOPS[1:]:
        ex_t, ex_open = E["exit"].values.copy(), np.zeros(len(E), dtype=bool)
        for n, (f, e, c, px) in enumerate(zip(E["fill"].values, E["exit"].values, i, E["entry"].values)):
            seg = C[f + 1:e, c]
            hit = np.nonzero(seg <= px * (1 + s))[0]
            if len(hit):
                tt = f + 1 + hit[0]
                if tt + 1 <= e:
                    ex_t[n], ex_open[n] = tt + 1, True
                else:
                    ex_t[n] = e
        E["exit_s%d" % int(-s * 100)] = ex_t
        E["exitopen_s%d" % int(-s * 100)] = ex_open
    return E


# ---------------------------------------------------------------------------
# Account simulation
# ---------------------------------------------------------------------------

def market_multiplier(cfg, nifty_vol):
    """Nifty's annualised volatility at the signal close. Missing history gives a neutral multiplier."""
    target = cfg["market_vol_target"]
    vol = np.where(np.isfinite(nifty_vol), nifty_vol, target)
    return np.minimum(cfg["market_mult_cap"], target / np.maximum(vol, 0.05))


def volatility_multiplier(cfg, sector_vol, nifty_vol=None):
    """Shared replay and next-open sizing for a scalar or a batch of signals."""
    vol = np.where(np.isfinite(sector_vol), sector_vol, 0.20)
    mult = np.clip(0.20 / np.maximum(vol, 0.05), 0.5, 2.0)
    if cfg.get("market_vol_target"):
        mult *= market_multiplier(cfg, nifty_vol)
    if "ticket_cap" in cfg:
        # The call-start ticket has a fixed base. Its minimum stays at 20% of that base.
        mult = np.minimum(mult, cfg["ticket_cap"] / cfg["frac"])
    return mult


def select(E, cfg):
    """Apply the call/entry/regime/momentum filters; return the events that buy, with a size multiplier."""
    m = np.ones(len(E), dtype=bool)
    if cfg.get("conf") == "high":
        m &= E["high"].values == 1
    is_long = E["wlen"].values >= cfg.get("min_wlen", 0)
    short_w = cfg.get("short_w", 0.0)
    if short_w:  # shorter calls count too, from short_min days, at short_w of the size
        short = E["wlen"].values >= cfg.get("short_min", 0)
        if cfg.get("short_exclude"):
            short &= ~np.isin(E["col"].values, cfg["short_exclude"])
        m &= is_long | short
    else:
        m &= is_long
    m &= E["dip"].values <= cfg.get("dip", -0.01)
    if "hold" in E.columns and cfg.get("hold"):
        m &= E["hold"].values == cfg["hold"]
    if cfg.get("universe") is not None:
        m &= np.isin(E["col"].values, cfg["universe"])
    # regime/momentum filters: events that fail them are dropped, or kept at tier_w of the size (blended)
    core = np.ones(len(E), dtype=bool)
    reg = cfg.get("regime", "none")
    if reg == "nifty_up":
        core &= E["nifty_above200"].values
    elif reg == "nifty_down":
        core &= ~E["nifty_above200"].values
    elif reg == "sector_up":
        core &= E["sec_above200"].values & E["sec_has200"].values
    elif reg == "sector_down":
        core &= ~E["sec_above200"].values & E["sec_has200"].values
    mom = cfg.get("mom", "none")
    if mom == "pos":
        core &= np.nan_to_num(E["mom_rel"].values, nan=-9) > 0
    elif mom == "neg":
        core &= np.nan_to_num(E["mom_rel"].values, nan=9) < 0
    tier_w = cfg.get("tier_w", 0.0)
    if not tier_w:
        m &= core
    elif cfg.get("tier_above200"):
        # Discard this dip. A subsequent recovery alone cannot trigger a purchase.
        m &= core | ~E["sec_has200"].values | E["sec_above200"].values
    E = E.assign(_core=core, _long=is_long)
    S = E[m]
    if cfg.get("one_per_day", True):
        # one buy per index per day; a long call wins over a short one, then one that passes the filters
        if cfg.get("longest_wins"):   # then the call with the longest window (Balanced); off for the 2026-12-05 strategies
            S = S.sort_values(["fill", "col", "_long", "_core", "wlen", "bucket"],
                              ascending=[True, True, False, False, False, True]).drop_duplicates(["col", "fill"], keep="first")
        else:
            S = S.sort_values(["fill", "col", "_long", "_core", "bucket"], ascending=[True, True, False, False, True]) \
                 .drop_duplicates(["col", "fill"], keep="first")
    mult = np.where(S["_core"].values, 1.0, float(tier_w))
    if short_w:
        mult *= np.where(S["_long"].values, 1.0, float(short_w))
    prop = cfg.get("prop", 0)
    if prop:
        # size grows with the drop: a dip of prop_ref (3%) buys the base size; capped at prop_cap x
        mult *= np.clip((S["dip"].values / cfg.get("prop_ref", -0.03)) ** prop, 0.0, cfg.get("prop_cap", 3.0))
    amp = cfg.get("amp", "none")
    if amp == "longwin":
        mult *= np.where(S["wlen"].values > 400, 2.0, 1.0)
    elif amp == "crash":
        mult *= np.where(np.nan_to_num(S["nifty_dd"].values) <= -0.20, 2.0, 1.0)
    elif amp == "deepdip":
        mult *= np.where(S["dip"].values <= -0.03, 2.0, 1.0)
    if cfg.get("voltarget"):
        nifty_vol = S["nifty_vol60"].values if cfg.get("market_vol_target") else None
        mult *= volatility_multiplier(cfg, S["vol60"].values, nifty_vol)
    return S, mult


def base_fraction(cfg, invested):
    """Base ticket as a share of equity for all orders following the same close."""
    frac = cfg.get("frac", 0.05)
    if cfg.get("sizing") == "hybrid":
        progress = min(1.0, max(0.0, (invested - 0.20) / 0.20))
        return frac * (0.75 + 0.75 * progress)
    return frac


def _plan(data, cfg, events=None):
    """One rule set's buys: the selected events, their size multipliers and exits."""
    E = events_for(data, cfg) if events is None else events
    uni = ETF17 if cfg.get("universe") == "etf17" else cfg.get("universe")
    if uni is not None and len(uni) and isinstance(uni[0], str):   # index names -> columns
        cfg = dict(cfg, universe=[data["names"].index(x) for x in uni])
    if cfg.get("short_exclude"):
        cfg = dict(cfg, short_exclude=[i for i, name in enumerate(data["names"]) if name in cfg["short_exclude"]])
    if cfg.get("market_vol_target"):
        nifty = data["names"].index("NIFTY")
        E = E.assign(nifty_vol60=data["feats"]["vol60"][E["t"].values, nifty])
    S, mult = select(E, cfg)
    stop = cfg.get("stop")
    if stop is None:
        ex_t, ex_open = S["exit"].values, np.zeros(len(S), dtype=bool)
    else:
        key = int(-stop * 100)
        ex_t, ex_open = S["exit_s%d" % key].values, S["exitopen_s%d" % key].values
    still_open = S["is_open"].values.astype(bool) & (ex_t == S["exit"].values)  # window not over at last day
    return S, mult, np.asarray(ex_t), np.asarray(ex_open, dtype=bool), still_open


def simulate(data, cfg, end_t=None, events=None, record=False):
    """
    Daily account value as a multiple of starting capital (1.0 at START). Returns dict of series/arrays.
    cfg may be {"parts": [cfg_a, cfg_b, ...]} (COMBO_*): one account running several rule sets. Each part sizes its
    buys on the whole account and they share the cash; a per-index cap counts every part's holdings in that index;
    Hybrid sizing reads the part's own holdings as a share of the account. On the same open an earlier part buys
    first. `events` is then a list with one entry (or None) per part.
    """
    parts = cfg.get("parts") or [cfg]
    K = len(parts)
    evs = (list(events) if events is not None else [None] * K) if cfg.get("parts") else [events]
    plans = [_plan(data, p, e) for p, e in zip(parts, evs)]
    if K == 1:
        S, mult, ex_t, ex_open, still_open = plans[0]
        part = np.zeros(len(S), dtype=int)
    else:
        S = pd.concat([pl[0] for pl in plans], ignore_index=True)
        mult, ex_t, ex_open, still_open = (np.concatenate([pl[j] for pl in plans]) for j in range(1, 5))
        part = np.concatenate([np.full(len(pl[0]), k, dtype=int) for k, pl in enumerate(plans)])
    C, O = data["C"], data["O"]
    T = len(data["cal"]) if end_t is None else end_t
    t0 = data["first_t"]
    sec_cap = [p.get("sec_cap", 0.25) for p in parts]
    gross_cap = [p.get("gross_cap", 1.0) for p in parts]
    buy_cost, sell_cost = ds.cost_model(cfg.get("half_spread", HS))   # half_spread: the cost sensitivity table
    b_rate = buy_cost(1.0)  # proportional part; buy cost has no fixed fee

    buys_by_t = {}
    for n, f in enumerate(S["fill"].values):
        buys_by_t.setdefault(int(f), []).append(n)
    cols = S["col"].values
    units = np.zeros(C.shape[1])
    sleeve = np.zeros((K, C.shape[1])) if K > 1 else None   # each part's own units (a combo's Hybrid input)
    pos_units = np.zeros(len(S))
    sells_open, sells_close = {}, {}
    capital = float(cfg.get("capital", CAPITAL))   # rupees: the DP charge per sell is a fixed Rs 15.34
    gold = dip_gold.Book(data, cfg, record) if cfg.get("gold") else None
    cash, eq = capital, np.full(T, np.nan)
    eq[:t0] = capital
    expo = np.zeros(T)
    part_expo = np.zeros((K, T)) if K > 1 else expo[None, :]
    n_buys = 0
    n_buys_part = [0] * K
    trades = {} if record else None
    prev_close = np.nan_to_num(C[t0 - 1])
    turnover = 0.0
    for t in range(t0, T):
        close = np.nan_to_num(C[t])
        opn = np.where(np.isfinite(O[t]), O[t], close)
        cash *= 1 + RF_D
        cash += DIV_D * float(units @ prev_close)
        if gold:
            # Use the prior ETF mark. No sale at tonight's close can fund this morning's equity buys.
            account = cash + float(units @ prev_close) + gold.value
        # stop exits at the open
        for n in sells_open.pop(t, ()):
            g = pos_units[n] * opn[cols[n]]
            cash += g - sell_cost(g)
            units[cols[n]] -= pos_units[n]
            if K > 1:
                sleeve[part[n], cols[n]] -= pos_units[n]
            turnover += g
            if record:
                trades[n].update(exit_t=t, proceeds=g - sell_cost(g), exit_open=True)
        # buys at the open, sized on the previous close
        if t in buys_by_t:
            # Neither opening stops nor earlier orders in this batch change the sizing input.
            f_frac = [base_fraction(p, part_expo[k, t - 1]) for k, p in enumerate(parts)]
            equity = account if gold else cash + float(units @ prev_close)
            for n in buys_by_t[t]:
                c, k = cols[n], part[n]
                amt = f_frac[k] * mult[n] * equity
                held_sec = units[c] * prev_close[c]
                held_all = float(units @ prev_close)
                amt = min(amt, sec_cap[k] * equity - held_sec, gross_cap[k] * equity - held_all, cash / (1 + b_rate))
                if amt < 0.2 * f_frac[k] * equity:
                    continue
                px = opn[c]
                u = amt / px
                cash -= amt * (1 + b_rate)
                units[c] += u
                if K > 1:
                    sleeve[k, c] += u
                pos_units[n] = u
                n_buys += 1
                n_buys_part[k] += 1
                turnover += amt
                et = int(ex_t[n])
                if still_open[n] or et >= T:
                    pass  # held to the end of the data / of this run
                elif ex_open[n]:
                    sells_open.setdefault(et, []).append(n)
                else:
                    sells_close.setdefault(et, []).append(n)
                if record:
                    trades[n] = {"n": n, "col": c, "fill_t": t, "amt": amt, "size_pct": amt / equity,
                                 "px": px, "exit_t": None, "proceeds": None,
                                 "wlen": int(S["wlen"].values[n]), "mult": float(mult[n]), "part": int(k)}
        if gold:
            cash = gold.rebalance(t, account, cash, buy_cost, sell_cost)
        # window-end exits at the close
        for n in sells_close.pop(t, ()):
            g = pos_units[n] * close[cols[n]]
            cash += g - sell_cost(g)
            units[cols[n]] -= pos_units[n]
            if K > 1:
                sleeve[part[n], cols[n]] -= pos_units[n]
            turnover += g
            if record:
                trades[n]["exit_t"], trades[n]["proceeds"] = t, g - sell_cost(g)
        inv = float(units @ close)
        invested = inv + (gold.value if gold else 0.)
        eq[t] = cash + invested
        expo[t] = invested / eq[t] if eq[t] > 0 else 0.0
        if gold:
            gold.weights[t] = gold.value / eq[t]
        if K > 1:
            part_expo[:, t] = (sleeve @ close) / eq[t] if eq[t] > 0 else 0.0
        prev_close = close
    if gold:
        turnover += gold.turnover
        n_buys += gold.buys
    out = {"equity": eq / capital, "n_buys": n_buys, "turnover": turnover / capital,
           "exposure": float(expo[t0:T].mean()), "exposure_series": expo,
           "n_buys_part": n_buys_part, "part_exposure": part_expo}
    if record:
        if gold:
            out["gold"] = gold
        out["trades"] = [trades[k] for k in sorted(trades)]
        out["selected"], out["mult"] = S, mult   # every buy the rules asked for, bought or not
        out["cash"], out["units"] = cash, units.copy()  # rupees and index units at the last day
    return out


def placebo_events(data, market, rng, cfg):
    """
    Random-timing control on the account: every call's window moves by one random circular offset per index
    (lengths kept; a window that would wrap past the end is placed independently), and the dips inside the
    moved windows become events, with the same features and stops as the real ones.
    """
    cal = data["cal"]
    T = len(cal)
    col = {k: i for i, k in enumerate(data["names"])}
    first_t = data["first_t"]
    dips, rows, offs = {}, [], {}
    for b in data["buckets"]:
        k = b["index"]
        if k not in col:
            continue
        i = col[k]
        if k not in dips:
            r = market.daily_return(k)
            r = r[(r.index >= START) & (r <= -0.01)]
            tt = cal.get_indexer(r.index)
            ok = tt >= 0
            dips[k] = (tt[ok], r.values[ok])
        lo = max(first_t, int(cal.searchsorted(market.launch[k])))
        start = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[k], START)
        end = pd.Timestamp(b["window_end"])
        s_t = int(cal.searchsorted(start))
        e_t = min(int(cal.searchsorted(end, side="right")) - 1, T - 1)
        n = e_t - s_t
        span = T - lo
        if n < 1 or span <= n + 1:
            continue
        kk = offs.setdefault(k, int(rng.integers(0, span)))
        ns = lo + (s_t - lo + kk) % span
        if ns + n > T - 1:
            ns = int(rng.integers(lo, T - 1 - n))
        ne = ns + n
        wlen = (end - max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))).days
        tt, dv = dips[k]
        sel = (tt >= ns) & (tt + 1 < ne)
        for t, dv1 in zip(tt[sel], dv[sel]):
            if not np.isfinite(data["O"][t + 1, i]):
                continue
            rows.append((b["id"], i, int(t), int(t + 1), float(dv1), ne, 0, wlen,
                         1 if b["confidence"] == "HIGH CONFIDENCE" else 0))
    E = pd.DataFrame(rows, columns=["bucket", "col", "t", "fill", "dip", "exit", "is_open", "wlen", "high"])
    # cheap pre-filter on what needs no features, then features (incl. stops) only for those
    minw = min(cfg.get("min_wlen", 0), cfg.get("short_min", 0)) if cfg.get("short_w") else cfg.get("min_wlen", 0)
    E = E[(E["wlen"] >= minw) & (E["dip"] <= cfg.get("dip", -0.01))]
    if cfg.get("conf") == "high":
        E = E[E["high"] == 1]
    uni = cfg.get("universe")
    if uni == "etf17":
        uni = [data["names"].index(x) for x in ETF17]
    if uni is not None:
        E = E[E["col"].isin(uni)]
    return _add_event_features(E.reset_index(drop=True), data)


def callstart_events(data, holds=(182,), rng=None, min_wl=3):
    """
    Call-start events (CALLSTART_STRATEGY): one per call (bucket) and hold, no dip needed. The call is known at 08:00 IST
    on its first day; the buy fills at the next session's open, and is sold at the close of the last session on or before
    `hold` calendar days after the fill. `dip` is 0 and `wlen` is the call's window length, so select() filters as usual.
    rng: random-timing control - each index's call starts move by one random circular offset over its tradable span
    (counts, lengths and the sector mix kept).
    """
    names, cal, O = data["names"], data["cal"], data["O"]
    T = len(cal)
    col = {k: i for i, k in enumerate(names)}
    lo_of, off = {}, {}
    for i in range(O.shape[1]):
        fin = np.nonzero(np.isfinite(O[:, i]))[0]
        lo_of[i] = max(int(fin[0]), data["first_t"]) if len(fin) else T
        if rng is not None:
            off[i] = int(rng.integers(1, max(T - 1 - lo_of[i], 2)))
    after_last = data["last_day"] + pd.Timedelta(days=1)   # the next weekday after the data (as prepare's is_open)
    while after_last.weekday() >= 5:
        after_last += pd.Timedelta(days=1)
    rows = []
    for b in data["buckets"]:
        k = b["index"]
        if k not in col:
            continue
        i = col[k]
        st0 = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]))
        wl = (pd.Timestamp(b["window_end"]) - st0).days
        if wl < min_wl:
            continue
        t = int(cal.searchsorted(max(st0, START)))
        if rng is not None:
            lo = lo_of[i]
            if t < lo:
                continue
            t = lo + (t - lo + off[i]) % (T - 1 - lo)
        if t + 1 >= T or not np.isfinite(O[t + 1, i]):
            continue
        for hold in holds:
            end = cal[t + 1] + pd.Timedelta(days=hold)
            e, op = (T - 1, 1) if end >= after_last else (int(cal.searchsorted(end, side="right")) - 1, 0)
            if e <= t + 1:
                continue
            rows.append((b["id"], i, t, t + 1, 0.0, e, op, wl, 1 if b["confidence"] == "HIGH CONFIDENCE" else 0, hold))
    E = pd.DataFrame(rows, columns=["bucket", "col", "t", "fill", "dip", "exit", "is_open", "wlen", "high", "hold"])
    return _add_event_features(E, data)


def events_for(data, cfg):
    """The events a strategy buys from: dips inside call windows, or call starts (cached per data)."""
    if cfg.get("entry") != "call_start":
        return data["events"]
    key = ("_callstart", cfg["hold"])
    if key not in data:
        data[key] = callstart_events(data, holds=(cfg["hold"],))
    return data[key]


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def metrics(eq, data, t_from=None, t_to=None):
    t_from = data["first_t"] if t_from is None else t_from
    t_to = len(eq) if t_to is None else t_to
    e = eq[t_from - 1:t_to]
    e = e[np.isfinite(e)]
    r = e[1:] / e[:-1] - 1
    if len(r) < 20:
        return None
    ex = r - RF_D
    years = len(r) / SESSIONS
    peak = np.maximum.accumulate(e)
    sd = r.std(ddof=1)
    return {
        "cagr": float((e[-1] / e[0]) ** (1 / years) - 1),
        "vol": float(sd * math.sqrt(SESSIONS)),
        "sharpe": float(ex.mean() / sd * math.sqrt(SESSIONS)) if sd > 0 else 0.0,
        "sharpe_rf0": float(r.mean() / sd * math.sqrt(SESSIONS)) if sd > 0 else 0.0,
        "max_dd": float((e / peak - 1).min()),
        "final": float(e[-1] / e[0]),
        "sortino": float(ex.mean() / (r[r < 0].std(ddof=1) or 1) * math.sqrt(SESSIONS)),
    }


def buy_and_hold(data, name):
    i = data["names"].index(name)
    C = data["C"][:, i]
    t0 = data["first_t"]
    eq = np.full(len(C), np.nan)
    eq[:t0] = 1.0
    units = 1.0 / C[t0]
    v = 1.0
    for t in range(t0, len(C)):
        v = units * C[t]
        units *= 1 + DIV_D  # dividends reinvested
        eq[t] = v
    return eq


# ---------------------------------------------------------------------------
# Deflated Sharpe (Bailey & Lopez de Prado 2014)
# ---------------------------------------------------------------------------

def deflated_sharpe(sr_ann, n_obs, n_trials, sr_trials_ann, skew=0.0, kurt=3.0):
    """Probability that the true Sharpe is above zero after picking the best of n_trials (annualised in/out)."""
    from statistics import NormalDist
    nd = NormalDist()
    sr = sr_ann / math.sqrt(SESSIONS)
    var_trials = np.var(np.asarray(sr_trials_ann) / math.sqrt(SESSIONS), ddof=1)
    emc = 0.5772156649
    sr0 = math.sqrt(var_trials) * ((1 - emc) * nd.inv_cdf(1 - 1 / n_trials) + emc * nd.inv_cdf(1 - 1 / (n_trials * math.e)))
    z = (sr - sr0) * math.sqrt(n_obs - 1) / math.sqrt(1 - skew * sr + (kurt - 1) / 4 * sr ** 2)
    return float(nd.cdf(z)), float(sr0 * math.sqrt(SESSIONS))


# ---------------------------------------------------------------------------
# Grid search (parallel)
# ---------------------------------------------------------------------------

_DATA = None


def _init():
    global _DATA
    _DATA = prepare()


def _score(cfg):
    out = simulate(_DATA, cfg, events=_DATA["nocosmic"] if cfg.get("nocosmic") else None)
    m = metrics(out["equity"], _DATA)
    if m:
        m["exposure"] = out["exposure"]
        m["turnover_pa"] = out["turnover"] / ((len(_DATA["cal"]) - _DATA["first_t"]) / SESSIONS)
    return cfg, m, out["n_buys"]


def grid(space):
    keys = list(space)
    for vals in itertools.product(*(space[k] for k in keys)):
        yield dict(zip(keys, vals))


def run_grid(space, workers=6, log=print, fixed=None):
    from concurrent.futures import ProcessPoolExecutor
    cfgs = [dict(fixed or {}, **c) for c in grid(space)]
    log("grid: %d configs" % len(cfgs))
    t0 = time.time()
    rows = []
    with ProcessPoolExecutor(max_workers=workers, initializer=_init) as ex:
        for n, (cfg, m, nb) in enumerate(ex.map(_score, cfgs, chunksize=16)):
            if m:
                rows.append(dict(cfg, n_buys=nb, **m))
            if (n + 1) % 2000 == 0:
                log("  %d/%d (%.0fs)" % (n + 1, len(cfgs), time.time() - t0))
    log("grid done in %.0fs" % (time.time() - t0))
    return pd.DataFrame(rows)


if __name__ == "__main__":
    d = prepare(refresh="--refresh" in sys.argv)
    print(len(d["events"]), len(d["nocosmic"]))
