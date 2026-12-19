"""
prices.py - daily closes for the backtest, cached on disk.

One CSV per Yahoo symbol under <data_dir>/prices/. Closes are split- and dividend-adjusted
(auto_adjust=True) so a stock basket measures what a holder actually earned. Index levels are
unaffected by the adjustment.

Point-in-time access is the whole point of this module, so the two accessors that the scorer uses are
explicit about which side of the decision date they read:

    closes_before(series, day)   strictly earlier than `day`  - what the engine may SEE on `day`
    entry_position(series, day)  first close on or after `day` - the earliest price it could TRADE at
"""

import datetime
import io
import os
import re
import sys
import time

import numpy as np
import pandas as pd

from agents.cosmic_backtest.instruments import INSTRUMENTS

HISTORY_START = "2005-01-01"
STALE_AFTER_DAYS = 2           # refresh a cached symbol once its file is this old
MAX_ENTRY_GAP_DAYS = 5         # an entry more than this many calendar days after the call is no entry


def data_dir():
    """Root for prices, the engine cache and run outputs. Override with COSMIC_BACKTEST_DIR.

    On Azure App Service with persistent storage on, it is /home/cosmic_backtest: /home survives restarts and
    deploys, the container's own files do not. Inside the container every restart wiped the Dip forward log and
    the day's schedule lock, and the next run replayed the engine from 2008 again."""
    root = os.getenv("COSMIC_BACKTEST_DIR")
    if not root and os.getenv("WEBSITES_ENABLE_APP_SERVICE_STORAGE", "").lower() == "true" and os.path.isdir("/home"):
        root = "/home/cosmic_backtest"
    if not root:
        here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        root = os.path.join(here, "data", "cosmic_backtest")
    os.makedirs(root, exist_ok=True)
    return root


def _price_path(symbol):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol)
    d = os.path.join(data_dir(), "prices")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, safe + ".csv")


def _read_cached(symbol):
    path = _price_path(symbol)
    if not os.path.exists(path):
        return None
    try:
        df = pd.read_csv(path, parse_dates=["Date"])
        s = pd.Series(df["Close"].values, index=pd.DatetimeIndex(df["Date"]), name=symbol)
        return _clean(s)
    except Exception:
        return None


def _clean(series):
    """Sorted, de-duplicated, timezone-naive, strictly positive closes."""
    s = series.dropna()
    s = s[s > 0]  # WTI settled negative in April 2020; a non-positive close has no return
    idx = pd.DatetimeIndex(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    s.index = idx.normalize()
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s.astype(float)


def _is_stale(symbol):
    path = _price_path(symbol)
    if not os.path.exists(path):
        return True
    age_days = (time.time() - os.path.getmtime(path)) / 86400.0
    return age_days > STALE_AFTER_DAYS


def _download(symbols, log=None):
    """Batch-download full history for `symbols` from Yahoo. Returns {symbol: Series}."""
    import yfinance as yf

    out = {}
    if not symbols:
        return out
    end = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    df = yf.download(list(symbols), start=HISTORY_START, end=end, progress=False,
                     auto_adjust=True, group_by="ticker", threads=True)
    for sym in symbols:
        try:
            if isinstance(df.columns, pd.MultiIndex):
                col = df[sym]["Close"]
            else:
                col = df["Close"]
            s = _clean(col)
            if len(s):
                out[sym] = s
        except Exception as e:
            if log:
                log("price download failed for %s (%s)" % (sym, type(e).__name__))
    return out


def load_prices(symbols=None, refresh=False, offline=False, log=None):
    """
    Return {symbol: Series of closes} for `symbols` (default: every instrument's symbols).

    Cached symbols are reused unless stale or `refresh` is set. `offline=True` never touches the
    network - worker processes use it so a parallel run cannot hammer Yahoo.
    """
    if symbols is None:
        symbols = []
        for inst in INSTRUMENTS.values():
            for s in inst["symbols"]:
                if s not in symbols:
                    symbols.append(s)

    out = {}
    to_fetch = []
    for sym in symbols:
        cached = _read_cached(sym)
        if cached is not None and len(cached) and (offline or not (refresh or _is_stale(sym))):
            out[sym] = cached
        elif not offline:
            to_fetch.append(sym)
        elif cached is not None:
            out[sym] = cached

    if to_fetch:
        if log:
            log("downloading %d price series from Yahoo" % len(to_fetch))
        fetched = _download(to_fetch, log=log)
        for sym, s in fetched.items():
            buf = io.StringIO()
            pd.DataFrame({"Date": s.index.strftime("%Y-%m-%d"), "Close": s.values}).to_csv(buf, index=False)
            with open(_price_path(sym), "w", encoding="utf-8", newline="") as f:
                f.write(buf.getvalue())
            out[sym] = s
        for sym in to_fetch:
            if sym not in out:
                cached = _read_cached(sym)  # fall back to a stale cache rather than nothing
                if cached is not None:
                    out[sym] = cached
                elif log:
                    log("no price history for %s" % sym)
    return out


def instrument_series(key, price_map):
    """
    Close series for an instrument key. A multi-symbol instrument is an equal-weight basket,
    rebalanced daily over whichever members were trading that day (so a stock listed in 2018 joins the
    basket in 2018, never earlier). Returns None when no member has data.
    """
    symbols = INSTRUMENTS[key]["symbols"]
    members = [price_map[s] for s in symbols if s in price_map and len(price_map[s])]
    if not members:
        return None
    if len(members) == 1:
        return members[0]
    frame = pd.concat(members, axis=1).sort_index()
    rets = frame.pct_change(fill_method=None)
    # A member's first row has no return; members not yet listed are NaN and simply excluded.
    basket_ret = rets.mean(axis=1, skipna=True)
    basket_ret.iloc[0] = 0.0
    basket_ret = basket_ret.fillna(0.0)
    level = 100.0 * (1.0 + basket_ret).cumprod()
    return level.rename(key)


def build_instrument_map(price_map):
    """{instrument_key: Series} for every instrument that has data."""
    out = {}
    for key in INSTRUMENTS:
        s = instrument_series(key, price_map)
        if s is not None and len(s) > 30:
            out[key] = s
    return out


# ---------------------------------------------------------------------------
# Point-in-time accessors
# ---------------------------------------------------------------------------

def closes_before(series, day, n=30):
    """The last `n` closes dated STRICTLY before `day`. This is all the engine may know on `day`."""
    day = pd.Timestamp(day).normalize()
    pos = series.index.searchsorted(day, side="left")
    return series.iloc[max(0, pos - n):pos]


def entry_positions(series, days):
    """
    Vectorised: for each decision day, the index position of the first close ON OR AFTER it, or -1
    when there is none within MAX_ENTRY_GAP_DAYS.
    """
    idx = series.index.values
    days = pd.DatetimeIndex(days).normalize().values
    pos = np.searchsorted(idx, days, side="left")
    ok = pos < len(idx)
    gap_ok = np.zeros(len(days), dtype=bool)
    gap_ok[ok] = (idx[pos[ok]] - days[ok]) <= np.timedelta64(MAX_ENTRY_GAP_DAYS, "D")
    return np.where(ok & gap_ok, pos, -1)


def log_stderr(msg):
    print("COSMIC_BACKTEST: %s" % msg, file=sys.stderr)
