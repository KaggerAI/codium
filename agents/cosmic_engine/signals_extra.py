"""
signals_extra.py - generators for four rulebook sections the original seven never covered.

    S3 / S3A   Sun ingress (Sankranti) chart: Teji/Manda for the month, and its equity transmission
    S8         weekday repetition in a lunar month
    S9         Sun's planetary associations (same sign)
    S5 + S17/18 eclipses applied to markets (the original generator maps eclipses only to countries,
               which no price series can score)

OFF BY DEFAULT. signals.build() includes these only when EXTRA_RULES is true (environment variable
COSMIC_ENGINE_EXTRA_RULES=1, or set by the backtest for one run). With it off the engine's output is
byte-identical to before, so the live shadow engine is unchanged until someone decides otherwise.

Where the rulebook gives no price direction the generator makes no call. Interpretation choices are
stated next to each rule; the rule lab (agents/cosmic_backtest/lab/rules.py, families F5-F8) tested
standalone versions of the same sections and imports the section 3 tables from here.
"""

import os

import pandas as pd
import swisseph as swe

from agents.cosmic_engine import events as events_mod
from agents.cosmic_engine.chart import SIGNS, angular_separation

EXTRA_RULES = os.getenv("COSMIC_ENGINE_EXTRA_RULES", "").strip() == "1"

UP, DOWN = 1, -1

# Target strings chosen so agents/cosmic_backtest/instruments.resolve() maps each to one instrument.
TARGETS = {
    "GOLD": ("Gold", "commodity"), "SILVER": ("Silver", "commodity"),
    "CRUDE": ("Crude oil", "commodity"), "NATGAS": ("Natural gas", "commodity"),
    "COPPER": ("Copper", "commodity"), "WHEAT": ("Wheat", "commodity"),
    "CORN": ("Maize", "commodity"), "RICE": ("Rice", "commodity"),
    "SUGAR": ("Sugar", "commodity"), "COTTON": ("Cotton", "commodity"),
    "FMCG": ("FMCG", "sector"), "BANK": ("Banking", "sector"), "AUTO": ("Auto", "sector"),
    "REALTY": ("Real estate", "sector"), "INFRA": ("Infrastructure", "sector"),
    "SHIPPING": ("Shipping", "sector"),
    "NIFTY50": ("Large-cap indices", "index"), "INDIAVIX": ("India VIX", "index"),
}

# Vedic graha drishti, in houses counted from the aspecting planet.
ASPECT_HOUSES = {"Mars": (4, 7, 8), "Jupiter": (5, 7, 9), "Saturn": (3, 7, 10),
                 "Rahu": (5, 7, 9), "Ketu": (5, 7, 9)}


def aspects(from_sign, to_sign, body):
    return ((to_sign - from_sign) % 12 + 1) in ASPECT_HOUSES.get(body, (7,))


# ---------------------------------------------------------------------------
# S3 / S3A  Sun ingress chart
# ---------------------------------------------------------------------------

# Per sign the Sun enters (sidereal index): (Teji instruments, Teji direction, Manda instruments,
# Manda direction), transcribed from section 3's table. A side whose text gives no price direction
# ("high volatility", "orderly cycles", "trade expansion", "steady supply") has no call.
INGRESS_COMMODITIES = {
    0: (["GOLD", "SILVER", "CRUDE"], UP, ["GOLD", "SILVER", "CRUDE"], DOWN),      # Aries
    1: (["COTTON", "GOLD", "SILVER"], UP, ["COTTON", "GOLD", "SILVER"], DOWN),    # Taurus
    2: (["GOLD", "SILVER", "CRUDE", "COPPER", "WHEAT", "CORN"], UP, [], 0),         # Gemini
    3: ([], 0, [], 0),                                                              # Cancer
    4: (["COTTON"], UP, ["GOLD", "SILVER"], DOWN),                                  # Leo
    5: (["CRUDE", "SILVER", "COTTON", "GOLD", "SUGAR"], UP, [], 0),                 # Virgo
    6: (["WHEAT", "GOLD", "COPPER"], UP, ["COTTON", "SILVER"], DOWN),               # Libra
    7: (["COTTON", "COPPER", "SILVER", "GOLD"], UP, [], 0),                         # Scorpio
    8: (["COTTON", "CRUDE", "GOLD", "SILVER", "WHEAT"], UP, [], 0),                 # Sagittarius
    9: (["COPPER", "GOLD"], UP, ["COPPER"], DOWN),                                  # Capricorn
    10: (["WHEAT", "CORN"], UP, ["WHEAT", "CORN"], DOWN),                           # Aquarius
    11: (["GOLD", "SILVER", "CRUDE", "COPPER", "WHEAT", "CORN"], UP,
         ["GOLD", "SILVER", "CRUDE", "COPPER", "WHEAT", "CORN"], DOWN),             # Pisces
}
METAL_SIGNS = (6, 7, 9)   # Libra (copper), Scorpio (copper), Capricorn (industrial metals)


