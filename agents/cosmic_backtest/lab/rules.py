"""
rules.py - the pre-registered rules, each a fixed function of the sky.

Every rule returns calls: rows of (rule, instrument, direction, start, end), direction +1 (UP) or
-1 (DOWN). A rule that holds a state day after day (Venus in its own sign, Mercury retrograde, a good
tara) emits one call per unbroken run of that state, not one per day.

Rules are written down here, with their source, BEFORE their development result is seen. A
variant is a separate rule so it counts toward the false-discovery correction. Do not edit a rule
after looking at its result and re-run it as the same id: give it a new id, and the registry will
record that one more thing was tried.

Conventions shared by all rules:
  * sidereal (Lahiri) for Vedic rules, tropical for Western ones
  * "conjunction" in a Vedic rule means sharing a sign unless the rule says otherwise
  * Vedic aspects (graha drishti), counted in signs from the aspecting planet: every planet the 7th;
    Mars also 4th and 8th; Jupiter also 5th and 9th; Saturn also 3rd and 10th; Rahu and Ketu
    also 5th and 9th
  * India-wide rules score on the Sensex (1997-); US rules on the S&P 500 (1990-)
"""

import numpy as np
import pandas as pd

from agents.cosmic_backtest.lab import natal
from agents.cosmic_backtest.lab import sky as skymod
from agents.cosmic_engine.chart import COMBUSTION_ORBS, dignity
from agents.cosmic_engine.kb.bridge import CLASSICAL_TO_MODERN
from agents.cosmic_engine.kb.planets import PLANET_COMMODITY, PLANET_SECTOR
from agents.cosmic_backtest.instruments import resolve

UP, DOWN = 1, -1
INDIA = ("SENSEX",)
US = ("SPX",)
INDIA_US = ("SENSEX", "SPX")

RULES = []


def rule(rule_id, family, tradition, source, claim):
    def deco(fn):
        RULES.append({"id": rule_id, "family": family, "tradition": tradition,
                      "source": source, "claim": claim, "fn": fn})
        return fn
    return deco


# ---------------------------------------------------------------------------
# Shared context (computed once per run)
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, sky):
        self.sky = sky
        self.dates = sky.index
        self._cache = {}

    def get(self, key, fn):
        if key not in self._cache:
            self._cache[key] = fn()
        return self._cache[key]

    @property
    def ingresses(self):
        return self.get("ingresses", lambda: skymod.sun_ingresses(self.sky))

    @property
    def new_moons(self):
        return self.get("new_moons", lambda: skymod.new_moons(self.sky))

    @property
    def eclipses(self):
        return self.get("eclipses", skymod.eclipses)

    @property
    def india(self):
        return self.get("india", natal.india_chart)

    @property
    def ashtakavarga(self):
        return self.get("av", lambda: natal.ashtakavarga(self.india))

    def col(self, name):
        return self.sky[name].values


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def state_calls(ctx, state, instruments, rule_id):
    """One call per unbroken run of a nonzero state, for each instrument."""
    s = np.asarray(state, dtype=int)
    change = np.r_[True, s[1:] != s[:-1]]
    gid = np.cumsum(change)
    df = pd.DataFrame({"d": ctx.dates, "s": s, "g": gid})
    agg = df.groupby("g").agg(start=("d", "first"), end=("d", "last"), direction=("s", "first"))
    agg = agg[agg["direction"] != 0]
    out = [agg.assign(instrument=i) for i in instruments]
    if not out:
        return _empty()
    res = pd.concat(out, ignore_index=True)
    res["rule"] = rule_id
    return res[["rule", "instrument", "direction", "start", "end"]]


def interval_calls(intervals, direction, instruments, rule_id, merge=True):
    """Calls from explicit (start, end) date pairs; overlapping intervals are merged first."""
    iv = sorted((pd.Timestamp(a).normalize(), pd.Timestamp(b).normalize()) for a, b in intervals)
    if merge:
        merged = []
        for a, b in iv:
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        iv = merged
    rows = [{"rule": rule_id, "instrument": i, "direction": direction, "start": a, "end": b}
            for i in instruments for a, b in iv]
    return pd.DataFrame(rows) if rows else _empty()


