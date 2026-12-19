"""
dip_prices.py - daily closes for the NSE indices the dip-buy strategy trades, from TradingView.

The strategy (dip_strategy.py) treats each sector index as a stand-in for the ETF that tracks it, so it
needs one daily close series per index. These come from TradingView (tvDatafeed), not Yahoo, because
Yahoo carries only a handful of the newer NSE indices.

Cached as CSV under data/cosmic_backtest/tv_index/<TICKER>.csv, which is the master copy of the history: an
index without a file gets TradingView's whole history once, and after that an update (`refresh=True`) downloads
only the latest UPDATE_BARS bars and merges them in (`_merge`). Re-downloading everything each time lost a day
of history per session, because TradingView's anonymous feed returns only the latest 5000 bars. Stored days the
new download disagrees with are settled by NSE's official daily closing file; a large disagreement NSE can't
settle, a change in the whole series, or NSE confirming the stored latest bar against TradingView's holds the
whole update (LAST_CHECK says what was corrected or held, for the Dip tabs, which offer the fix as a button).
NSE doesn't restate published index values: the stored history equals what NSE published on the day for 371 of
389 closes on 14 dates from 2012 to 2026, the other 18 being values from before an index's launch, which NSE
back-filled when it launched it (checked 19 Dec 2026). So a whole-series change most likely means TradingView's
data changed, and it is never applied without a person's say. A fresh tvDatafeed connection often fails its first
call (known quirk), so each download retries with a new connection.

Today's bar is kept only once its close is NSE's official closing value. During the session TradingView
serves the session in progress as today's daily bar, with the latest price as its close, so a download
before CLOSE_FINAL IST drops it. After the session it is still not safe: since NSE's closing auction
(7 Dec 2026) the official close of an index comes from its constituents' auction prices (3:30-3:40 PM),
while TradingView's live feed stops at the 15:29 minute bar with the last traded value, which was up to
0.3% away from the official close in the first two weeks. NSE then sends the official closes as one more
quote (stamped 15:41:20 IST on 18 Dec 2026), and the anonymous TradingView feed is 15 minutes delayed
("delayed_streaming_900"), so the daily close turns official around 15:56-16:00 IST (exact for all 37
indices over 28 sessions, checked on 19 Dec 2026; Yahoo is no faster, being delayed 15 minutes too).
So `fetch_all` checks each index's close for today against NSE's own live index API (nse_official), which
carries the official closes from 15:40, and leaves today out for every index if any differs. When NSE can't
be asked (no answer, or not final yet) it falls back to the one sign TradingView gives: until it turns official
the daily close equals the last minute bar's close. `probe_settled` is the scheduler's cheap version of that
check, on two indices.

Usage:
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices          # fetch what is missing
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices --refresh                 # add the latest bars
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices --refresh --accept CNXIT  # end a held update
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.dip_prices --refresh --replace CNXIT # end a series change
(the Dip tabs offer the same two fixes as a button on the held-prices note)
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
UPDATE_BARS = 30       # bars an update downloads per index; the stored days they cover are checked against them
MINOR_GAP = 0.005      # a disagreement NSE can't settle: TradingView's newer bar is taken up to this; beyond, held
SERIES_DAYS = 4        # this many disagreeing days among those checked: the series changed; nothing is patched
COLS = ["open", "high", "low", "close"]
CLOSE_FINAL = (16, 0)  # IST. NSE closes at 15:30; a bar dated today is kept only from this time on
LAST_CHECK = {}        # what the last fetch_all corrected or held: {"checked_at", "corrected": [...], "held": [...]}

# NSE's live index API: every index's latest value, stamped "DD-Mon-YYYY HH:MM". After the closing auction it
# carries the official closes, stamped 15:40 (seen on 18 Dec 2026; TradingView got the same values at
# ~15:56). It answers home connections but blocks datacenter IPs, so on Azure it goes via RESIDENTIAL_PROXY_URL.
NSE_API = "https://www.nseindia.com/api/allIndices"
NSE_FINAL = (15, 40)   # IST. Data stamped at or after this on a day carries that day's official closes
# NSE's official closing file for a past day (ddmmyyyy): open/high/low/close of every index. Published ~23:20 IST
# that day; HTTP 404 for a day without a session. Matched TradingView's bars exactly, 37 indices x 28 sessions.
NSE_DAY_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_%s.csv"
# NSE's name for each index (the API's "index" field). Matched on 18 Dec 2026: every one equal to TradingView's
# close for that day.
NSE_NAMES = {
    "CNXAUTO": "NIFTY AUTO", "CNXCOMMODITIES": "NIFTY COMMODITIES", "CNXENERGY": "NIFTY ENERGY",
    "CNXFINANCE": "NIFTY FINANCIAL SERVICES", "CNXFMCG": "NIFTY FMCG", "CNXINFRA": "NIFTY INFRASTRUCTURE",
    "CNXIT": "NIFTY IT", "CNXMEDIA": "NIFTY MEDIA", "CNXMETAL": "NIFTY METAL", "CNXPHARMA": "NIFTY PHARMA",
    "CNXCONSUMPTION": "NIFTY INDIA CONSUMPTION", "CNXPSE": "NIFTY PSE", "CNXPSUBANK": "NIFTY PSU BANK",
    "CNXREALTY": "NIFTY REALTY", "CNXSERVICE": "NIFTY SERVICES SECTOR",
    "NIFTYFINSRV25_50": "NIFTY FINANCIAL SERVICES 25/50", "NIFTYPVTBANK": "NIFTY PRIVATE BANK",
    "NIFTY_CONSR_DURBL": "NIFTY CONSUMER DURABLES", "NIFTY_HEALTHCARE": "NIFTY HEALTHCARE INDEX",
    "NIFTY_OIL_AND_GAS": "NIFTY OIL & GAS", "NIFTY_NONCYC_CONS": "NIFTY NON-CYCLICAL CONSUMER",
    "NIFTY_RURAL": "NIFTY RURAL", "NIFTY_HOUSING": "NIFTY HOUSING", "NIFTY_COREHOUSING": "NIFTY CORE HOUSING",
    "NIFTY_IND_DEFENCE": "NIFTY INDIA DEFENCE", "NIFTY_EV": "NIFTY EV & NEW AGE AUTOMOTIVE",
    "NIFTY_IND_TOURISM": "NIFTY INDIA TOURISM", "NIFTY_MS_IT_TELCM": "NIFTY MIDSMALL IT & TELECOM",
    "NIFTY_FINSEREXBNK": "NIFTY FINANCIAL SERVICES EX-BANK", "NIFTY_MS_FIN_SERV": "NIFTY MIDSMALL FINANCIAL SERVICES",
    "NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK", "CNX500": "NIFTY 500", "CNXMIDCAP": "NIFTY MIDCAP 100",
    "CNXSMALLCAP": "NIFTY SMALLCAP 100", "NIFTYJR": "NIFTY NEXT 50", "NIFTY_MICROCAP250": "NIFTY MICROCAP 250",
}
_NSE_HEADERS = {   # an XHR from NSE's market page; no User-Agent, curl_cffi sends one matching its TLS fingerprint
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/market-data/live-market-indices",
}
# route that last worked; {date: closes} once final; {date: daily file answer}
_nse_state = {"proxy_first": False, "final": {}, "days": {}}


def _norm(name):
    """An NSE index name as both NSE sources agree on it: the API says "NIFTY HEALTHCARE INDEX", the file "Nifty Healthcare"."""
    n = " ".join(str(name).upper().split())
    return n[:-6] if n.endswith(" INDEX") else n


_BY_NSE = {_norm(v): k for k, v in NSE_NAMES.items()}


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


def _download(ticker, tries=4, log=print, minutes=False, n_bars=N_BARS):
    """Daily bars (or 1-minute bars) from TradingView, or None. Bar times are in the machine's local time."""
    from tvDatafeed import Interval
    tv = None
    for attempt in range(tries):
        try:
            if tv is None or attempt:
                tv = _make_tv()
            df = tv.get_hist(symbol=ticker, exchange="NSE", n_bars=n_bars,
                             interval=Interval.in_1_minute if minutes else Interval.in_daily)
            if df is not None and len(df):
                return df
        except Exception as e:  # tvDatafeed raises bare exceptions on dropped sockets
            log("  %s attempt %d failed: %s" % (ticker, attempt + 1, str(e)[:120]))
        time.sleep(2 + 2 * attempt)
    return None