def classify_ingress(row):
    """
    Section 3: 'Afflicted ingress = Sun or ingress Lagna conjoined, aspected, or hemmed by malefics
    (Mars, Saturn, Rahu, Ketu). Benefic ingress = Sun or Lagna conjoined or aspected by benefics
    (Jupiter, Venus, strong Mercury).' Returns 'teji', 'manda' or None (mixed or neither; section 3
    sends mixed charts to a resolution scheme the rulebook never defines).

    `row` holds sign indices: 'sign' (entered), 'asc_sign' (ingress Lagna, New Delhi),
    '<Body>_sign' for Mars, Saturn, Rahu, Ketu, Jupiter, Venus, Mercury, and 'Mercury_from_sun' (deg).

    Interpretation: aspects count from Mars and Saturn only; the nodes count by conjunction and
    hemming (counting node aspects too marks almost every ingress afflicted, since the axis aspects
    half the zodiac). Mercury is "strong" only when not combust (more than 14 deg from the Sun).
    """
    targets = (int(row["sign"]), int(row["asc_sign"]))
    afflicted = benefic = False
    mal_signs = {int(row[m + "_sign"]) for m in ("Mars", "Saturn", "Rahu", "Ketu")}
    for t in targets:
        for m in ("Mars", "Saturn", "Rahu", "Ketu"):
            ms = int(row[m + "_sign"])
            if ms == t or (m in ("Mars", "Saturn") and aspects(ms, t, m)):
                afflicted = True
        if (t - 1) % 12 in mal_signs and (t + 1) % 12 in mal_signs:
            afflicted = True
        for b in ("Jupiter", "Venus"):
            bs = int(row[b + "_sign"])
            if bs == t or aspects(bs, t, b):
                benefic = True
        if row["Mercury_from_sun"] > 14.0:
            ms = int(row["Mercury_sign"])
            if ms == t or aspects(ms, t, "Mercury"):
                benefic = True
    if afflicted and not benefic:
        return "teji"
    if benefic and not afflicted:
        return "manda"
    return None


_ING_BODIES = {"Sun": swe.SUN, "Mercury": swe.MERCURY, "Venus": swe.VENUS, "Mars": swe.MARS,
               "Jupiter": swe.JUPITER, "Saturn": swe.SATURN, "Rahu": swe.TRUE_NODE}


