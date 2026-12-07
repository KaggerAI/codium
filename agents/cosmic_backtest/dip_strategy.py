"""
dip_strategy.py - backtest "buy the sector ETF on 1% down days while the Cosmic engine is bullish".

THE STRATEGY (as specified by the user, 2026-12-04)
  * Every time the Cosmic engine publishes a BULLISH call (direction UP, output class crystal_ball) at
    HIGH or MEDIUM confidence, it opens a BUCKET for that call's sector, with the date window the call
    states.
  * On every trading day inside the window on which the sector index closes 1% or more below the
    previous session's close, the bucket buys Rs 1 lakh of the sector ETF at that day's close.
  * At the close of the window's last trading day the bucket sells everything it holds.
  * Buckets are independent: two live calls on the same sector each buy on a dip ("separate buckets").
  * The sector index stands in for its ETF (user's choice, so history goes back to 2008).

FORWARD-LOOKING BIAS: EVERY INPUT AND WHEN IT IS KNOWN
  1. Signals. The engine replay consults the rules engine at 08:00 IST on decision day D with nothing
     but the timestamp (agents/cosmic_backtest/replay.py). Tape is off, as in production. Astronomy
     (including the forward ingress/station calendar) is known in advance, so it is not look-ahead.
  2. Window. Fixed on the bucket's first day D from the call's own horizon text plus ephemeris
     computed from D forward (`call_window`). It never reads a price. "while Venus holds Libra" ends
     when Venus leaves Libra; that date is astronomy, published years ahead in any almanac.
  3. Which sector. `TARGET_INDEX` maps the engine's target text to one of the user's 37 NSE indices.
     It was written from the target vocabulary alone, before any simulation was run, and it is
     static. Unmapped targets are counted, not guessed.
  4. Which indices existed. An index is tradeable only from its official NSE launch date
     (`LAUNCH_DATES`, from niftyindices.com factsheets / press releases). Many NSE indices carry
     back-calculated history before launch, built from constituents chosen with hindsight; trading
     those days would be survivorship look-ahead, so they are never traded.
  5. The dip. close(t) / close(t-1) - 1 <= -1%, where t-1 is the previous NSE session. If the index
     has no close for t-1, day t is skipped (a gap never becomes a fake one-day fall).
  6. Execution. "close" mode buys at close(t), as specified - this assumes the order goes in at the
     closing auction once the fall is visible, which uses the close to decide and to fill. "next"
     mode is the strict variant: the fall is seen at close(t), the buy fills at close(t+1).
  7. Exit. The close of the last trading day on or before the window end. Fixed at D.
  8. Calls still open today are marked to the latest close and reported separately as OPEN; they
     are excluded from the closed-trade statistics.
  The test `tests/cosmic_backtest/test_dip_strategy.py` checks (1)-(7) mechanically: it truncates the
  price history at a cutoff and asserts every buy dated on or before the cutoff is unchanged.

WHAT THIS DOES NOT REMOVE
  * The rulebook engine was coded in 2026 by people who know market history. Its content is
    traditional astrology, but any hand choice in it (which planet rules which sector) could embed
    hindsight. The engine's own 2008-2026 accuracy is at the base rate, so there is little sign of it.
  * The 37-index list and the 1% / Rs 1 lakh parameters were chosen today.

COSTS (checked 2026-12-04, Zerodha / NSE, equity-oriented ETF, delivery)
  Brokerage 0. STT 0.001% on sell only (equity-oriented fund units). NSE transaction 0.00307% each
  side. SEBI Rs 10 / crore each side. GST 18% on (transaction + SEBI). Stamp duty 0.015% on buy.
  DP charge Rs 15.34 per scrip per sell. Explicit total ~0.04% round trip on Rs 1 lakh. On top, the
  bid-ask spread: `half_spread` per side, default 0.05% (sensitivity in the report). Not modelled,
  in the conservative direction: an ETF tracks the TOTAL-return index less its expense ratio, while
  this uses the PRICE index, so dividends (~1-1.5%/yr) exceed the typical 0.1-0.5% expense ratio.
"""

import argparse
import datetime
import json
import math
import os
import re
import sys

import numpy as np
import pandas as pd

from agents.cosmic_backtest.dip_prices import load_closes

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
BUY_AMOUNT = 100000.0
DIP = -0.01