def _daily(df):
    df = df.copy()
    # TradingView stamps daily bars with the session open time (09:15 IST); keep the date only.
    df.index = pd.to_datetime(df.index).normalize()
    return df[~df.index.duplicated(keep="last")].sort_index()


def last_minute_close(ticker, day, log=print):
    """The close of `ticker`'s last 1-minute bar on `day` (a date), or None if TradingView has none.
    The session runs 09:15-15:30 IST, the same calendar date in UTC, so the machine's time zone doesn't matter."""
    df = _download(ticker, tries=3, log=log, minutes=True, n_bars=5)
    if df is None:
        return None
    df = df[pd.to_datetime(df.index).date == day]
    return float(df["close"].iloc[-1]) if len(df) else None


def settled(day_close, minute_close):
    """Whether a daily close is NSE's official close rather than TradingView's last minute price. A settled
    close can equal the last minute price only by coincidence, to the paisa."""
    return abs(float(day_close) - float(minute_close)) > 0.001


def same_close(a, b):
    """Whether two closes are the same value to the paisa (NSE quotes index values to 2 decimals)."""
    return abs(float(a) - float(b)) < 0.005


def _json(r):
    try:
        return r.json()
    except Exception:
        return None


def _nse_request(url, ok, what, log=print):
    """GET an NSE URL: the first response `ok` accepts, or None. Direct first, then via RESIDENTIAL_PROXY_URL (NSE
    blocks datacenter IPs); the route that worked is tried first next time."""
    from curl_cffi import requests as cr
    proxy = os.environ.get("RESIDENTIAL_PROXY_URL")
    routes = ([True, False] if _nse_state["proxy_first"] else [False, True]) if proxy else [False]
    for via in routes:
        how = "via the proxy" if via else "direct"
        try:
            s = cr.Session(impersonate="chrome131", headers=_NSE_HEADERS,
                           proxies={"http": proxy, "https": proxy} if via else None)
            r = s.get(url, timeout=30 if via else 12)
            if ok(r):
                _nse_state["proxy_first"] = via
                return r
            log("%s %s: HTTP %s, not the expected answer" % (what, how, r.status_code))
        except Exception as e:
            log("%s %s failed: %s" % (what, how, str(e)[:120]))
    return None


