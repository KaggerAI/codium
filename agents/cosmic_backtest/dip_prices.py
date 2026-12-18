"""
dip_prices.py - daily closes for the NSE indices the dip-buy strategy trades, from TradingView.

The strategy (dip_strategy.py) treats each sector index as a stand-in for the ETF that tracks it, so it
needs one daily close series per index. These come from TradingView (tvDatafeed), not Yahoo, because
Yahoo carries only a handful of the newer NSE indices.

Cached as CSV under data/cosmic_backtest/tv_index/<TICKER>.csv. A cached file is reused unless
`refresh=True`. A fresh tvDatafeed connection often fails its first call (known quirk), so each
download retries with a new connection.

During market hours TradingView serves the session in progress as today's daily bar, with the latest
price as its close. A download before CLOSE_FINAL IST drops that bar, so a run then stops at the
previous close instead of reading a part-day price as a close.

Usage:
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices          # fetch what is missing
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices --refresh
"""

import argparse
import datetime
import os
import sys
import time

import pandas as pd

# TradingView symbols on the NSE exchange, as supplied by the user (2026-12-04).
TV_INDICES = (
    "CNXAUTO", "CNXCOMMODITIES", "CNXENERGY", "CNXFINANCE", "CNXFMCG", "CNXINFRA", "CNXIT", "CNXMEDIA",
    "CNXMETAL", "CNXPHARMA", "CNXCONSUMPTION", "CNXPSE", "CNXPSUBANK", "CNXREALTY", "CNXSERVICE",
    "NIFTYFINSRV25_50", "NIFTYPVTBANK", "NIFTY_CONSR_DURBL", "NIFTY_HEALTHCARE", "NIFTY_OIL_AND_GAS",
    "NIFTY_NONCYC_CONS", "NIFTY_RURAL", "NIFTY_HOUSING", "NIFTY_COREHOUSING", "NIFTY_IND_DEFENCE",
    "NIFTY_EV", "NIFTY_IND_TOURISM", "NIFTY_MS_IT_TELCM", "NIFTY_FINSEREXBNK", "NIFTY_MS_FIN_SERV",
    "NIFTY", "BANKNIFTY", "CNX500", "CNXMIDCAP", "CNXSMALLCAP", "NIFTYJR", "NIFTY_MICROCAP250",
)

N_BARS = 5000          # tvDatafeed's per-request cap; ~20 years of daily bars
CLOSE_FINAL = (16, 0)  # IST. NSE closes at 15:30; a bar dated today is kept only from this time on


def to_ist(ts=None):
    """A Unix timestamp (default: now) as a naive IST datetime. The Azure server clock is UTC."""
    t = datetime.datetime.fromtimestamp(time.time() if ts is None else ts, datetime.timezone.utc)
    return t.replace(tzinfo=None) + datetime.timedelta(hours=5, minutes=30)


def drop_unfinished(df, now=None):
    """`df` without bars whose close is not final yet: before CLOSE_FINAL IST, today's bar (and any later one)."""
    now = now or to_ist()
    if (now.hour, now.minute) >= CLOSE_FINAL:
        return df
    return df[df.index < pd.Timestamp(now.date())]


def last_final_close(now=None):
    """When the latest weekday close became final: CLOSE_FINAL IST on the most recent weekday, at or before now.
    A cache written before this misses that close (NSE holidays aside)."""
    now = now or to_ist()
    t = now.replace(hour=CLOSE_FINAL[0], minute=CLOSE_FINAL[1], second=0, microsecond=0)
    while t > now or t.weekday() >= 5:
        t -= datetime.timedelta(days=1)
    return t


def cache_dir():
    from agents.cosmic_backtest.prices import data_dir  # honours COSMIC_BACKTEST_DIR, like the engine backtest
    d = os.path.join(data_dir(), "tv_index")
    os.makedirs(d, exist_ok=True)
    return d


def _path(ticker):
    return os.path.join(cache_dir(), "%s.csv" % ticker)


def _make_tv():
    # Anonymous on purpose. Tested 2026-12-04: TV_SESSION_TOKEN returns "no data" for every symbol and
    # TV_USERNAME/PASSWORD sign-in hits a captcha, while anonymous returns the full 5000 daily bars
    # (from 2006-09) after the usual failed first call.
    from tvDatafeed import TvDatafeed
    return TvDatafeed()


def _download(ticker, tries=4, log=print):
    from tvDatafeed import Interval
    tv = None
    for attempt in range(tries):
        try:
            if tv is None or attempt:
                tv = _make_tv()
            df = tv.get_hist(symbol=ticker, exchange="NSE", interval=Interval.in_daily, n_bars=N_BARS)
            if df is not None and len(df):
                return df
        except Exception as e:  # tvDatafeed raises bare exceptions on dropped sockets
            log("  %s attempt %d failed: %s" % (ticker, attempt + 1, str(e)[:120]))
        time.sleep(2 + 2 * attempt)
    return None


def fetch_all(refresh=False, log=print, tickers=TV_INDICES):
    """Download every index that is not cached (or all, with refresh). Returns {ticker: rows}."""
    out = {}
    for t in tickers:
        if not refresh and os.path.exists(_path(t)):
            continue
        df = _download(t, log=log)
        if df is None:
            log("NO DATA for %s" % t)
            continue
        df = df.copy()
        # TradingView stamps daily bars with the session open time (09:15 IST); keep the date only.
        df.index = pd.to_datetime(df.index).normalize()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        n = len(df)
        df = drop_unfinished(df)
        if len(df) < n:
            log("%s: dropped today's bar, the session's close is not final until %02d:%02d IST" % ((t,) + CLOSE_FINAL))
        if not len(df):
            log("NO DATA for %s" % t)
            continue
        df[["open", "high", "low", "close"]].to_csv(_path(t), index_label="Date")
        out[t] = len(df)
        log("%-20s %5d bars  %s .. %s" % (t, len(df), df.index[0].date(), df.index[-1].date()))
    return out


def load_closes(tickers=TV_INDICES):
    """{ticker: close Series indexed by date} for every cached index."""
    out = {}
    for t in tickers:
        p = _path(t)
        if os.path.exists(p):
            df = pd.read_csv(p, parse_dates=["Date"], index_col="Date")
            s = df["close"].astype(float).dropna()
            out[t] = s[s > 0].sort_index()
    return out


def load_opens(tickers=TV_INDICES):
    """{ticker: open Series indexed by date} for every cached index (for next-day-open fills)."""
    out = {}
    for t in tickers:
        p = _path(t)
        if os.path.exists(p):
            df = pd.read_csv(p, parse_dates=["Date"], index_col="Date")
            s = df["open"].astype(float).dropna()
            out[t] = s[s > 0].sort_index()
    return out


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--refresh", action="store_true")
    args = p.parse_args(argv)

    def log(m):
        print(str(m).encode("ascii", "replace").decode("ascii"), flush=True)

    fetch_all(refresh=args.refresh, log=log)
    missing = [t for t in TV_INDICES if not os.path.exists(_path(t))]
    log("cached %d of %d; missing: %s" % (len(TV_INDICES) - len(missing), len(TV_INDICES), missing or "none"))
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main())