def _empty():
    return pd.DataFrame(columns=["rule", "instrument", "direction", "start", "end"])


def angsep(a, b):
    d = np.abs(np.asarray(a) - np.asarray(b)) % 360.0
    return np.minimum(d, 360.0 - d)


ASPECT_HOUSES = {"Mars": (4, 7, 8), "Jupiter": (5, 7, 9), "Saturn": (3, 7, 10),
                 "Rahu": (5, 7, 9), "Ketu": (5, 7, 9)}


def aspects(from_sign, to_sign, body):
    """Vedic graha drishti, vectorised over sign arrays."""
    house = (np.asarray(to_sign) - np.asarray(from_sign)) % 12 + 1
    return np.isin(house, ASPECT_HOUSES.get(body, (7,)))


def _dignity_array(ctx, body):
    def build():
        lon = ctx.col(body + "_sid")
        return np.array([dignity(body, skymod.SIGNS[int(x // 30)], x % 30) for x in lon])
    return ctx.get("dig_" + body, build)


ENGINE_MALEFICS = ("Mars", "Saturn", "Rahu", "Ketu", "Sun")   # agents/cosmic_engine/chart.py
ENGINE_BENEFICS = ("Jupiter", "Venus", "Moon", "Mercury")


def condition(ctx, body, variant="engine"):
    """
    Per-day planet condition: -1 afflicted, +1 strong, 0 neutral.

    'engine' reproduces agents/cosmic_engine/signals.condition(): afflicted = combust, retrograde,
    debilitated, or within 8 deg of a malefic; strong = exalted/own/mooltrikona or within 8 deg of a
    benefic, and not afflicted. Variants change exactly one thing:
      'aspects'        + Vedic aspects: Mars or Saturn aspecting the planet's sign afflicts it;
                         Jupiter (5/7/9) or Venus (7) aspecting it strengthens it
      'retro_strength' retrograde counts as strength (cheshta bala), not affliction
      'signconj'       conjunction = sharing a sign, not an 8 deg orb
    """
    key = "cond_%s_%s" % (body, variant)

    def build():
        sky = ctx.sky
        lon = sky[body + "_sid"].values
        sign = sky[body + "_sign"].values
        retro = sky[body + "_retro"].values.astype(bool)
        dig = _dignity_array(ctx, body)
        orb = COMBUSTION_ORBS.get(body)
        combust = (angsep(lon, sky["Sun_sid"].values) <= orb) if orb else np.zeros(len(lon), bool)

        def near(names):
            hit = np.zeros(len(lon), bool)
            for m in names:
                if m == body:
                    continue
                if variant == "signconj":
                    hit |= sign == sky[m + "_sign"].values
                else:
                    hit |= angsep(lon, sky[m + "_sid"].values) <= 8.0
            return hit

        conj_mal = near(ENGINE_MALEFICS)
        aff = combust | (dig == "debilitated") | conj_mal
        good = np.isin(dig, ("exalted", "own", "mooltrikona")) | near(ENGINE_BENEFICS)
        if variant == "retro_strength":
            good = good | retro
        else:
            aff = aff | retro
        if variant == "aspects":
            for m in ("Mars", "Saturn"):
                if m != body:
                    aff |= aspects(sky[m + "_sign"].values, sign, m)
            if body != "Jupiter":
                good |= aspects(sky["Jupiter_sign"].values, sign, "Jupiter")
            if body != "Venus":
                good |= aspects(sky["Venus_sign"].values, sign, "Venus")
        return np.where(aff, -1, np.where(good, 1, 0))

    return ctx.get(key, build)


# ---------------------------------------------------------------------------
# F1  Engine fidelity: section 1 (planet -> commodity) and section 20 (planet -> sector)
# ---------------------------------------------------------------------------

CLASSICAL_BODIES = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn")


def _engine_commodity_map():
    """What the engine actually trades today: an exact-case match into the bridge."""
    out = {}
    for body in CLASSICAL_BODIES:
        items = [c for c in PLANET_COMMODITY[body]["governs_list"] if c in CLASSICAL_TO_MODERN][:3]
        keys = [resolve(CLASSICAL_TO_MODERN[c]["instrument"], "commodity")["instrument"] for c in items]
        out[body] = [k for k in keys if k]
    return out


# What section 1 actually says, matched case-insensitively to tradeable futures. The engine's
# exact-case match silently drops every lower-case item, leaving only Sun->Gold and Moon->Silver.
FIXED_COMMODITY_MAP = {
    "Sun": ["GOLD", "COPPER"],             # Gold, copper
    "Moon": ["SILVER", "RICE", "WHEAT"],   # Silver, rice, wheat
    "Mars": ["SUGAR", "COPPER"],           # jaggery (gur), copper
    "Jupiter": ["WHEAT", "SUGAR"],         # wheat, sugarcane
    "Venus": ["SILVER", "COTTON"],         # silver, cotton
    "Mercury": [],                         # pulses, oilseeds: no liquid futures series
    "Saturn": [],                          # gram, iron, wool: none on the feed
}


def _commodity_rule(ctx, rule_id, variant, cmap):
    parts = []
    for body in CLASSICAL_BODIES:
        insts = cmap.get(body) or []
        if not insts:
            continue
        # S1: afflicted -> prices rise; strong -> prices ease.
        parts.append(state_calls(ctx, -condition(ctx, body, variant), insts, rule_id))
    return pd.concat(parts, ignore_index=True) if parts else _empty()


@rule("F1C.engine", "F1 engine fidelity", "Vedic (rulebook)", "S1, S21",
      "Engine as built: afflicted planet's commodities UP, strong planet's DOWN (Sun->gold, Moon->silver only)")
def f1c_engine(ctx):
    return _commodity_rule(ctx, "F1C.engine", "engine", _engine_commodity_map())


@rule("F1C.fixedmap", "F1 engine fidelity", "Vedic (rulebook)", "S1, S21",
      "Same rule with section 1's full commodity list (gold, copper, silver, rice, wheat, sugar, cotton)")
def f1c_fixedmap(ctx):
    return _commodity_rule(ctx, "F1C.fixedmap", "engine", FIXED_COMMODITY_MAP)


@rule("F1C.aspects", "F1 engine fidelity", "Vedic (Parashari)", "S1 + graha drishti",
      "Full list, and Mars/Saturn aspects afflict, Jupiter/Venus aspects strengthen")
def f1c_aspects(ctx):
    return _commodity_rule(ctx, "F1C.aspects", "aspects", FIXED_COMMODITY_MAP)


@rule("F1C.retro_strength", "F1 engine fidelity", "Vedic (BPHS cheshta bala)", "S1",
      "Full list, retrograde counted as strength instead of affliction")
def f1c_retro(ctx):
    return _commodity_rule(ctx, "F1C.retro_strength", "retro_strength", FIXED_COMMODITY_MAP)


@rule("F1C.signconj", "F1 engine fidelity", "Vedic", "S1",
      "Full list, conjunction = same sign instead of 8 deg orb")
def f1c_signconj(ctx):
    return _commodity_rule(ctx, "F1C.signconj", "signconj", FIXED_COMMODITY_MAP)


def _sector_map(n):
    out = {}
    for body, row in PLANET_SECTOR.items():
        if body not in skymod.BODIES:
            continue
        keys = []
        for s in row["sectors_list"][:n]:
            k = resolve(s, "sector")["instrument"]
            if k and k not in keys:
                keys.append(k)
        out[body] = keys
    return out


def _sector_rule(ctx, rule_id, variant):
    dig_map, retro_map = _sector_map(2), _sector_map(3)
    parts = []
    for body in dig_map:
        # The engine runs every body with a section 20 row through condition(), outer planets and
        # nodes included; the nodes never count as retrograde.
        cond = condition(ctx, body, variant)
        retro = ctx.col(body + "_retro").astype(bool)
        # S20: retrograde -> ruled sectors (first 3) DOWN; otherwise strong UP / afflicted DOWN (first 2)
        for inst in retro_map[body]:
            st = np.where(retro, DOWN, cond if inst in dig_map[body] else 0)
            parts.append(state_calls(ctx, st, [inst], rule_id))
    return pd.concat(parts, ignore_index=True) if parts else _empty()


@rule("F1S.engine", "F1 engine fidelity", "Vedic (rulebook)", "S20",
      "Engine as built: retrograde planet's sectors DOWN; strong planet's sectors UP, afflicted DOWN")
def f1s_engine(ctx):
    return _sector_rule(ctx, "F1S.engine", "engine")


@rule("F1S.aspects", "F1 engine fidelity", "Vedic (Parashari)", "S20 + graha drishti",
      "Same with Vedic aspects in the strength test")
def f1s_aspects(ctx):
    return _sector_rule(ctx, "F1S.aspects", "aspects")


@rule("F1S.signconj", "F1 engine fidelity", "Vedic", "S20",
      "Same with sign-based conjunction")
def f1s_signconj(ctx):
    return _sector_rule(ctx, "F1S.signconj", "signconj")


# ---------------------------------------------------------------------------
# F2  Lunar phase (Western research; Vedic Amavasya/Poornima, S10)
# ---------------------------------------------------------------------------

DEG_PER_DAY = 360.0 / 29.530589 + 0.0  # mean elongation rate ~12.19 deg/day


def _phase_state(ctx, days):
    e = ctx.col("elong")
    w = days * DEG_PER_DAY
    near_new = (e < w) | (e > 360.0 - w)
    near_full = np.abs(e - 180.0) < w
    return np.where(near_new, UP, np.where(near_full, DOWN, 0))


@rule("F2.phase7", "F2 lunar phase", "Western research / Vedic S10", "Dichev & Janes 2003; Yuan et al 2006",
      "15 days around new moon UP, 15 days around full moon DOWN")
def f2_phase7(ctx):
    return state_calls(ctx, _phase_state(ctx, 7), INDIA_US, "F2.phase7")


@rule("F2.phase3", "F2 lunar phase", "Western research / Vedic S10", "as F2.phase7",
      "+/-3 days around new moon UP, around full moon DOWN")
def f2_phase3(ctx):
    return state_calls(ctx, _phase_state(ctx, 3), INDIA_US, "F2.phase3")


# ---------------------------------------------------------------------------
# F3  Transit Moon against India's natal Moon (Pushya, Cancer)
# ---------------------------------------------------------------------------

@rule("F3.tara", "F3 Moon vs India natal Moon", "Vedic (muhurta)", "Tara bala",
      "Moon in Sampat/Kshema/Sadhana/Mitra/Parama-mitra tara from Pushya UP; Vipat/Pratyari/Naidhana DOWN")
def f3_tara(ctx):
    natal_nak = ctx.india["Moon_nak"]
    tara = ((ctx.col("Moon_nak") - natal_nak) % 27) % 9 + 1
    st = np.where(np.isin(tara, (2, 4, 6, 8, 9)), UP, np.where(np.isin(tara, (3, 5, 7)), DOWN, 0))
    return state_calls(ctx, st, INDIA, "F3.tara")


@rule("F3.chandrashtama", "F3 Moon vs India natal Moon", "Vedic (muhurta)", "Chandrashtama",
      "Moon in the 8th sign from India's Moon (Aquarius) DOWN")
def f3_chandrashtama(ctx):
    eighth = (ctx.india["Moon"] + 7) % 12
    st = np.where(ctx.col("Moon_sign") == eighth, DOWN, 0)
    return state_calls(ctx, st, INDIA, "F3.chandrashtama")


@rule("F3.chandrabala", "F3 Moon vs India natal Moon", "Vedic (muhurta)", "Chandra bala",
      "Moon in houses 1/3/6/7/10/11 from India's Moon UP; 4/8/12 DOWN")
def f3_chandrabala(ctx):
    house = (ctx.col("Moon_sign") - ctx.india["Moon"]) % 12 + 1
    st = np.where(np.isin(house, (1, 3, 6, 7, 10, 11)), UP,
                  np.where(np.isin(house, (4, 8, 12)), DOWN, 0))
    return state_calls(ctx, st, INDIA, "F3.chandrabala")


# ---------------------------------------------------------------------------
# F4  Ashtakavarga of India's chart
# ---------------------------------------------------------------------------

@rule("F4.moon_sav", "F4 Ashtakavarga", "Vedic (BPHS)", "Sarvashtakavarga transit",
      "Moon transiting a sign with >=28 SAV bindus UP, <28 DOWN")
def f4_moon_sav(ctx):
    _bav, sav = ctx.ashtakavarga
    s = np.array(sav)[ctx.col("Moon_sign")]
    return state_calls(ctx, np.where(s >= 28, UP, DOWN), INDIA, "F4.moon_sav")


@rule("F4.slow_sav", "F4 Ashtakavarga", "Vedic (BPHS)", "Sarvashtakavarga transit",
      "Jupiter and Saturn both in >=28-bindu signs UP; both in <28 DOWN")
def f4_slow_sav(ctx):
    _bav, sav = ctx.ashtakavarga
    sav = np.array(sav)
    j = sav[ctx.col("Jupiter_sign")] >= 28
    s = sav[ctx.col("Saturn_sign")] >= 28
    st = np.where(j & s, UP, np.where(~j & ~s, DOWN, 0))
    return state_calls(ctx, st, INDIA, "F4.slow_sav")


@rule("F4.moon_bav", "F4 Ashtakavarga", "Vedic (BPHS)", "Bhinnashtakavarga transit",
      "Moon transiting a sign with >=4 bindus in its own BAV UP, <=3 DOWN")
def f4_moon_bav(ctx):
    bav, _sav = ctx.ashtakavarga
    b = np.array(bav["Moon"])[ctx.col("Moon_sign")]
    return state_calls(ctx, np.where(b >= 4, UP, DOWN), INDIA, "F4.moon_bav")


# ---------------------------------------------------------------------------
# F5  Sun ingress (Sankranti) chart - section 3 / 3A
# ---------------------------------------------------------------------------

# Section 3's tables and the Teji/Manda classification live in the engine (one transcription of the
# rulebook, shared by the engine's generator and this lab rule).
from agents.cosmic_engine.signals_extra import (  # noqa: E402
    INGRESS_COMMODITIES, METAL_SIGNS, classify_ingress,
)


def _ingress_windows(ctx):
    ing = ctx.ingresses
    when = list(ing.index)
    out = []
    for i, ts in enumerate(when[:-1]):
        start = ts.normalize() + (pd.Timedelta(days=1) if ts.hour >= 10 else pd.Timedelta(0))
        nxt = when[i + 1]
        end = nxt.normalize() - pd.Timedelta(days=1)
        row = ing.iloc[i]
        out.append((start, end, int(row["sign"]), classify_ingress(row)))
    return out


@rule("F5.commodities", "F5 Sun ingress chart", "Vedic (rulebook)", "S3",
      "Afflicted (Teji) ingress: the sign's commodities UP for the month; benefic (Manda): DOWN where S3 says prices fall")
def f5_commodities(ctx):
    rows = []
    for start, end, sign, cls in _ingress_windows(ctx):
        if cls is None:
            continue
        teji, tdir, manda, mdir = INGRESS_COMMODITIES[sign]
        insts, d = (teji, tdir) if cls == "teji" else (manda, mdir)
        for inst in insts:
            if d:
                rows.append({"rule": "F5.commodities", "instrument": inst, "direction": d,
                             "start": start, "end": end})
    return pd.DataFrame(rows) if rows else _empty()


@rule("F5.equities", "F5 Sun ingress chart", "Vedic (rulebook)", "S3A",
      "Teji ingress: FMCG and banks DOWN (and auto/realty/infra in metal signs, shipping in Gemini); Manda: the same UP")
def f5_equities(ctx):
    rows = []
    for start, end, sign, cls in _ingress_windows(ctx):
        if cls is None:
            continue
        d = DOWN if cls == "teji" else UP
        insts = ["FMCG", "BANK"]
        if sign in METAL_SIGNS:
            insts += ["AUTO", "REALTY", "INFRA"]
        if sign == 2 and cls == "teji":
            insts.append("SHIPPING")
        for inst in insts:
            rows.append({"rule": "F5.equities", "instrument": inst, "direction": d,
                         "start": start, "end": end})
    return pd.DataFrame(rows) if rows else _empty()


# ---------------------------------------------------------------------------
# F6  Weekday repetition in a lunar month - section 8
# ---------------------------------------------------------------------------

BULL_WEEKDAYS = (0, 2, 4)      # Monday, Wednesday, Friday: harvest, happiness, prosperity
BEAR_WEEKDAYS = (6, 1, 5, 3)   # Sunday, Tuesday, Saturday, Thursday: famine/war, bloodshed, disasters, unrest


def _lunar_months(ctx):
    nms = [t + pd.Timedelta(hours=5.5) for t in ctx.new_moons]  # IST dates
    out = []
    for a, b in zip(nms[:-1], nms[1:]):
        start = a.normalize() + pd.Timedelta(days=1)
        end = b.normalize()
        days = pd.date_range(start, end)
        counts = pd.Series(days.weekday).value_counts()
        five = set(counts[counts >= 5].index)
        out.append((start, end, five))
    return out


@rule("F6.market", "F6 weekday repetition", "Vedic (rulebook)", "S8",
      "Lunar month with five Mondays/Wednesdays/Fridays UP; five Sundays/Tuesdays/Thursdays/Saturdays DOWN (net)")
def f6_market(ctx):
    up, down = [], []
    for start, end, five in _lunar_months(ctx):
        score = len(five & set(BULL_WEEKDAYS)) - len(five & set(BEAR_WEEKDAYS))
        if score > 0:
            up.append((start, end))
        elif score < 0:
            down.append((start, end))
    return pd.concat([interval_calls(up, UP, INDIA, "F6.market", merge=False),
                      interval_calls(down, DOWN, INDIA, "F6.market", merge=False)], ignore_index=True)


@rule("F6.necessities", "F6 weekday repetition", "Vedic (rulebook)", "S8",
      "Lunar month with five Tuesdays (petrol, pulses) or five Saturdays (necessities): crude and wheat UP")
def f6_necessities(ctx):
    iv = [(s, e) for s, e, five in _lunar_months(ctx) if five & {1, 5}]
    return interval_calls(iv, UP, ("CRUDE", "WHEAT"), "F6.necessities", merge=False)


# ---------------------------------------------------------------------------
# F7  Sun conjunctions (same sign) - section 9
# ---------------------------------------------------------------------------

def _with_sun(ctx, body):
    return ctx.col("Sun_sign") == ctx.col(body + "_sign")


@rule("F7.sun_mars", "F7 Sun conjunctions", "Vedic (rulebook)", "S9",
      "Sun with Mars: energy prices rise (crude, natural gas UP)")
def f7_sun_mars(ctx):
    return state_calls(ctx, np.where(_with_sun(ctx, "Mars"), UP, 0), ("CRUDE", "NATGAS"), "F7.sun_mars")


@rule("F7.sun_jupiter", "F7 Sun conjunctions", "Vedic (rulebook)", "S9",
      "Sun with Jupiter: commodity prices rise (gold, silver, crude, copper, wheat UP)")
def f7_sun_jupiter(ctx):
    return state_calls(ctx, np.where(_with_sun(ctx, "Jupiter"), UP, 0),
                       ("GOLD", "SILVER", "CRUDE", "COPPER", "WHEAT"), "F7.sun_jupiter")


@rule("F7.sun_venus", "F7 Sun conjunctions", "Vedic (rulebook)", "S9",
      "Sun with Venus: agricultural commodities ease (wheat, corn, sugar, cotton DOWN)")
def f7_sun_venus(ctx):
    return state_calls(ctx, np.where(_with_sun(ctx, "Venus"), DOWN, 0),
                       ("WHEAT", "CORN", "SUGAR", "COTTON"), "F7.sun_venus")


@rule("F7.sun_saturn", "F7 Sun conjunctions", "Vedic (rulebook)", "S9",
      "Sun with Saturn: market stagnation (Sensex DOWN)")
def f7_sun_saturn(ctx):
    return state_calls(ctx, np.where(_with_sun(ctx, "Saturn"), DOWN, 0), INDIA, "F7.sun_saturn")


@rule("F7.sun_rahu", "F7 Sun conjunctions", "Vedic (rulebook)", "S9",
      "Sun with Rahu: black-swan volatility (Sensex DOWN)")
def f7_sun_rahu(ctx):
    return state_calls(ctx, np.where(_with_sun(ctx, "Rahu"), DOWN, 0), INDIA, "F7.sun_rahu")


# ---------------------------------------------------------------------------
# F8  Eclipses - section 5 (and the Western tradition)
# ---------------------------------------------------------------------------

@rule("F8.window15", "F8 eclipses", "Vedic S5 / Western", "S5",
      "15 days either side of an eclipse: Sensex and S&P 500 DOWN")
def f8_window15(ctx):
    iv = [(t - pd.Timedelta(days=15), t + pd.Timedelta(days=15)) for t, _k in ctx.eclipses]
    return interval_calls(iv, DOWN, INDIA_US, "F8.window15")


@rule("F8.after30", "F8 eclipses", "Vedic S5", "S5",
      "30 days after an eclipse: Sensex and S&P 500 DOWN")
def f8_after30(ctx):
    iv = [(t, t + pd.Timedelta(days=30)) for t, _k in ctx.eclipses]
    return interval_calls(iv, DOWN, INDIA_US, "F8.after30")


# ---------------------------------------------------------------------------
# F9  Retrograde periods - section 20, Western practice
# ---------------------------------------------------------------------------

def _retro_rule(ctx, body, insts, rule_id):
    return state_calls(ctx, np.where(ctx.col(body + "_retro").astype(bool), DOWN, 0), insts, rule_id)


@rule("F9.mercury", "F9 retrogrades", "Western / S20", "S20",
      "Mercury retrograde: Sensex and S&P 500 DOWN")
def f9_mercury(ctx):
    return _retro_rule(ctx, "Mercury", INDIA_US, "F9.mercury")


@rule("F9.venus", "F9 retrogrades", "Vedic S20", "S20",
      "Venus retrograde: luxury dips (Titan, Nifty Consumption DOWN)")
def f9_venus(ctx):
    return _retro_rule(ctx, "Venus", ("JEWELLERY", "CONSUMPTION"), "F9.venus")


@rule("F9.mars", "F9 retrogrades", "Vedic S20", "S20",
      "Mars retrograde: real estate stalls (Nifty Realty DOWN)")
def f9_mars(ctx):
    return _retro_rule(ctx, "Mars", ("REALTY",), "F9.mars")


@rule("F9.jupiter", "F9 retrogrades", "Vedic S20", "S20",
      "Jupiter retrograde: banking pullback (Nifty Bank, Fin Services DOWN)")
def f9_jupiter(ctx):
    return _retro_rule(ctx, "Jupiter", ("BANK", "FINSERV"), "F9.jupiter")


@rule("F9.saturn", "F9 retrogrades", "Vedic S20", "S20",
      "Saturn retrograde: PSU underperformance (Nifty PSE, PSU Bank DOWN)")
def f9_saturn(ctx):
    return _retro_rule(ctx, "Saturn", ("PSE", "PSUBANK"), "F9.saturn")


# ---------------------------------------------------------------------------
# F10 Western aspects (tropical)
# ---------------------------------------------------------------------------

BRADLEY_BODIES = ("Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto")
_BENEFIC_W = ("Venus", "Jupiter")
_MALEFIC_W = ("Mars", "Saturn")


def bradley_index(ctx):
    """
    A Bradley-style aspect balance, simplified and stated in full so it can be checked:
    for each pair of Venus, Mars, Jupiter, Saturn, Uranus, Neptune, Pluto (tropical), an aspect within
    15 deg scores 10 x (1 - deviation / 15), signed +1 for sextile and trine, -1 for square and
    opposition, and for a conjunction +1 if the pair holds Venus or Jupiter and no Mars or Saturn,
    -1 for the reverse, 0 otherwise. Bradley's original weights and declination terms are not used.
    """
    def build():
        total = np.zeros(len(ctx.dates))
        for i, a in enumerate(BRADLEY_BODIES):
            for b in BRADLEY_BODIES[i + 1:]:
                sep = angsep(ctx.col(a + "_trop"), ctx.col(b + "_trop"))
                pair = {a, b}
                ben, mal = bool(pair & set(_BENEFIC_W)), bool(pair & set(_MALEFIC_W))
                conj_v = 1 if (ben and not mal) else (-1 if (mal and not ben) else 0)
                for angle, val in ((0, conj_v), (60, 1), (90, -1), (120, 1), (180, -1)):
                    if val == 0:
                        continue
                    dev = np.abs(sep - angle)
                    total += val * np.clip(1.0 - dev / 15.0, 0.0, None) * 10.0
        return total
    return ctx.get("bradley", build)


@rule("F10.bradley", "F10 Western aspects", "Western (Bradley-style)", "Bradley 1948, simplified",
      "Aspect index rising that day: UP; falling: DOWN")
def f10_bradley(ctx):
    idx = bradley_index(ctx)
    d = np.r_[0.0, np.diff(idx)]
    return state_calls(ctx, np.sign(d).astype(int), INDIA_US, "F10.bradley")


def _hard(ctx, a, b, orb=4.0):
    sep = angsep(ctx.col(a + "_trop"), ctx.col(b + "_trop"))
    return (sep <= orb) | (np.abs(sep - 90.0) <= orb) | (sep >= 180.0 - orb)


@rule("F10.mars_saturn", "F10 Western aspects", "Western", "malefic hard aspects",
      "Mars-Saturn conjunction, square or opposition (4 deg): Sensex and S&P 500 DOWN")
def f10_mars_saturn(ctx):
    return state_calls(ctx, np.where(_hard(ctx, "Mars", "Saturn"), DOWN, 0), INDIA_US, "F10.mars_saturn")


@rule("F10.venus_jupiter", "F10 Western aspects", "Western", "benefic conjunction",
      "Venus-Jupiter conjunction (4 deg): Sensex and S&P 500 UP")
def f10_venus_jupiter(ctx):
    sep = angsep(ctx.col("Venus_trop"), ctx.col("Jupiter_trop"))
    return state_calls(ctx, np.where(sep <= 4.0, UP, 0), INDIA_US, "F10.venus_jupiter")


@rule("F10.saturn_outer", "F10 Western aspects", "Western", "Saturn-outer planet cycles",
      "Saturn hard aspect (4 deg) to Uranus, Neptune or Pluto: Sensex and S&P 500 DOWN")
def f10_saturn_outer(ctx):
    hard = np.zeros(len(ctx.dates), bool)
    for o in ("Uranus", "Neptune", "Pluto"):
        hard |= _hard(ctx, "Saturn", o)
    return state_calls(ctx, np.where(hard, DOWN, 0), INDIA_US, "F10.saturn_outer")


# ---------------------------------------------------------------------------
# F11 Gochara of Jupiter from India's Moon sign
# ---------------------------------------------------------------------------

@rule("F11.jupiter_gochara", "F11 gochara", "Vedic (Phaladeepika)", "transit results from Moon",
      "Jupiter in the 2nd/5th/7th/9th/11th from India's Moon UP, other houses DOWN")
def f11_jupiter(ctx):
    house = (ctx.col("Jupiter_sign") - ctx.india["Moon"]) % 12 + 1
    st = np.where(np.isin(house, (2, 5, 7, 9, 11)), UP, DOWN)
    return state_calls(ctx, st, INDIA, "F11.jupiter_gochara")