def _nse_get(log=print):
    """NSE's allIndices JSON, or None."""
    def ok(r):
        data = _json(r) if r.status_code == 200 else None
        return isinstance(data, dict) and bool(data.get("data"))
    r = _nse_request(NSE_API, ok, "NSE index API", log=log)
    return _json(r) if r is not None else None


def _nse_day_file(day, log=print):
    """The text of NSE's closing file for `day`, "" if NSE has none (HTTP 404), or None if NSE couldn't be asked."""
    def ok(r):
        return r.status_code == 404 or (r.status_code == 200 and r.text.lstrip().startswith("Index Name"))
    r = _nse_request(NSE_DAY_URL % day.strftime("%d%m%Y"), ok, "NSE closing file for %s" % day, log=log)
    if r is None:
        return None
    return "" if r.status_code == 404 else r.text


def nse_day(day, log=print):
    """NSE's official bars for `day` (a date, before today) from its daily closing file, as {TradingView symbol:
    (open, high, low, close)}; {} if NSE has no file for the day (no session that day, or not published yet: it
    appears ~23:20 IST); None if NSE couldn't be asked, or sent a file whose "Index Date" is another day. Answers
    are kept for the process. DIP_NSE_CHECK=0: None."""
    if os.getenv("DIP_NSE_CHECK", "1") == "0":
        return None
    if day in _nse_state["days"]:
        return _nse_state["days"][day]
    text = _nse_day_file(day, log=log)
    if text is None:
        return None
    out = {}
    if text:
        import io
        df = pd.read_csv(io.StringIO(text))
        raw = df["Index Date"] if "Index Date" in df.columns else pd.Series([], dtype=str)
        dated = pd.to_datetime(raw, format="%d-%m-%Y", errors="coerce")
        if dated.isna().all():
            dated = pd.to_datetime(raw, dayfirst=True, errors="coerce")
        dated = dated.dt.date
        if not (dated == day).any():
            log("NSE's closing file for %s is dated %s; not using it" % (day, ", ".join(sorted({str(x) for x in dated.dropna()}))[:40] or "nothing"))
            return None
        df = df[dated == day]
        for _, row in df.iterrows():
            t = _BY_NSE.get(_norm(row.get("Index Name", "")))
            vals = pd.to_numeric(pd.Series([row.get("Open Index Value"), row.get("High Index Value"),
                                            row.get("Low Index Value"), row.get("Closing Index Value")]),
                                 errors="coerce")
            if t and vals.notna().all():
                out[t] = tuple(float(v) for v in vals)
    _nse_state["days"][day] = out
    return out