# ---------------------------------------------------------------------------
# Index launch dates (first day NSE published the index live). Earliest-evidence dates where the
# factsheet is blank (CNXIT, CNXPSE, CNX500, CNXSERVICE); all of those are before 2008 anyway.
# ---------------------------------------------------------------------------
LAUNCH_DATES = {
    "NIFTY": "1996-04-22", "NIFTYJR": "1996-12-24", "CNX500": "1998-09-02", "CNXMIDCAP": "2005-07-18",
    "CNXSMALLCAP": "2011-03-30", "NIFTY_MICROCAP250": "2021-05-10", "BANKNIFTY": "2003-09-15",
    "CNXIT": "1999-04-19", "CNXFMCG": "1999-09-22", "CNXPSE": "1998-09-02", "CNXSERVICE": "2004-01-16",
    "CNXENERGY": "2005-07-01", "CNXPHARMA": "2005-07-01", "CNXINFRA": "2007-08-07",
    "CNXREALTY": "2007-08-30", "CNXPSUBANK": "2007-08-30", "CNXAUTO": "2011-07-12",
    "CNXMETAL": "2011-07-12", "CNXCONSUMPTION": "2011-07-12", "CNXMEDIA": "2011-07-19",
    "CNXCOMMODITIES": "2011-09-07", "CNXFINANCE": "2011-09-07", "NIFTYPVTBANK": "2016-01-05",
    "NIFTY_CONSR_DURBL": "2020-01-15", "NIFTY_OIL_AND_GAS": "2020-01-15", "NIFTYFINSRV25_50": "2020-05-20",
    "NIFTY_HEALTHCARE": "2020-11-18", "NIFTY_NONCYC_CONS": "2021-11-17", "NIFTY_IND_DEFENCE": "2022-01-19",
    "NIFTY_FINSEREXBNK": "2022-02-02", "NIFTY_HOUSING": "2022-02-15", "NIFTY_MS_IT_TELCM": "2022-08-03",
    "NIFTY_MS_FIN_SERV": "2022-08-03", "NIFTY_COREHOUSING": "2023-05-16", "NIFTY_EV": "2024-05-30",
    "NIFTY_IND_TOURISM": "2024-06-18", "NIFTY_RURAL": "2024-07-25",
}

