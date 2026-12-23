"""GOLDBEES trend sizing and liquidity-limited close orders for the merged account."""

import json
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_prices, dip_strategy

SYMBOL = "GOLDBEES"
STRATEGY = "wide_other_gold"
RESERVE = 0.25
BAND = 0.02
PARTICIPATION = 0.10


class Unavailable(ValueError):
    """No reliable gold report can be produced for the requested close."""


def clean_bars(raw):
    bars = dip_prices.drop_unfinished(dip_prices._daily(raw))[["close", "volume"]].astype(float)
    return bars[np.isfinite(bars).all(axis=1) & bars.close.gt(0) & bars.volume.gt(0)]


def prices(directory, through, log=print):
    # Keep ETF volume out of the index cache. A restart or an incremental update
    # must not roll the beginning of the 2008 backtest out of the 5,000-bar feed.
    path = Path(directory) / (SYMBOL + ".csv")
    bars = None
    if path.exists():
        bars = clean_bars(pd.read_csv(path, index_col="Date", parse_dates=True))
    if bars is None or bars.empty or bars.index[-1] < through:
        raw = dip_prices._download(SYMBOL, log=log)
        if raw is None or raw.empty:
            raise Unavailable("Could not update GOLDBEES prices and volume.")
        new = clean_bars(raw)
        if bars is not None and not bars.empty:
            shared = bars.index.intersection(new.index)
            if not len(shared) or not np.allclose(bars.loc[shared[-10:], "close"],
                                                  new.loc[shared[-10:], "close"], rtol=.005):
                raise Unavailable("GOLDBEES history changed. Check the price adjustment before updating.")
            new = pd.concat([bars, new]).sort_index(kind="stable")
        bars = new[~new.index.duplicated(keep="last")]
        if through not in bars.index or bars.index.min() > pd.Timestamp("2007-04-01"):
            raise Unavailable("Incomplete GOLDBEES price or volume history through %s." % through.date())
        temp = path.with_suffix(".tmp")
        bars.to_csv(temp, index_label="Date")
        os.replace(temp, path)
    if through not in bars.index:
        raise Unavailable("GOLDBEES has no final bar for %s." % through.date())
    if bars.index.min() > pd.Timestamp("2007-04-01"):
        raise Unavailable("GOLDBEES history is missing the 2007 warm-up period.")
    return bars.loc[:through]


def breadth(cal, first):
    """All markets count. A missing replay day is different from zero calls."""
    by_date = {}
    with open(dip_strategy.replay_file(), encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            by_date[row["date"]] = sum(
                {"UP": 1, "DOWN": -1}.get(s.get("direction"), 0)
                for s in row["signals"] if s.get("output_class") == "crystal_ball"
                and s.get("confidence") in ("HIGH CONFIDENCE", "MEDIUM CONFIDENCE"))
    net = pd.Series(by_date, dtype=float).reindex(cal.strftime("%Y-%m-%d"))
    if net.iloc[first:].isna().any():
        raise Unavailable("Incomplete engine replay for the gold sentiment signal.")
    return pd.Series(net.fillna(0).values, index=cal)


def _switch(on, off):
    return pd.Series(np.where(on, 1., np.where(off, 0., np.nan)), index=on.index).ffill().fillna(0)


def indicators(cal, bars, net):
    """Rows describe decisions at the close. Only the previous row can trade today."""
    b = bars.reindex(cal)
    close = b.close.ffill()
    volume = b.volume.fillna(0.)
    week = cal.to_period("W")
    # On a Friday holiday the prior week's final bar becomes known at the
    # first close of the new week. Never revise Thursday's signal afterwards.
    first_of_week = np.r_[False, week[1:] != week[:-1]]
    trend = (close > close.shift(189)).astype(float)
    weekly = trend.where(cal.weekday >= 4, trend.shift().where(first_of_week)).ffill().fillna(0)
    ma = close.rolling(200).mean()
    above = _switch(close > ma * 1.02, close < ma * .98)
    high = _switch(close >= close.rolling(200).max(), close <= close.rolling(100).min())
    vol = close.pct_change(fill_method=None).rolling(60).std() * math.sqrt(252)
    vol_scale = (.15 / vol.clip(lower=.03)).clip(upper=1).fillna(0)
    net5 = net.rolling(5).mean()
    median = net.rolling(252, min_periods=60).median()
    mult = .5 + .5 * (net5 < median)
    base = (weekly + above + high) / 3 * vol_scale
    return pd.DataFrame(dict(close=close, volume=volume, median_volume=volume.rolling(20).median(),
                             weekly=weekly, above=above, breakout=high, ma200=ma, vol60=vol,
                             vol_scale=vol_scale, net5=net5, median=median, astro=mult,
                             base=base, target=base * mult), index=cal)


def prepare(data, directory, log=print):
    cal = data["cal"]
    bars = prices(directory, cal[-1], log)
    missing = ~cal[data["first_t"]:].isin(bars.index)
    if (missing[1:] & missing[:-1]).any():
        raise Unavailable("GOLDBEES history has a gap of multiple trading sessions.")
    net = breadth(cal, data["first_t"])
    data["gold"] = indicators(cal, bars, net)


def order_value(target, nav, held, cash, capacity):
    """Signed notional. The tolerance applies to resizes, never to an exit."""
    available = max(0., cash + held - RESERVE * nav)
    goal = min(target * nav, available)
    if goal > 0 and held > 0 and abs(goal - held) < BAND * nav:
        return 0.
    return max(-capacity, min(capacity, goal - held))


class Book:
    """One fungible ETF position. Gold is excluded from equity dividends and Hybrid sizing."""

    def __init__(self, data, cfg, record):
        f = data["gold"]
        self.close = f.close.to_numpy()
        self.volume = f.volume.to_numpy()
        self.median_volume = f.median_volume.to_numpy()
        self.target = f.target.to_numpy() if not cfg.get("no_gold_astro") else f.base.to_numpy()
        self.value = self.units = self.turnover = 0.
        self.buys = 0
        self.weights = np.zeros(len(f))
        self.fills = [] if record else None

    def rebalance(self, t, nav, cash, buy_fee, sell_fee):
        px = self.close[t]
        if not np.isfinite(px):
            return cash
        self.value = self.units * px
        limit = PARTICIPATION * min(self.volume[t], self.median_volume[t - 1])
        if limit <= 0 or not np.isfinite(limit):
            return cash
        delta = order_value(self.target[t - 1], nav, self.value, cash, limit * px)
        if abs(delta) < 1.:
            return cash
        fee = buy_fee(delta) if delta > 0 else sell_fee(-delta)
        if cash < delta + fee:
            return cash
        self.units = max(0., self.units + delta / px)
        self.value = self.units * px
        self.turnover += abs(delta)
        self.buys += int(delta > 0)
        if self.fills is not None:
            self.fills.append(dict(t=t, price=float(px), value=float(delta), fee=float(fee),
                                   units=float(self.units), size_pct=float(delta / nav)))
        return cash - delta - fee

    def signal(self, data, nav, cash):
        last = data["gold"].iloc[-1]
        cap = last.median_volume * PARTICIPATION
        delta = order_value(last.target, nav, self.value, cash, cap * last.close)
        return dict(last.to_dict(), held=self.value / nav, reserve=RESERVE, band=BAND,
                    participation=PARTICIPATION, max_units=int(cap), change=delta / nav,
                    projected=(self.value + delta) / nav, symbol=SYMBOL)