def nse_official(day, log=print):
    """NSE's official closes for `day` (a date) from its live index API, as {TradingView symbol: close}; or None
    when NSE can't vouch for them: it didn't answer, or its data is stamped before NSE_FINAL on `day` or is from
    an earlier day (a holiday). DIP_NSE_CHECK=0 turns the check off. Final answers are kept for the process."""
    if os.getenv("DIP_NSE_CHECK", "1") == "0":
        return None
    if day in _nse_state["final"]:
        return _nse_state["final"][day]
    data = _nse_get(log=log)
    if data is None:
        log("NSE's index API didn't answer; checking today's close against the last minute price instead")
        return None
    try:
        stamp = datetime.datetime.strptime(str(data.get("timestamp", "")).strip(), "%d-%b-%Y %H:%M")
    except ValueError:
        log("NSE's index API sent an unreadable timestamp %r" % str(data.get("timestamp"))[:40])
        return None
    if stamp.date() != day or (stamp.hour, stamp.minute) < NSE_FINAL:
        log("NSE's index data is stamped %s, not %s's official close yet" % (stamp.strftime("%d %b %H:%M"), day))
        return None
    out = {}
    for row in data.get("data") or []:
        t = _BY_NSE.get(_norm(row.get("index", "")))
        try:
            if t:
                out[t] = float(row["last"])
        except (KeyError, TypeError, ValueError):
            continue
    if len(out) < len(NSE_NAMES):
        log("NSE's index API lacks %s" % ", ".join(sorted(set(NSE_NAMES) - set(out))))
    _nse_state["final"] = {day: out}
    return out


def probe_settled(day, symbols=("NIFTY", "BANKNIFTY"), log=print):
    """True once TradingView's daily bars for `day` carry NSE's official close for every symbol, False while any
    doesn't yet, None if there is no daily bar for `day` (no session that day) or TradingView didn't answer.
    The official close comes from NSE's index API (nse_official); when NSE can't give it, a close that differs
    from the day's last minute price counts as official. Two to four small TradingView requests."""
    official = None
    for s in symbols:
        df = _download(s, tries=3, log=log, n_bars=3)
        if df is None:
            return None
        df, key = _daily(df), pd.Timestamp(day)
        if key not in df.index:
            return None
        close = df.loc[key, "close"]
        if official is None:
            official = nse_official(day, log=log) or {}
        if s in official:
            if not same_close(close, official[s]):
                return False
            continue
        m = last_minute_close(s, day, log=log)
        if m is None:
            return None
        if not settled(close, m):
            return False
    return True