# ---------------------------------------------------------------------------
# Engine target -> index. Written from the target vocabulary only (frozen 2026-12-04 before any
# simulation). None = no index in the user's list honestly represents the target.
# Quality: "direct" = the index is the sector; "proxy" = closest available index.
# ---------------------------------------------------------------------------
TARGET_INDEX = {
    # sector-level targets
    "Banking (SBI, HDFC, ICICI)": ("BANKNIFTY", "direct"),
    "insurance": ("CNXFINANCE", "proxy"),
    "Defense stocks": ("NIFTY_IND_DEFENCE", "direct"),
    "IT services (TCS, Infosys)": ("CNXIT", "direct"),
    "AI/tech disruption": ("CNXIT", "proxy"),
    "Infrastructure (L&T, Adani)": ("CNXINFRA", "direct"),
    "Luxury goods (Titan)": ("NIFTY_CONSR_DURBL", "proxy"),
    "Pharma (Sun Pharma, Dr. Reddy's)": ("CNXPHARMA", "direct"),
    "wellness": ("NIFTY_HEALTHCARE", "proxy"),
    "coal": ("CNXMETAL", "proxy"),
    "steel/iron companies": ("CNXMETAL", "direct"),
    "iron": ("CNXMETAL", "proxy"),
    "entertainment": ("CNXMEDIA", "direct"),
    "FMCG": ("CNXFMCG", "direct"),
    "dairy": ("CNXFMCG", "proxy"),
    "telecom (Airtel, Jio)": (None, "no telecom index in the list"),
    "Government securities": (None, "bonds"),
    "sovereign bonds": (None, "bonds"),
    "Cryptocurrency": (None, "crypto"),
    # sub-sector targets (Section 25 pada map)
    "API/CDMO manufacturing, generic drug exports, contract research": ("CNXPHARMA", "direct"),
    "Pharma R&D (vaccines, biotech)": ("CNXPHARMA", "direct"),
    "Pharma generics in chronic care, biosimilars": ("CNXPHARMA", "direct"),
    "Pharmaceutical R&D, drug discovery, contract research": ("CNXPHARMA", "direct"),
    "Cardiology, premium hospitals, govt healthcare schemes": ("NIFTY_HEALTHCARE", "direct"),
    "Hospital chains specializing in psychiatric/neuro": ("NIFTY_HEALTHCARE", "direct"),
    "Medical education, hospital chains expansion, faith healing/Ayurveda": ("NIFTY_HEALTHCARE", "proxy"),
    "Oncology, surgical instruments, military medical, forensic": ("NIFTY_HEALTHCARE", "direct"),
    "Telemedicine, healthtech, diagnostic AI, medical devices software": ("NIFTY_HEALTHCARE", "proxy"),
    "Pediatric care, maternal health, hydration/nutrition, dairy pharma": ("NIFTY_HEALTHCARE", "proxy"),
    "Cosmetic surgery, premium dental, aesthetic medicine": ("NIFTY_HEALTHCARE", "proxy"),
    "Healthcare data, EHR systems, hospital IT": ("NIFTY_HEALTHCARE", "proxy"),
    "Emergency/surgical pharma, ambulance/EMS, defense small-caps, military hardware, contract logistics":
        ("NIFTY_HEALTHCARE", "proxy"),
    "Beauty pharma, cosmeceuticals, wellness retail, aesthetic clinics": ("CNXFMCG", "proxy"),
    "Beauty/cosmetics, perfumes, luxury skincare": ("CNXFMCG", "proxy"),
    "Cosmetic/aesthetic medicine, FMCG personal care, dermatology, luxury wellness": ("CNXFMCG", "proxy"),
    "Dairy giants, water utilities, urban consumer staples": ("CNXFMCG", "proxy"),
    "Energy drinks, sports beverages": ("CNXFMCG", "proxy"),
    "Sports nutrition, energy drinks, protein supplements": ("CNXFMCG", "proxy"),
    "Food processing automation, packaged food disruptors, alt-protein": ("CNXFMCG", "proxy"),
    "Hygiene products, sanitation, eldercare": ("CNXFMCG", "proxy"),
    "Industrial cooking oils, mass FMCG staples, edible oil refining": ("CNXFMCG", "direct"),
    "Milk products, breakfast cereals, baby food": ("CNXFMCG", "direct"),
    "Premium dairy, luxury chocolates, gourmet": ("CNXFMCG", "proxy"),
    "Religious/cultural FMCG, ghee, dairy export, premium oils": ("CNXFMCG", "proxy"),
    "Banking large-caps, AAA-rated corp credit": ("BANKNIFTY", "direct"),
    "International banking, FX, trade finance": ("BANKNIFTY", "proxy"),
    "Private banking, NBFC lending, MFI sector": ("NIFTYPVTBANK", "direct"),
    "PSU banks (mid-tier), regional/cooperative banking": ("CNXPSUBANK", "direct"),
    "Govt-backed banking, public sector insurance, sovereign deposits": ("CNXPSUBANK", "direct"),
    "Govt-backed lending, development banking": ("CNXPSE", "proxy"),
    "Power finance, IREDA, REC, PFC": ("CNXPSE", "proxy"),
    "Govt PSUs (heavyweight), Maharatna stocks": ("CNXPSE", "direct"),
    "Insurance (general/life), claims processing, reinsurance": ("CNXFINANCE", "proxy"),
    "Mutual funds, AMCs, retirement planning": ("NIFTY_FINSEREXBNK", "proxy"),
    "Premium wealth management, fee-based asset mgmt, family offices": ("NIFTY_FINSEREXBNK", "proxy"),
    "Wealth advisory, RIA, family office services": ("NIFTY_FINSEREXBNK", "proxy"),
    "Defense PSUs, weapons manufacturing, military exports": ("NIFTY_IND_DEFENCE", "direct"),
    "Defense ammunition, explosives, mining equipment": ("NIFTY_IND_DEFENCE", "direct"),
    "Defense aviation, fighter aircraft, missiles": ("NIFTY_IND_DEFENCE", "direct"),
    "Defense electronics, surveillance tech, signal intelligence": ("NIFTY_IND_DEFENCE", "direct"),
    "International arms trade, defense exports": ("NIFTY_IND_DEFENCE", "direct"),
    "Pure IT services, BPO, knowledge process outsourcing": ("CNXIT", "direct"),
    "SaaS platforms, cloud computing, AI infrastructure": ("CNXIT", "proxy"),
    "Tech disruption analytics, big data services": ("CNXIT", "proxy"),
    "Govt IT contracts, e-governance platforms, UIDAI tech": ("CNXIT", "proxy"),
    "Banking IT systems, fintech infrastructure, payment rails": ("CNXIT", "proxy"),
    "Heavy infra (ports, roads, bridges)": ("CNXINFRA", "direct"),
    "Engineering services, EPC contractors, public infra": ("CNXINFRA", "direct"),
    "Logistics infra, ports IT, supply chain SaaS": ("CNXINFRA", "proxy"),
    "Industrial automation, factory IoT": ("CNXINFRA", "proxy"),
    "Industrial automation, factory robotics": ("CNXINFRA", "proxy"),
    "Cement, building materials, sanitaryware": ("NIFTY_COREHOUSING", "direct"),
    "Real estate (residential mid-cap), housing finance": ("CNXREALTY", "direct"),
    "Steel/iron ore mining, ferro-alloys": ("CNXMETAL", "direct"),
    "Specialty metals, rare earth, lithium": ("CNXMETAL", "proxy"),
    "Govt-backed mining (coal, iron ore PSUs)": ("CNXMETAL", "direct"),
    "Power generation (thermal coal-based)": ("CNXENERGY", "proxy"),
    "Transmission grids, power infra": ("CNXENERGY", "proxy"),
    "Pure-play utilities, electricity distribution": ("CNXENERGY", "proxy"),
    "Hydropower, large dams, water infra": ("CNXENERGY", "proxy"),
    "Nuclear power, atomic energy, uranium": ("CNXENERGY", "proxy"),
    "Renewable energy, solar/wind tech": ("CNXENERGY", "proxy"),
    "Wind energy, sustainable infra, green REITs": ("CNXENERGY", "proxy"),
    "International oil exploration, upstream": ("NIFTY_OIL_AND_GAS", "direct"),
    "Pipeline infra, oil refining, downstream": ("NIFTY_OIL_AND_GAS", "direct"),
    "LNG, gas import terminals, city gas": ("NIFTY_OIL_AND_GAS", "direct"),
    "Petrochemicals, plastics, polymer": ("NIFTY_OIL_AND_GAS", "proxy"),
    "EV manufacturing, battery tech": ("NIFTY_EV", "direct"),
    "EV-luxury, premium electric auto": ("NIFTY_EV", "direct"),
    "Luxury auto, premium consumer durables, fashion": ("CNXAUTO", "proxy"),
    "Bridal/wedding gold, festival retail": ("NIFTY_CONSR_DURBL", "proxy"),
    "Luxury jewelry, premium gold retail, designer brands": ("NIFTY_CONSR_DURBL", "proxy"),
    "International luxury, premium imports, designer retail": ("NIFTY_CONSR_DURBL", "proxy"),
    "Cinema chains, multiplexes, exhibition": ("CNXMEDIA", "direct"),
    "Media/film tech, streaming platforms, content IP": ("CNXMEDIA", "direct"),
    "Premium media, OTT, entertainment giants": ("CNXMEDIA", "direct"),
    "Aviation, airlines, MRO services": ("NIFTY_IND_TOURISM", "proxy"),
    "Hotel-tech, OYO-style aggregators, travel SaaS": ("NIFTY_IND_TOURISM", "proxy"),
    "Luxury hotels (5-star+), spa/wellness retreats": ("NIFTY_IND_TOURISM", "direct"),
    "Premium hospitality, palace hotels, govt-backed tourism": ("NIFTY_IND_TOURISM", "direct"),
    "Religious tourism, pilgrimage infra, temple economies": ("NIFTY_IND_TOURISM", "proxy"),
    "Wedding industry, event mgmt, luxury hospitality": ("NIFTY_IND_TOURISM", "proxy"),
}
# Everything else (chemicals, shipping, telecom, education, crypto, water, consulting, e-commerce,
# religion, sports, forex, private credit, ESG, legal-tech, precious metals, agri commodities,
# regions) has no honest index in the list and is reported as unmapped.


