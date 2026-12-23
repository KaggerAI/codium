"""
etfs.py - which ETF to trade for each index, and ETF prices.

Candidates: dip_live.ETFS, NSE's full ETF list rechecked on 13 Dec 2026 (every fund house; kept only if its 1-year
return matched the index).

Each week (or on demand) every candidate of the indices your strategy trades is measured from TradingView daily bars:
  adv_cr   median Rs crore traded a day over the last 60 sessions (volume x close): can your order fill near the price?
  te       tracking error: yearly standard deviation of (ETF daily return - index daily return), last 250 sessions
  td       tracking difference: ETF 1-year return - index 1-year return (expense ratio and cash drag show up here)

The pick for an index: among ETFs whose tracking error is within 1 point a year of the best and whose tracking
difference is within 0.5 point of the best, the most traded one. An ETF you already hold for that index wins if it
qualifies (no churn). An order over 10% of the pick's daily turnover gets a warning (use the limit; it may fill in
parts, or split it with an alternate).
"""

import datetime as dt
import json
import os
import time

import numpy as np
import pandas as pd

from agents.trading import store

TE_SLACK = 0.01
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
TD_SLACK = 0.005
ADV_WARN = 0.10


def _path(name):
    return os.path.join(os.path.dirname(store.DB_PATH), name)


def candidates(index):
    from agents.cosmic_backtest.dip_live import ETFS
    return [{"symbol": s, "amc": a, "adv_cr_listed": c} for s, a, c in ETFS.get(index, [])]


def index_of(symbol):
    """The index an ETF symbol tracks (from dip_live.ETFS), or None."""
    from agents.cosmic_backtest.dip_live import ETFS
    symbol = str(symbol).upper()
    for k, v in ETFS.items():
        if any(s == symbol for s, _a, _c in v):
            return k
    return None


def kind_of(symbol):
    """Rough class of an ETF symbol you hold that the strategy doesn't trade: gold, silver, liquid, debt, global, equity."""
    s = str(symbol).upper()
    for k, words in (("gold", ("GOLD",)), ("silver", ("SILVER",)), ("liquid", ("LIQUID", "LIQUIDCASE", "CASHIETF")),
                     ("debt", ("GILT", "BOND", "SDL", "GSEC", "BHARAT", "LTGILT", "TBILL", "MON10Y")),
                     ("global", ("NASDAQ", "MAFANG", "MON100", "HNGSNG", "MASPTOP", "S&P"))):
        if any(w in s for w in words):
            return k
    return "equity"


def _download(symbol, n_bars, minutes=False):
    from agents.cosmic_backtest import dip_prices
    df = dip_prices._download(symbol, tries=3, log=store.log, n_bars=n_bars, minutes=minutes)
    return df if df is None or minutes else dip_prices._daily(df)