def _load(t):
    """The stored bars of `t` (open/high/low/close indexed by date), or None."""
    if not os.path.exists(_path(t)):
        return None
    df = pd.read_csv(_path(t), parse_dates=["Date"], index_col="Date")
    df = df[COLS].astype(float)
    return df[~df.index.duplicated(keep="last")].sort_index() if len(df) else None


def _vals(bar):
    return None if bar is None else tuple(float(x) for x in (bar.values if hasattr(bar, "values") else bar))


def _change(t, day, was, now, by):
    """One corrected stored day, for the log and the Dip tabs."""
    was, now = _vals(was), _vals(now)
    return {"index": t, "day": str(day.date()), "by": by, "close_was": was[3],
            "close_now": None if now is None else now[3]}


def _gap(a, b):
    """The largest relative difference between two bars' values; infinite when one of them is missing."""
    if a is None or b is None:
        return float("inf")
    return max(abs(b[c] - a[c]) / max(abs(a[c]), 1e-9) for c in COLS)


def _side(t, a, b, nse):
    """Whose bar NSE's official one for the day equals: "stored", "tradingview", "neither", or None (no NSE bar)."""
    if not nse or t not in nse:
        return None
    v = nse[t]
    if all(same_close(x, y) for x, y in zip(a.values, v)):
        return "stored"
    if b is not None and all(same_close(x, y) for x, y in zip(b.values, v)):
        return "tradingview"
    return "neither"


def _held(t, kind, days, checked, worst, nse=None):
    pct = None if worst == float("inf") else round(100 * worst, 2)
    return {"index": t, "kind": kind, "days": [str(d.date()) for d in days], "checked": checked, "worst_pct": pct,
            "nse": nse, "fix": "replace" if kind == "series" else "accept"}