def target_index(target):
    hit = TARGET_INDEX.get(target)
    return hit if hit else (None, "not in mapping")


# ---------------------------------------------------------------------------
# Signals
# ---------------------------------------------------------------------------

def replay_file():
    from agents.cosmic_backtest.prices import data_dir
    from agents.cosmic_backtest.replay import engine_version
    return os.path.join(data_dir(), "replay_cache", "replay_%s.jsonl" % engine_version())


def load_bullish_days(path=None, confidences=("HIGH CONFIDENCE", "MEDIUM CONFIDENCE")):
    """[(date, [signal, ...])] with only UP crystal-ball calls at the given confidences, sorted by date."""
    path = path or replay_file()
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            sigs = [s for s in row["signals"] if s.get("direction") == "UP"
                    and s.get("output_class") == "crystal_ball" and s.get("confidence") in confidences]
            out.append((datetime.date.fromisoformat(row["date"]), sigs))
    out.sort(key=lambda x: x[0])
    return out


# ---------------------------------------------------------------------------
# Window: the call's own horizon, resolved to dates with ephemeris from day D forward. No prices.
# ---------------------------------------------------------------------------

def _decision_dt(day):
    return datetime.datetime(day.year, day.month, day.day, 2, 30, tzinfo=datetime.timezone.utc)


def _first_change(day, still_true, coarse_hours, max_days):
    """
    First UTC moment after D 08:00 IST at which `still_true(dt)` is False: coarse steps, then bisect
    to a minute. Returns None if it stays true for max_days.
    """
    t0 = _decision_dt(day)
    step = datetime.timedelta(hours=coarse_hours)
    prev, cur = t0, t0 + step
    limit = t0 + datetime.timedelta(days=max_days)
    while cur <= limit:
        if not still_true(cur):
            lo, hi = prev, cur
            while hi - lo > datetime.timedelta(minutes=1):
                mid = lo + (hi - lo) / 2
                if still_true(mid):
                    lo = mid
                else:
                    hi = mid
            return hi
        prev, cur = cur, cur + step
    return None


def _last_full_day(change_utc):
    """
    The last calendar date (IST) on whose 15:30 IST close the condition still held. A condition that
    ends at 14:00 IST on day E did not hold at E's close, so the window's last day is E-1.
    """
    local = change_utc.astimezone(IST)
    close = local.replace(hour=15, minute=30, second=0, microsecond=0)
    return local.date() if local >= close else local.date() - datetime.timedelta(days=1)


def _body_lon(body, dt):
    """One body's sidereal longitude, computed exactly as chart.positions() does, minus the other nine."""
    from agents.cosmic_engine import chart
    swe = chart.swe
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    flags = swe.FLG_SWIEPH | swe.FLG_SIDEREAL | swe.FLG_SPEED
    lon = swe.calc_ut(chart.julian_day(dt), chart._SWE_ID[body], flags)[0][0]
    if body == "Ketu":
        lon = (lon + 180.0) % 360.0
    return lon % 360.0


def _body_sign(body, dt):
    from agents.cosmic_engine import chart
    return chart.sign_of(_body_lon(body, dt))[0]


def _body_nakshatra(body, dt):
    from agents.cosmic_engine import chart
    return chart.nakshatra_of(_body_lon(body, dt))[1]