def refresh_metrics(indices, log=store.log):
    """Measure every candidate ETF of these indices; saves etf_metrics.json and returns it."""
    from agents.cosmic_backtest import dip_prices
    closes = dip_prices.load_closes()
    out = {"at": time.time(), "etfs": {}}
    for idx in sorted(set(indices)):
        if idx not in closes:
            continue
        ix = closes[idx].dropna()
        for c in candidates(idx):
            sym = c["symbol"]
            df = _download(sym, 300)
            if df is None or len(df) < 40:
                log("no TradingView bars for %s" % sym)
                continue
            px = df["close"].astype(float)
            m = {"index": idx, "amc": c["amc"], "last_close": float(px.iloc[-1]), "last_date": px.index[-1].date().isoformat()}
            tv = (df["volume"].astype(float) * px).iloc[-60:]
            m["adv_cr"] = float(tv.median() / 1e7)
            j = pd.concat([px.pct_change(), ix.pct_change()], axis=1, keys=["e", "i"]).dropna().iloc[-250:]
            # drop days where either side has a bad print (splits, holidays misaligned)
            j = j[(j["e"].abs() < 0.2) & (j["i"].abs() < 0.2)]
            m["te"] = float((j["e"] - j["i"]).std() * np.sqrt(250)) if len(j) > 30 else None
            if len(j) >= 200:
                m["td"] = float((1 + j["e"]).prod() - (1 + j["i"]).prod())
            else:
                m["td"] = None
            out["etfs"][sym] = m
            time.sleep(0.5)
    with open(_path("etf_metrics.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    store.event("etfs", "measured %d ETFs for %d indices" % (len(out["etfs"]), len(set(indices))))
    return out


def metrics():
    try:
        with open(_path("etf_metrics.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"at": 0, "etfs": {}}


def pick(index, order_value=0.0, held=()):
    """The ETF to trade for `index`. held: symbols you hold now. Returns a dict with the pick and why."""
    cands = candidates(index)
    if not cands:
        return None
    met = metrics()["etfs"]
    rows = [dict(c, **met.get(c["symbol"], {})) for c in cands]
    measured = [r for r in rows if r.get("adv_cr") is not None]
    held = {str(h).upper() for h in held}
    if measured:
        te_best = min((r["te"] for r in measured if r.get("te") is not None), default=None)
        td_best = max((r["td"] for r in measured if r.get("td") is not None), default=None)
        ok = [r for r in measured
              if (te_best is None or r.get("te") is None or r["te"] <= te_best + TE_SLACK)
              and (td_best is None or r.get("td") is None or r["td"] >= td_best - TD_SLACK)] or measured
        ok.sort(key=lambda r: -r["adv_cr"])
        mine = [r for r in ok if r["symbol"] in held]
        best = mine[0] if mine else ok[0]
        why = ("already held, and it tracks as well as the others" if mine else
               "most traded of the ETFs that track the index best" if len(measured) > 1 else "the only liquid ETF on this index")
    else:
        best, why = rows[0], "most traded on 13 Dec (no fresh measurement yet)"
        mine = [r for r in rows if r["symbol"] in held]
        if mine:
            best, why = mine[0], "already held"
    adv = best.get("adv_cr") or best.get("adv_cr_listed")
    share = order_value / (adv * 1e7) if adv and order_value else None
    warn = None
    if share and share > ADV_WARN:
        alts = [r["symbol"] for r in rows if r["symbol"] != best["symbol"]]
        warn = ("order is %.0f%% of %s's daily turnover (Rs %.2f cr): the limit protects the price, but it may fill in "
                "parts%s" % (share * 100, best["symbol"], adv, "; you could split it with " + ", ".join(alts) if alts else ""))
    return {"etf": best["symbol"], "why": why, "adv_cr": adv, "te": best.get("te"), "td": best.get("td"),
            "share_of_adv": share, "warning": warn,
            "alternatives": [{k: r.get(k) for k in ("symbol", "amc", "adv_cr", "te", "td")} for r in rows if r["symbol"] != best["symbol"]]}


# ---------------------------------------------------------------------------
# prices: holdings' last traded price first, then today's TradingView close (cached per day)
# ---------------------------------------------------------------------------

_FAILED = {}   # {symbol: time} of live lookups that failed: each takes about 30 s


def _download_live(symbol, n_bars, **kw):
    """Skip a lookup that failed in the last five minutes, or all of them once two have (the feed is down)."""
    recent = [s for s, at in _FAILED.items() if time.time() - at < 300]
    if symbol in recent or len(recent) > 1:
        return None
    df = _download(symbol, n_bars, **kw)
    if df is None or not len(df):
        _FAILED[symbol] = time.time()
    else:
        _FAILED.pop(symbol, None)
    return df


def current(at, now):
    """Is a price fetched at `at` still the market price? For five minutes, or while nothing has traded since: from
    15:45 IST (the feed runs 15 minutes late) to the next weekday's open."""
    if now - at < 300:
        return True
    d = dt.datetime.fromtimestamp(now, IST)
    settled = d.replace(hour=15, minute=45, second=0, microsecond=0)
    if d.weekday() < 5 and d.replace(hour=9, minute=15, second=0, microsecond=0) <= d < settled:
        return False
    while settled > d or settled.weekday() >= 5:
        settled -= dt.timedelta(days=1)
    return at >= settled.timestamp()


def session(symbol, day):
    """{open, high, low, done} for the first session on or after `day` (a date), or None until the feed has it (about
    9:30). Read from 1-minute bars: an ETF's daily bar often opens on a stray print, up to 3.9% from the 9:15 price in
    Dec 2026. The feed keeps about 13 sessions; for an older one only `done` is returned."""
    df = _download_live(symbol, 5000, minutes=True)
    if df is None or not len(df):
        return None
    dates = pd.to_datetime(df.index).date
    if dates[0] >= day:
        return {"done": True}
    df = df[dates >= day]
    if not len(df):
        return None
    first = pd.to_datetime(df.index[0]).date()
    df = df[pd.to_datetime(df.index).date == first]
    now = dt.datetime.fromtimestamp(time.time(), IST)
    return {"open": float(df["open"].iloc[0]), "high": float(df["high"].max()), "low": float(df["low"].min()),
            "done": now.date() > first or (now.hour, now.minute) >= (15, 45)}


def prices(symbols, held_ltp=None, log=store.log, live=False):
    """live=True (the simulated broker) reuses a cached price only while it is `current`."""
    held_ltp = {k.upper(): v for k, v in (held_ltp or {}).items() if v}
    path = _path("etf_prices.json")
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        cache = {}
    out, changed = {}, False
    for s in {str(x).upper() for x in symbols}:
        if s in held_ltp:
            out[s] = {"price": float(held_ltp[s]), "source": "Dhan last traded price"}
            continue
        c = cache.get(s)
        if c and (current(c.get("at", 0), time.time()) if live else time.time() - c.get("at", 0) < 3 * 3600):
            out[s] = c
            continue
        df = (_download_live if live else _download)(s, 5)
        if df is not None and len(df):
            c = {"price": float(df["close"].iloc[-1]), "date": df.index[-1].date().isoformat(),
                 "source": "TradingView close", "at": time.time()}
            cache[s], out[s], changed = c, c, True
        elif c:
            out[s] = dict(c, source=c.get("source", "") + " (stale)")
        else:
            m = metrics()["etfs"].get(s)
            if m:
                out[s] = {"price": m["last_close"], "date": m["last_date"], "source": "ETF measurement close (stale)"}
            else:
                log("no price for %s" % s)
    if changed:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f)
    return out