def _merge(t, have, new, today, log=print, accept=False):
    """The stored bars `have` brought up to date with `new`, a fresh download of the latest bars.
    Returns (bars, corrected, held); when `held` is set, `bars` is `have` unchanged and nothing should be written.

    Days after the stored end are added, and days the store lacks among the ones checked are filled in; stored
    days older than the last UPDATE_BARS are kept as they are, never dropped. A stored day among the last
    UPDATE_BARS that the download gives different values for (any of open/high/low/close off by a paisa or more),
    or no longer has, is disputed:

      * SERIES_DAYS or more disputed days: the series itself changed (TradingView remapped the symbol, or the index
        was restated). Patching the checked days would leave a false jump where they meet the older history, so
        nothing is changed: held, kind "series", to be ended by replacing the whole history (fetch_all `replace`).
      * Otherwise each day goes to NSE's official daily file (nse_day). If NSE's bar differs from the stored one,
        NSE's is stored; a day TradingView dropped that NSE has no file for (no session) is removed. If NSE confirms
        the stored bar, it is kept; but when that day is the latest stored one, TradingView's series has just
        moved away from NSE's figures and its new bars can't be trusted either: held, kind "latest".
      * A day NSE can't settle takes TradingView's newer bar if no value moves more than MINOR_GAP; otherwise
        held, kind "days".

    `accept` (a person's decision) takes TradingView's bars on every disputed day without asking NSE, except for
    a series change, which only a replace ends."""
    have, new = have[COLS].astype(float), new[COLS].astype(float)
    span = have.index[have.index >= new.index[0]][-UPDATE_BARS:]
    disputed = []
    for d in span:
        a, b = have.loc[d], (new.loc[d] if d in new.index else None)
        if b is None or not all(same_close(a[c], b[c]) for c in COLS):
            disputed.append((d, a, b))
    if len(disputed) >= SERIES_DAYS:
        worst = max(_gap(a, b) for _, a, b in disputed)
        d, a, b = next(((d, a, b) for d, a, b in reversed(disputed) if d < today), disputed[-1])
        side = _side(t, a, b, nse_day(d.date(), log=log)) if d < today else None
        held = _held(t, "series", [d for d, _, _ in disputed], len(span), worst, side)
        log("%s: TradingView's bars differ from the stored ones on %d of the last %d days (by up to %s): the series "
            "itself looks changed%s, so nothing is patched; replace its history once checked (--replace %s)"
            % (t, len(disputed), len(span), "a missing bar" if held["worst_pct"] is None else "%.2f%%" % held["worst_pct"],
               {"stored": "; NSE's official file agrees with the stored bar", "tradingview": "; NSE's official file "
                "agrees with TradingView's new bar", "neither": "; NSE's official file matches neither"}.get(side, ""), t))
        return have, [], held
    out, corrected, unsettled, kind = have.copy(), [], [], "days"
    latest = have.index[-1]
    for d, a, b in disputed:
        if accept:
            out = out.drop(d) if b is None else out
            if b is not None:
                out.loc[d, COLS] = list(b.values)
            corrected.append(_change(t, d, a, b, "TradingView"))
            continue
        nse = nse_day(d.date(), log=log) if d < today else None
        side = _side(t, a, b, nse)
        if side == "stored":
            log("%s %s: TradingView's bar differs, NSE's official file confirms the stored one" % (t, d.date()))
            if d == latest:
                unsettled.append((d, _gap(a, b)))
                kind = "latest"
            continue
        if side in ("tradingview", "neither"):
            out.loc[d, COLS] = list(nse[t])
            corrected.append(_change(t, d, a, nse[t], "NSE"))
            continue
        if b is None and nse == {}:
            out = out.drop(d)
            corrected.append(_change(t, d, a, None, "NSE"))
            continue
        if _gap(a, b) <= MINOR_GAP:
            if b is None:
                out = out.drop(d)
            else:
                out.loc[d, COLS] = list(b.values)
            corrected.append(_change(t, d, a, b, "TradingView"))
        else:
            unsettled.append((d, _gap(a, b)))
    if unsettled:
        held = _held(t, kind, [d for d, _ in unsettled], len(span), max(g for _, g in unsettled),
                     "stored" if kind == "latest" else None)
        log("%s: TradingView's new download disagrees with the stored prices on %s (by up to %s) and %s"
            % (t, ", ".join(held["days"]), "a missing bar" if held["worst_pct"] is None else "%.2f%%" % held["worst_pct"],
               "NSE's official file confirms the stored latest bar, so TradingView's new bars can't be trusted"
               if kind == "latest" else "NSE couldn't settle it"))
        return have, [], held
    for c in corrected:
        log("%s %s: stored close %.2f -> %s (%s)" % (c["index"], c["day"], c["close_was"], "removed" if
            c["close_now"] is None else "%.2f" % c["close_now"], "NSE's official file" if c["by"] == "NSE" else
            "TradingView's newer bar"))
    after = have.index[-1] if not len(span) else span[0] - pd.Timedelta(days=1)
    add = new[(new.index > after) & ~new.index.isin(have.index)]
    return pd.concat([out, add]).sort_index(), corrected, None


