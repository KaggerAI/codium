"""
prices.py - long price histories for the rule lab.

The main backtest caches from 2005 and scores from 2008 because Nifty data starts in late 2007.
Rules about India as a whole, about commodities, or from Western astrology can be tested on much
longer series, which is most of the evidence the lab adds:

    SENSEX   ^BSESN     1997-   (India-wide rules use Sensex; Nifty would duplicate it)
    SPX      ^GSPC      1990-
    DXY      DX-Y.NYB   1990-
    US10Y    ^TNX       1990-   (yield level; UP = yields rise)
    USDINR   INR=X      2003-   (UP = rupee weakens)
    commodity futures   2000-

Indian sector indices and stock baskets come from the main backtest's cache and instrument map
(agents/cosmic_backtest/instruments.py), unchanged.
"""

import datetime
import io
import os

import pandas as pd

from agents.cosmic_backtest import prices as main_prices
from agents.cosmic_backtest.lab.sky import lab_dir

LONG_START = "1990-01-01"
LONG_SYMBOLS = {
    "SENSEX": "^BSESN", "SPX": "^GSPC", "DXY": "DX-Y.NYB", "US10Y": "^TNX", "USDINR": "INR=X",
    "GOLD": "GC=F", "SILVER": "SI=F", "PLATINUM": "PL=F", "COPPER": "HG=F", "CRUDE": "CL=F",
    "NATGAS": "NG=F", "WHEAT": "ZW=F", "CORN": "ZC=F", "RICE": "ZR=F", "SUGAR": "SB=F",
    "COTTON": "CT=F",
}


def _path(key):
    d = os.path.join(lab_dir(), "prices")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, key + ".csv")


def _download_long(keys, log=None):
    import yfinance as yf

    syms = [LONG_SYMBOLS[k] for k in keys]
    end = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    df = yf.download(syms, start=LONG_START, end=end, progress=False, auto_adjust=True,
                     group_by="ticker", threads=True)
    out = {}
    for key, sym in zip(keys, syms):
        try:
            col = df[sym]["Close"] if isinstance(df.columns, pd.MultiIndex) else df["Close"]
            s = main_prices._clean(col)
            if len(s):
                out[key] = s
        except Exception as e:
            if log:
                log("download failed for %s (%s)" % (sym, type(e).__name__))
    return out


def load_series(refresh=False, log=None):
    """{instrument key: Series of closes} for every lab instrument."""
    out = {}
    missing = []
    for key in LONG_SYMBOLS:
        p = _path(key)
        if os.path.exists(p) and not refresh:
            df = pd.read_csv(p, parse_dates=["Date"])
            out[key] = main_prices._clean(pd.Series(df["Close"].values, index=df["Date"]))
        else:
            missing.append(key)
    if missing:
        if log:
            log("downloading %d long price series" % len(missing))
        for key, s in _download_long(missing, log).items():
            buf = io.StringIO()
            pd.DataFrame({"Date": s.index.strftime("%Y-%m-%d"), "Close": s.values}).to_csv(
                buf, index=False)
            with open(_path(key), "w", encoding="utf-8", newline="") as f:
                f.write(buf.getvalue())
            out[key] = s

    # Sector indices and baskets: the main backtest's cache, offline (it was filled by the runs).
    price_map = main_prices.load_prices(offline=True)
    for key, s in main_prices.build_instrument_map(price_map).items():
        if key not in out:
            out[key] = s
    return out