def ingress_chart(jd_ingress):
    """The row classify_ingress() needs, cast for the ingress moment at New Delhi."""
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    flags = swe.FLG_SWIEPH | swe.FLG_SIDEREAL
    t = jd_ingress + 1e-5
    lon = {b: swe.calc_ut(t, i, flags)[0][0] % 360.0 for b, i in _ING_BODIES.items()}
    lon["Ketu"] = (lon["Rahu"] + 180.0) % 360.0
    lng, lat, _alt = events_mod.DELHI_GEOPOS
    _cusps, ascmc = swe.houses_ex(t, lat, lng, b"W", swe.FLG_SIDEREAL)
    row = {b + "_sign": int(v // 30) for b, v in lon.items()}
    row["sign"] = int(lon["Sun"] // 30)
    row["asc_sign"] = int((ascmc[0] % 360.0) // 30)
    row["Mercury_from_sun"] = angular_separation(lon["Mercury"], lon["Sun"])
    return row


def _ingress_signals(jd, make):
    moments = events_mod.sun_ingress_moments(jd - 32.0, jd)
    if not moments:
        return []
    sign_name, t = max(moments.items(), key=lambda kv: kv[1])
    row = ingress_chart(t)
    cls = classify_ingress(row)
    if cls is None:
        return []
    sign = row["sign"]
    out = []
    teji, tdir, manda, mdir = INGRESS_COMMODITIES[sign]
    insts, d = (teji, tdir) if cls == "teji" else (manda, mdir)
    label = "afflicted (Teji)" if cls == "teji" else "benefic (Manda)"
    horizon = "1 month (S3: until the next Sun ingress)"
    for key in insts if d else []:
        out.append(make(key, d, "Sun",
                        ["S3 ingress: Sun enters %s, %s ingress chart" % (sign_name, label),
                         "S3 table: %s -> %s" % (sign_name, "prices rise" if d > 0 else "prices ease")],
                        tier=2, horizon=horizon))
    # S3A transmission: scarcity is bearish for FMCG and banks (and auto/realty/infra when the
    # sign's commodities are industrial metals); abundance the reverse.
    eq_dir = DOWN if cls == "teji" else UP
    eq = ["FMCG", "BANK"] + (["AUTO", "REALTY", "INFRA"] if sign in METAL_SIGNS else [])
    if sign == 2 and cls == "teji":
        eq.append("SHIPPING")   # S3A: Gemini afflicted -> logistics bottlenecks -> shipping bearish
    for key in eq:
        out.append(make(key, eq_dir, "Sun",
                        ["S3A transmission: %s ingress %s -> %s" % (sign_name, label,
                                                                    "bearish" if eq_dir < 0 else "bullish")],
                        tier=2, horizon=horizon))
    return out


# ---------------------------------------------------------------------------
# S8  Weekday repetition
# ---------------------------------------------------------------------------

WEEKDAY_LORD = {0: "Moon", 1: "Mars", 2: "Mercury", 3: "Jupiter", 4: "Venus", 5: "Saturn", 6: "Sun"}
WEEKDAY_NAME = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday",
                5: "Saturday", 6: "Sunday"}
BULL_WEEKDAYS = (0, 2, 4)      # happiness/harvest, sufficient food/progress, public prosperity
BEAR_WEEKDAYS = (6, 1, 5, 3)   # fall of government/famine, bloodshed, disasters, unrest


def _jd_to_ist_date(jd):
    y, m, d, h = swe.revjul(jd + 5.5 / 24.0)
    return pd.Timestamp(int(y), int(m), int(d))


def lunar_month_fives(jd):
    """Weekdays (Monday=0) occurring five times in the amanta lunar month containing `jd`."""
    prev_nm = events_mod.new_moon_before(jd)
    next_nm = events_mod.new_moon_before(prev_nm + 31.0)
    start = _jd_to_ist_date(prev_nm) + pd.Timedelta(days=1)
    end = _jd_to_ist_date(next_nm)
    counts = pd.Series(pd.date_range(start, end).weekday).value_counts()
    return set(int(k) for k in counts[counts >= 5].index)


def _weekday_signals(jd, make):
    five = lunar_month_fives(jd)
    if not five:
        return []
    out = []
    bull = sorted(five & set(BULL_WEEKDAYS))
    bear = sorted(five & set(BEAR_WEEKDAYS))
    names = ", ".join(WEEKDAY_NAME[w] for w in sorted(five))
    horizon = "1 month (S8: this lunar month)"
    if len(bull) != len(bear):
        d = UP if len(bull) > len(bear) else DOWN
        lead = (bull if d > 0 else bear)[0]
        out.append(make("NIFTY50", d, WEEKDAY_LORD[lead],
                        ["S8 weekday: five %s in this lunar month" % names],
                        tier=4, horizon=horizon))
    for w in five & {1, 5}:     # Tuesday: petrol/pulses rise; Saturday: necessities rise
        for key in ("CRUDE", "WHEAT"):
            out.append(make(key, UP, WEEKDAY_LORD[w],
                            ["S8 weekday: five %ss -> %s prices rise" % (
                                WEEKDAY_NAME[w], "petrol" if w == 1 else "necessities")],
                            tier=4, horizon=horizon))
    return out


# ---------------------------------------------------------------------------
# S9  Sun's associations (same sign)
# ---------------------------------------------------------------------------

SUN_PAIRS = (
    # partner, targets, direction, section 9's market line
    ("Mars", ("CRUDE", "NATGAS"), UP, "energy prices rise"),
    ("Jupiter", ("GOLD", "SILVER", "CRUDE", "COPPER", "WHEAT"), UP, "commodity prices rise"),
    ("Venus", ("WHEAT", "CORN", "SUGAR", "COTTON"), DOWN, "agricultural commodities ease"),
    ("Saturn", ("NIFTY50",), DOWN, "market stagnation"),
    ("Rahu", ("INDIAVIX",), UP, "black swan events, sharp volatility"),
)


def _sun_pair_signals(chart, make):
    bodies = chart["bodies"]
    sun = bodies["Sun"]
    out = []
    for partner, keys, d, line in SUN_PAIRS:
        p = bodies[partner]
        if p["sign"] != sun["sign"]:
            continue
        orb = angular_separation(sun["lon"], p["lon"])
        tier = 1 if orb <= 3.0 else 3   # S22: major conjunction within 3 deg is Tier 1
        for key in keys:
            out.append(make(key, d, "Sun",
                            ["S9 Sun pair: Sun with %s in %s (%.1f deg) -> %s" % (
                                partner, sun["sign"], orb, line)],
                            tier=tier, horizon="while Sun and %s share %s" % (partner, sun["sign"])))
    return out


# ---------------------------------------------------------------------------
# S5 + S17/18  eclipses applied to markets
# ---------------------------------------------------------------------------

ECLIPSE_WINDOW_DAYS = 15     # S30 Stage 2: the +/-15 day window overrides the transit tier
INDIA_LAGNA, INDIA_MOON_SUN = 1, 3     # Taurus ascendant; Moon and Sun in Cancer (1947 chart)
# S17 / S18: signs whose eclipse effects include drought, famine, failing crops or barren soil, and
# S18's rule that lunar eclipses in earth signs bring agricultural failure.
SOLAR_FAMINE_SIGNS = {"Aries", "Taurus", "Virgo", "Libra", "Capricorn"}
LUNAR_FAMINE_SIGNS = {"Taurus", "Virgo", "Capricorn", "Scorpio", "Aquarius"}


def india_eclipse_direction(e):
    """
    Section 5 applied to India's 1947 chart, in priority order:
      eclipse in the 8th from India's ascendant (Sagittarius) -> evil results: DOWN
      eclipse in the 5th/9th from India's Sun/Moon (Scorpio, Pisces): north-nodal favourable UP,
        south-nodal DOWN
      solar eclipse in a sign S17 ties to India (Capricorn; Scorpio for Delhi) -> DOWN
      otherwise a south-nodal eclipse is 'usually unfavourable' -> DOWN; north-nodal makes no claim
        (S5 calls it favourable only 'when well-aspected')
    Returns (direction or 0, reason).
    """
    s = SIGNS.index(e["sign"])
    north = e["node"] == "Rahu"
    if (s - INDIA_LAGNA) % 12 + 1 == 8:
        return DOWN, "8th from India's ascendant"
    if (s - INDIA_MOON_SUN) % 12 + 1 in (5, 9):
        return (UP, "trine to India's Sun/Moon, north-nodal") if north else \
            (DOWN, "trine to India's Sun/Moon, south-nodal")
    if e["kind"] == "solar" and e["sign"] in ("Capricorn", "Scorpio"):
        return DOWN, "S17: solar eclipse in %s afflicts India" % e["sign"]
    if not north:
        return DOWN, "south-nodal eclipse, usually unfavourable"
    return 0, "north-nodal, no claim without aspect analysis"


def _eclipse_market_signals(jd, make):
    out = []
    for e in events_mod.eclipses(jd - ECLIPSE_WINDOW_DAYS, jd + ECLIPSE_WINDOW_DAYS):
        months = e.get("effect_months")
        horizon = ("%s months (S5)" % months) if months else "1 month (S30 eclipse window)"
        body = e["body"]
        d, why = india_eclipse_direction(e)
        if d:
            out.append(make("NIFTY50", d, body,
                            ["S5 eclipse market: %s; %s" % (e["detail"], why)],
                            tier=1, horizon=horizon))
        famine = (e["kind"] == "solar" and e["sign"] in SOLAR_FAMINE_SIGNS) or \
                 (e["kind"] == "lunar" and e["sign"] in LUNAR_FAMINE_SIGNS)
        if famine:
            for key in ("WHEAT", "CORN", "RICE"):
                out.append(make(key, UP, body,
                                ["S5 eclipse market: %s eclipse in %s -> crop failure, grain scarcity"
                                 % (e["kind"], e["sign"])], tier=1, horizon=horizon))
        if e["kind"] == "solar" and e["sign"] == "Libra":
            out.append(make("REALTY", DOWN, body,
                            ["S5 eclipse market: S17 Libra solar eclipse -> real estate crisis"],
                            tier=1, horizon=horizon))
    return out


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

def build(chart, next_id):
    """Extra raw signals for the chart's moment. `next_id` continues signals.build()'s numbering."""
    from agents.cosmic_engine.signals import _signal

    jd = chart["julian_day"]

    def make(key, direction, driver, basis, tier, horizon):
        target, tclass = TARGETS[key]
        return _signal(next_id(), target, tclass, "UP" if direction > 0 else "DOWN", driver, basis,
                       tier=tier, decay=1.0, horizon=horizon,
                       extra={"driver_detail": basis[0], "extra_rule": True})

    out = []
    out.extend(_ingress_signals(jd, make))
    out.extend(_weekday_signals(jd, make))
    out.extend(_sun_pair_signals(chart, make))
    out.extend(_eclipse_market_signals(jd, make))
    return out