def fetch_all(refresh=False, log=print, tickers=TV_INDICES, full=False, accept=(), replace=()):
    """Bring the cached bars up to date. Returns {ticker: bars written}; {} when the update was held.

    An index without a file (or every index, with `full`, or those in `replace`) gets TradingView's whole history,
    N_BARS, in place of anything stored: stored days older than that are dropped. With `refresh` an index with a
    file gets only its latest UPDATE_BARS bars (all N_BARS if the file ends before them), merged into the stored
    history by `_merge`. If `_merge` holds an index (a series change, a disagreement NSE can't settle, or NSE
    confirming the stored latest bar against TradingView's), no file is written, so every index stays at the stored
    close, and the next update checks again. Tickers in `accept` take TradingView's bars on disputed days (a
    person's decision). LAST_CHECK records what was corrected or held.

    Today's bar is kept only after CLOSE_FINAL IST and only if every downloaded index's close for today is NSE's
    official close: equal to the value NSE's index API gives (nse_official) or, for an index NSE can't vouch for,
    different from its last minute bar. Otherwise today is left out of every file written."""
    global LAST_CHECK
    got, now, corrected, held = {}, to_ist(), [], []
    LAST_CHECK = {"checked_at": time.time(), "corrected": corrected, "held": held}
    today = pd.Timestamp(now.date())
    for t in tickers:
        have = None if full or t in replace else _load(t)
        if have is not None and not refresh:
            continue
        if t in replace:
            log("%s: replacing the stored history with TradingView's latest %d bars" % (t, N_BARS))
        df = _download(t, log=log, n_bars=N_BARS if have is None else UPDATE_BARS)
        if df is not None and have is not None and _daily(df).index[0] > have.index[-1]:
            log("%s: stored prices end %s, before the latest %d bars; downloading the whole history"
                % (t, have.index[-1].date(), UPDATE_BARS))
            df = _download(t, log=log)
        if df is None:
            log("NO DATA for %s" % t)
            continue
        df = _daily(df)
        n = len(df)
        df = drop_unfinished(df, now)
        if len(df) < n:
            log("%s: dropped today's bar, the session's close is not final until %02d:%02d IST" % ((t,) + CLOSE_FINAL))
        if not len(df):
            log("NO DATA for %s" % t)
            continue
        if have is not None:
            df, fixed, hold = _merge(t, have, df, today, log=log, accept=t in accept)
            corrected.extend(fixed)
            if hold:
                held.append(hold)
        got[t] = df
    if held:
        corrected.clear()   # nothing is written, so nothing was corrected
        log("price update held: TradingView's new bars for %s can't be merged into the stored prices (see above); "
            "every index stays at the stored close, and each update checks again" % ", ".join(h["index"] for h in held))
        return {}
    todays = [t for t, df in got.items() if df.index[-1] == today]
    official = (nse_official(today.date(), log=log) or {}) if todays else {}
    pending, matched = [], []
    for t in todays:
        close = got[t]["close"].iloc[-1]
        if t in official:
            if same_close(close, official[t]):
                matched.append(t)
            else:
                log("%s: TradingView's close %.2f is not NSE's official close %.2f yet" % (t, close, official[t]))
                pending.append(t)
            continue
        m = last_minute_close(t, today.date(), log=log)
        if m is None:
            log("%s: no minute bars to check today's close against; keeping it" % t)
        elif not settled(close, m):
            log("%s: today's close is still TradingView's last minute price" % t)
            pending.append(t)
    if matched:
        log("today's close equals NSE's official close for %d of %d indices" % (len(matched), len(todays)))
    if pending:
        log("today's close is not NSE's official close yet for %s; leaving today out for every index"
            % ", ".join(pending))
        got = {t: df[df.index < today] for t, df in got.items()}
    out = {}
    for t, df in got.items():
        df[COLS].to_csv(_path(t), index_label="Date")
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
    p.add_argument("--refresh", action="store_true", help="add the latest bars to every stored index")
    p.add_argument("--full", action="store_true",
                   help="replace every stored history with TradingView's latest %d bars (drops older stored days)" % N_BARS)
    p.add_argument("--accept", nargs="+", default=(), metavar="TICKER",
                   help="take TradingView's bars for these indices where they disagree with the stored ones (ends a "
                        "held update, except a series change)")
    p.add_argument("--replace", nargs="+", default=(), metavar="TICKER",
                   help="replace these indices' stored history with TradingView's latest %d bars (ends a held "
                        "series change)" % N_BARS)
    args = p.parse_args(argv)

    def log(m):
        print(str(m).encode("ascii", "replace").decode("ascii"), flush=True)

    fetch_all(refresh=args.refresh or bool(args.accept) or bool(args.replace), log=log, full=args.full,
              accept=tuple(args.accept), replace=tuple(args.replace))
    missing = [t for t in TV_INDICES if not os.path.exists(_path(t))]
    log("cached %d of %d; missing: %s" % (len(TV_INDICES) - len(missing), len(TV_INDICES), missing or "none"))
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main())