def _add_months(day, months):
    y, m = divmod(day.month - 1 + months, 12)
    y += day.year
    m += 1
    last = [31, 29 if (y % 4 == 0 and (y % 100 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return datetime.date(y, m, min(day.day, last))


def call_window(sig, day):
    """
    (window_start, window_end, how) for a call first seen on `day`, or (None, None, reason).
    Inputs: the signal's horizon text, driver body, event date, and astronomy. Never prices.
    """
    hz = (sig.get("horizon") or "").strip()
    body = sig.get("driver_body")
    fast = body == "Moon"
    m = re.match(r"while (\w+) holds (.+)$", hz)
    if m:
        b, place = m.group(1), m.group(2).strip()
        from agents.cosmic_engine import chart
        if place in chart.SIGNS:
            fn = lambda dt: _body_sign(b, dt) == place
        else:
            fn = lambda dt: _body_nakshatra(b, dt) == place
        if not fn(_decision_dt(day)):
            return None, None, "condition already false at decision time"
        ch = _first_change(day, fn, 2 if b == "Moon" else 24, 3 * 365)
        if ch is None:
            return None, None, "no exit within 3 years"
        return day, _last_full_day(ch), "while %s holds %s (ephemeris)" % (b, place)
    m = re.match(r"while (\w+) remains (afflicted|strong)$", hz)
    if m:
        b, cond = m.group(1), m.group(2)
        from agents.cosmic_engine import chart
        from agents.cosmic_engine.signals import condition
        fn = lambda dt: condition(b, chart.cast(dt))[0] == cond
        ch = _first_change(day, fn, 6 if b == "Moon" else 24, 3 * 365)
        if ch is None:
            return None, None, "no exit within 3 years"
        return day, _last_full_day(ch), "while %s remains %s (ephemeris)" % (b, cond)
    if hz.startswith("~18 months per sign pair"):
        sign = _body_sign(body, _decision_dt(day))
        ch = _first_change(day, lambda dt: _body_sign(body, dt) == sign, 24, 3 * 365)
        if ch is None:
            return None, None, "no exit within 3 years"
        return day, _last_full_day(ch), "while %s holds %s (S24 node cycle)" % (body, sign)
    if hz.startswith("12 months (Jupiter)"):
        ev = sig.get("event_date")
        if not ev:
            return None, None, "cycle call without an event date"
        start = datetime.date.fromisoformat(str(ev)[:10])
        months = 12 if body == "Jupiter" else 30
        return max(day, start), _add_months(start, months), "%d months from %s ingress %s" % (months, body, start)
    if hz.startswith("tactical"):
        return day, _add_months(day, 1), "tactical = 1 month (scoring.natural_horizon: 21 sessions)"
    if hz.startswith("sustained"):
        return day, _add_months(day, 6), "sustained = 6 months (scoring.natural_horizon: 126 sessions)"
    m = re.match(r"([\d.]+) months", hz)
    if m:
        return day, day + datetime.timedelta(days=round(30.44 * float(m.group(1)))), hz
    return None, None, "unparsed horizon: %s" % hz


# ---------------------------------------------------------------------------
# Buckets
# ---------------------------------------------------------------------------

def _key(sig):
    return (sig.get("target"), sig.get("driver_body"), sig.get("rule"), sig.get("horizon"),
            str(sig.get("event_date") or ""))


def build_buckets(days, log=None):
    """
    Walk decision days in order. A call opens a bucket on the first day it is seen when no bucket
    with the same key is still open; a bucket is open from its first day to its window end. So a call
    re-issued daily is one bucket, and a call still issued after its own window has ended opens a new
    one with a fresh window. Uses only signals dated on or before each day.
    """
    buckets, open_until, skipped = [], {}, {}
    window_cache = {}
    for day, sigs in days:
        for sig in sigs:
            k = _key(sig)
            until = open_until.get(k)
            if until is not None and day <= until:
                continue
            idx, quality = target_index(sig["target"])
            if idx is None:
                skipped[quality] = skipped.get(quality, 0) + 1
                open_until[k] = datetime.date.max  # count each distinct unmapped call once
                continue
            wkey = (sig.get("horizon"), sig.get("driver_body"), str(sig.get("event_date") or ""), day)
            if wkey not in window_cache:
                window_cache[wkey] = call_window(sig, day)
            ws, we, how = window_cache[wkey]
            if ws is None:
                skipped["no window: " + how] = skipped.get("no window: " + how, 0) + 1
                open_until[k] = day
                continue
            open_until[k] = we
            buckets.append({
                "id": len(buckets), "signal_day": day.isoformat(), "window_start": ws.isoformat(),
                "window_end": we.isoformat(), "window_rule": how, "index": idx, "map_quality": quality,
                "target": sig["target"], "target_class": sig.get("target_class"),
                "driver": sig.get("driver_body"), "rule": sig.get("rule"),
                "confidence": sig.get("confidence"), "probability": sig.get("probability"),
                "horizon": sig.get("horizon"),
            })
    return buckets, skipped


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

def cost_model(half_spread=0.0005):
    """Rupee charges on a buy of `amt` and on a sell of `amt` (see module docstring)."""
    txn, sebi, gst = 0.0000307, 0.000001, 0.18

    def buy(amt):
        return amt * (0.00015 + (txn + sebi) * (1 + gst) + half_spread)

    def sell(amt):
        return amt * (0.00001 + (txn + sebi) * (1 + gst) + half_spread) + 15.34

    return buy, sell


class Market:
    """Close series per index plus the NSE session calendar (Nifty 50's trading days)."""

    def __init__(self, closes, as_of=None, opens=None):
        if as_of is not None:
            cut = pd.Timestamp(as_of)
            closes = {k: v[v.index <= cut] for k, v in closes.items()}
            opens = {k: v[v.index <= cut] for k, v in opens.items()} if opens else None
        self.closes = closes
        self.opens = opens or {}
        self.calendar = closes["NIFTY"].index
        self.last_day = self.calendar[-1]
        self.prev_session = pd.Series(self.calendar[:-1], index=self.calendar[1:])
        self.launch = {k: pd.Timestamp(v) for k, v in LAUNCH_DATES.items()}
        self._rets = {}

    def daily_return(self, idx):
        if idx not in self._rets:
            self._rets[idx] = self._daily_return(idx)
        return self._rets[idx]

    def _daily_return(self, idx):
        """close(t)/close(t-1)-1 where t-1 is the previous NSE session; NaN if either close is missing."""
        s = self.closes[idx]
        prev = self.prev_session.reindex(s.index)
        prev_close = s.reindex(prev.values).values
        r = pd.Series(s.values / prev_close - 1.0, index=s.index)
        return r[s.index >= self.launch[idx]]


def simulate(buckets, market, mode="close", half_spread=0.0005, dip=DIP, cap_per_index_day=False):
    """
    Trades for every bucket. Returns (trades, bucket_results).
    mode "close": buy at close(t) of the dip day. "next": buy at close of the next session.
    "nextopen": buy at the OPEN of the next session (needs Market(opens=...)); the fall is fully known
    at close(t), so this fill uses no information from the fill day.
    cap_per_index_day: at most one Rs 1 lakh buy per index per day across all buckets.
    """
    buy_cost, sell_cost = cost_model(half_spread)
    rets = {k: market.daily_return(k) for k in {b["index"] for b in buckets}}
    trades, results, bought = [], [], set()
    for b in sorted(buckets, key=lambda x: (x["signal_day"], x["id"])):
        idx = b["index"]
        s, r = market.closes[idx], rets[idx]
        start = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[idx])
        end = pd.Timestamp(b["window_end"])
        res = dict(b, status=None, buys=0, invested=0.0, proceeds=0.0, pnl=0.0)
        if start > market.last_day:
            res["status"] = "not started"
            results.append(res)
            continue
        if end < start:
            res["status"] = "window closed before index launch" if market.launch[idx] > end else "empty window"
            results.append(res)
            continue
        # open only if a session can still fall inside the window (one ending on the weekend after the last
        # close is over: its last session was the last close)
        nxt = market.last_day + pd.Timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += pd.Timedelta(days=1)
        is_open = end >= nxt
        inside = s.index[(s.index >= start) & (s.index <= end)]
        if not len(inside):
            # e.g. TradingView carries some launched indices only from Dec 2024
            res["status"] = "no index data in window"
            results.append(res)
            continue
        exit_day = inside[-1]
        dips = r[(r.index >= start) & (r.index < exit_day) & (r <= dip)].index
        lots = []
        for d in dips:
            fill = d
            if mode in ("next", "nextopen"):
                later = s.index[s.index > d]
                if not len(later) or later[0] >= exit_day:
                    continue
                fill = later[0]
            if cap_per_index_day:
                if (idx, fill) in bought:
                    continue
                bought.add((idx, fill))
            if mode == "nextopen":
                o = market.opens.get(idx)
                if o is None or fill not in o.index:
                    continue
                px = float(o.loc[fill])
            else:
                px = float(s.loc[fill])
            fee = buy_cost(BUY_AMOUNT)
            lots.append((fill, px, BUY_AMOUNT / px, fee))
        exit_px = float(s.loc[exit_day])
        if lots:
            units = sum(u for _, _, u, _ in lots)
            gross = units * exit_px
            proceeds = gross - (0.0 if is_open else sell_cost(gross))
            invested = BUY_AMOUNT * len(lots) + sum(f for *_, f in lots)
            for fill, px, u, fee in lots:
                share = (u * exit_px) / gross
                tp = u * exit_px - share * (0.0 if is_open else sell_cost(gross))
                trades.append({"bucket": b["id"], "index": idx, "buy_day": fill.date().isoformat(),
                               "buy_px": px, "exit_day": exit_day.date().isoformat(), "exit_px": exit_px,
                               "invested": BUY_AMOUNT + fee, "proceeds": tp,
                               "ret": tp / (BUY_AMOUNT + fee) - 1.0, "open": is_open,
                               "confidence": b["confidence"], "map_quality": b["map_quality"]})
            res.update(buys=len(lots), invested=invested, proceeds=proceeds, pnl=proceeds - invested)
        res["status"] = "open" if is_open else "closed"
        res["exit_day"] = exit_day.date().isoformat()
        results.append(res)
    return trades, results


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def xirr(flows):
    """flows: [(date, amount)]. Annualised IRR by bisection, or None."""
    if not flows:
        return None
    t0 = min(d for d, _ in flows)
    ts = np.array([(d - t0).days / 365.25 for d, _ in flows])
    cf = np.array([a for _, a in flows])

    def npv(r):
        return float(np.sum(cf / (1.0 + r) ** ts))

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def peak_capital(trades):
    ev = []
    for t in trades:
        ev.append((t["buy_day"], 1, t["invested"]))
        ev.append((t["exit_day"], 0, -t["invested"]))  # exits sort before same-day buys
    cur = peak = 0.0
    peak_day = None
    for d, _, a in sorted(ev):
        cur += a
        if cur > peak:
            peak, peak_day = cur, d
    return peak, peak_day


def summarize(trades):
    closed = [t for t in trades if not t["open"]]
    if not closed:
        return {"buys": 0}
    inv = sum(t["invested"] for t in closed)
    pnl = sum(t["proceeds"] - t["invested"] for t in closed)
    rets = np.array([t["ret"] for t in closed])
    flows = [(pd.Timestamp(t["buy_day"]), -t["invested"]) for t in closed] + \
            [(pd.Timestamp(t["exit_day"]), t["proceeds"]) for t in closed]
    hold = np.array([(pd.Timestamp(t["exit_day"]) - pd.Timestamp(t["buy_day"])).days for t in closed])
    peak, peak_day = peak_capital(closed)
    return {
        "buys": len(closed), "invested": inv, "pnl": pnl, "return_on_invested": pnl / inv,
        "mean_trade_ret": float(rets.mean()), "median_trade_ret": float(np.median(rets)),
        "win_rate": float((rets > 0).mean()), "xirr": xirr(flows),
        "median_hold_days": float(np.median(hold)), "mean_hold_days": float(hold.mean()),
        "peak_capital": peak, "peak_capital_day": peak_day,
        "first_buy": min(t["buy_day"] for t in closed), "last_exit": max(t["exit_day"] for t in closed),
    }


def placebo(buckets_used, market, mode, half_spread, draws=500, seed=7, cap_per_index_day=False,
            method="independent", per_index=False, groupers=None):
    """
    Null distribution: keep each closed bucket's index and window length (in sessions) but move it to
    a random start within that index's tradeable history. Same dip rule, same costs. Answers "would
    random windows on the same sectors have done as well?" - i.e. does the cosmic TIMING add anything.

    groupers: optional {name: fn(trade) -> label}. Each draw then also reports the mean closed-trade return
    per label, as a final {name: {label: mean}} element. Fake buckets keep their original id, so a grouper
    may look a trade's call up by trade["bucket"].
    """
    rng = np.random.default_rng(seed)
    specs = []
    for b in buckets_used:
        idx = b["index"]
        s = market.closes[idx]
        days = s.index[s.index >= market.launch[idx]]
        first = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[idx])
        n = int(((s.index >= first) & (s.index <= pd.Timestamp(b["exit_day"]))).sum())
        if n < 1 or len(days) <= n:
            continue
        specs.append((b, days, n))
    out = []
    # For method="shift": each bucket's first-day position within its index's tradeable days.
    pos0 = {}
    for b, days, n in specs:
        first = max(pd.Timestamp(b["window_start"]), pd.Timestamp(b["signal_day"]), market.launch[b["index"]])
        pos0[b["id"]] = int(days.searchsorted(first))
    for _ in range(draws):
        fake = []
        offsets = {}
        for b, days, n in specs:
            if method == "shift":
                # One random circular offset per INDEX: every call on that sector moves together, so
                # their overlaps (which the per-day cap acts on) and window lengths are preserved.
                k = offsets.setdefault(b["index"], int(rng.integers(0, len(days))))
                i = (pos0[b["id"]] + k) % len(days)
                if i + n - 1 >= len(days):
                    # Would run past the end of the history. Dropping it would bias the control
                    # toward short windows (long ones wrap more often), so place it independently.
                    i = int(rng.integers(0, len(days) - n))
            else:
                i = int(rng.integers(0, len(days) - n))
            fb = dict(b, signal_day=days[i].date().isoformat(), window_start=days[i].date().isoformat(),
                      window_end=days[i + n - 1].date().isoformat())
            fake.append(fb)
        tr, _ = simulate(fake, market, mode=mode, half_spread=half_spread, cap_per_index_day=cap_per_index_day)
        s = summarize(tr)
        row = (s.get("return_on_invested"), s.get("mean_trade_ret"), s.get("buys"))
        if per_index:
            acc = {}
            for t in tr:
                if not t["open"]:
                    a = acc.setdefault(t["index"], [0.0, 0])
                    a[0] += t["ret"]
                    a[1] += 1
            row = row + ({k: v[0] / v[1] for k, v in acc.items()},)
        if groupers:
            gm = {}
            for name, fn in groupers.items():
                acc = {}
                for t in tr:
                    if not t["open"]:
                        a = acc.setdefault(fn(t), [0.0, 0])
                        a[0] += t["ret"]
                        a[1] += 1
                gm[name] = {k: v[0] / v[1] for k, v in acc.items()}
            row = row + (gm,)
        out.append(row)
    return out


def breakdown(trades, key):
    out = {}
    for t in trades:
        if t["open"]:
            continue
        k = key(t)
        d = out.setdefault(k, {"buys": 0, "invested": 0.0, "pnl": 0.0, "wins": 0})
        d["buys"] += 1
        d["invested"] += t["invested"]
        d["pnl"] += t["proceeds"] - t["invested"]
        d["wins"] += t["ret"] > 0
    for d in out.values():
        d["return_on_invested"] = d["pnl"] / d["invested"] if d["invested"] else None
        d["win_rate"] = d["wins"] / d["buys"] if d["buys"] else None
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def run(out_dir, draws=500, log=print):
    os.makedirs(out_dir, exist_ok=True)
    days = load_bullish_days()
    log("decision days %d (%s .. %s)" % (len(days), days[0][0], days[-1][0]))
    buckets, skipped = build_buckets(days)
    log("buckets %d; skipped calls %s" % (len(buckets), sum(skipped.values())))
    market = Market(load_closes())
    report = {"engine_replay": os.path.basename(replay_file()), "decision_days": len(days),
              "first_day": str(days[0][0]), "last_day": str(days[-1][0]),
              "prices_last_day": str(market.last_day.date()), "buckets": len(buckets),
              "skipped_calls": skipped, "variants": {}}
    variants = [("close", 0.0005, False), ("next", 0.0005, False), ("close", 0.0, False),
                ("close", 0.0015, False), ("close", 0.0005, True)]
    for mode, hs, cap in variants:
        name = "%s_spread%.2f%s" % (mode, hs * 100, "_cap1L" if cap else "")
        trades, results = simulate(buckets, market, mode=mode, half_spread=hs, cap_per_index_day=cap)
        summ = summarize(trades)
        opened = [t for t in trades if t["open"]]
        v = {"mode": mode, "half_spread": hs, "cap_per_index_day": cap, "closed": summ,
             "open_positions": {"buys": len(opened), "invested": sum(t["invested"] for t in opened),
                                "mtm_pnl": sum(t["proceeds"] - t["invested"] for t in opened)},
             "bucket_status": pd.Series([r["status"] for r in results]).value_counts().to_dict()}
        if mode in ("close", "next") and hs == 0.0005 and not cap:
            used = [r for r in results if r["status"] == "closed"]
            log("placebo %s: %d draws over %d closed buckets" % (name, draws, len(used)))
            pl = placebo(used, market, mode, hs, draws=draws)
            roi = np.array([p[0] for p in pl if p[0] is not None])
            mtr = np.array([p[1] for p in pl if p[1] is not None])
            v["placebo"] = {
                "draws": len(roi),
                "return_on_invested": {"p05": float(np.percentile(roi, 5)), "median": float(np.median(roi)),
                                       "p95": float(np.percentile(roi, 95)),
                                       "actual_percentile": float((roi < summ["return_on_invested"]).mean() * 100)},
                "mean_trade_ret": {"p05": float(np.percentile(mtr, 5)), "median": float(np.median(mtr)),
                                   "p95": float(np.percentile(mtr, 95)),
                                   "actual_percentile": float((mtr < summ["mean_trade_ret"]).mean() * 100)},
            }
            v["by_index"] = breakdown(trades, lambda t: t["index"])
            v["by_year"] = breakdown(trades, lambda t: t["buy_day"][:4])
            v["by_confidence"] = breakdown(trades, lambda t: t["confidence"])
            v["by_map_quality"] = breakdown(trades, lambda t: t["map_quality"])
            pd.DataFrame(trades).to_csv(os.path.join(out_dir, "trades_%s.csv" % name), index=False)
            pd.DataFrame(results).to_csv(os.path.join(out_dir, "buckets_%s.csv" % name), index=False)
        report["variants"][name] = v
        c = summ
        log("%-26s buys %5s  ROI %s  XIRR %s  win %s" % (
            name, c.get("buys"), "%.2f%%" % (100 * c["return_on_invested"]) if c.get("buys") else "-",
            "%.2f%%" % (100 * c["xirr"]) if c.get("xirr") is not None else "-",
            "%.1f%%" % (100 * c["win_rate"]) if c.get("buys") else "-"))
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, default=str)
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description="Cosmic bullish-call dip-buy backtest")
    p.add_argument("--out", default=None)
    p.add_argument("--draws", type=int, default=500)
    args = p.parse_args(argv)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    out = args.out or os.path.join(root, "data", "cosmic_backtest", "dip_runs",
                                   datetime.datetime.now().strftime("dip_%Y%m%d_%H%M%S"))

    def log(m):
        print(str(m).encode("ascii", "replace").decode("ascii"), flush=True)

    run(out, draws=args.draws, log=log)
    log("written to %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
