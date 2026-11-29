"""
sky.py - the sky for every day 1990-2027, plus the dated events the rules key on.

Everything here is astronomy, known in advance, so none of it is lookahead. The daily table is
sampled at 06:30 UTC (12:00 IST, mid-session for Indian markets). Slow bodies do not care about
the hour; the Moon moves ~3 degrees in six hours, which is why one fixed hour is used for all days.

Sidereal positions use Lahiri, matching agents/cosmic_engine. Tropical positions are kept for the
Western rules.
"""

import os

import numpy as np
import pandas as pd
import swisseph as swe

from agents.cosmic_backtest.prices import data_dir

SKY_VERSION = 1
SKY_START = "1989-12-01"
SKY_END = "2027-06-30"
SAMPLE_HOUR_UTC = 6.5

SIGNS = ("Aries", "Taurus", "Gemini", "Cancer", "Leo", "Virgo",
         "Libra", "Scorpio", "Sagittarius", "Capricorn", "Aquarius", "Pisces")
NAK_SPAN = 360.0 / 27.0

_SWE_ID = {
    "Sun": swe.SUN, "Moon": swe.MOON, "Mercury": swe.MERCURY, "Venus": swe.VENUS,
    "Mars": swe.MARS, "Jupiter": swe.JUPITER, "Saturn": swe.SATURN, "Rahu": swe.TRUE_NODE,
    "Uranus": swe.URANUS, "Neptune": swe.NEPTUNE, "Pluto": swe.PLUTO,
}
BODIES = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Rahu", "Ketu",
          "Uranus", "Neptune", "Pluto")
# Bodies whose negative speed is a real retrograde. The nodes always move backwards in mean motion
# and the luminaries never do.
RETRO_BODIES = ("Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto")

DELHI = (28.6139, 77.2090)  # lat, lon


def lab_dir():
    d = os.path.join(data_dir(), "lab")
    os.makedirs(d, exist_ok=True)
    return d


def _calc(jd, body, sidereal):
    if body == "Ketu":
        lon, spd = _calc(jd, "Rahu", sidereal)
        return (lon + 180.0) % 360.0, spd
    flags = swe.FLG_SWIEPH | swe.FLG_SPEED | (swe.FLG_SIDEREAL if sidereal else 0)
    res = swe.calc_ut(jd, _SWE_ID[body], flags)[0]
    return res[0] % 360.0, res[3]


def positions_at(jd, sidereal=True):
    """{body: longitude} at a Julian day (UT)."""
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    return {b: _calc(jd, b, sidereal)[0] for b in BODIES}


def ascendant_sign(jd, lat=DELHI[0], lon=DELHI[1]):
    """Sidereal (Lahiri) ascendant sign index at a place."""
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    _cusps, ascmc = swe.houses_ex(jd, lat, lon, b"W", swe.FLG_SIDEREAL)
    return int((ascmc[0] % 360.0) // 30)


def _jd(ts, hour=SAMPLE_HOUR_UTC):
    return swe.julday(ts.year, ts.month, ts.day, hour)


def _jd_to_ts(jd):
    y, m, d, h = swe.revjul(jd)
    return pd.Timestamp(int(y), int(m), int(d)) + pd.Timedelta(hours=h)


def _bisect(fn, lo, hi, iterations=36):
    """fn(lo) is True and fn(hi) is False; return the boundary."""
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        if fn(mid):
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


# ---------------------------------------------------------------------------
# Daily table
# ---------------------------------------------------------------------------

def _build_daily():
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    dates = pd.date_range(SKY_START, SKY_END, freq="D")
    cols = {}
    for body in BODIES:
        sid = np.empty(len(dates))
        trop = np.empty(len(dates))
        spd = np.empty(len(dates))
        for i, ts in enumerate(dates):
            jd = _jd(ts)
            sid[i], spd[i] = _calc(jd, body, True)
            trop[i], _ = _calc(jd, body, False)
        cols[body + "_sid"] = sid
        cols[body + "_trop"] = trop
        cols[body + "_spd"] = spd
    df = pd.DataFrame(cols, index=dates)
    for body in BODIES:
        df[body + "_sign"] = (df[body + "_sid"] // 30).astype(int)
        df[body + "_nak"] = (df[body + "_sid"] // NAK_SPAN).astype(int)
        df[body + "_retro"] = (df[body + "_spd"] < 0) if body in RETRO_BODIES else False
    df["elong"] = (df["Moon_trop"] - df["Sun_trop"]) % 360.0  # 0 new moon, 180 full moon
    df["tithi"] = (df["elong"] // 12).astype(int) + 1
    df["weekday"] = df.index.weekday  # Monday 0 ... Sunday 6
    return df


def daily_sky(refresh=False):
    path = os.path.join(lab_dir(), "sky_daily_v%d.pkl" % SKY_VERSION)
    if os.path.exists(path) and not refresh:
        return pd.read_pickle(path)
    df = _build_daily()
    df.to_pickle(path)
    return df


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

def sun_ingresses(sky):
    """
    Every sidereal Sun ingress in the table, with the sky and the New Delhi ascendant at the exact
    moment. Returns a DataFrame indexed by ingress timestamp (UT) with columns:
        sign (entered), asc_sign, <body>_sign for every body, Mercury_from_sun (deg)
    """
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    sun_sign = sky["Sun_sign"].values
    rows = []
    for i in np.nonzero(sun_sign[1:] != sun_sign[:-1])[0]:
        lo, hi = _jd(sky.index[i]), _jd(sky.index[i + 1])
        prev = sun_sign[i]
        exact = _bisect(lambda t: int(_calc(t, "Sun", True)[0] // 30) == prev, lo, hi)
        pos = positions_at(exact + 1e-5)
        row = {"when": _jd_to_ts(exact), "sign": int(pos["Sun"] // 30),
               "asc_sign": ascendant_sign(exact + 1e-5)}
        for b, lon in pos.items():
            row[b + "_sign"] = int(lon // 30)
        sep = abs(pos["Mercury"] - pos["Sun"]) % 360.0
        row["Mercury_from_sun"] = min(sep, 360.0 - sep)
        rows.append(row)
    return pd.DataFrame(rows).set_index("when")


def new_moons(sky):
    """Exact new-moon moments (UT) inside the table."""
    elong = sky["elong"].values
    out = []

    def signed(t):
        m = _calc(t, "Moon", False)[0]
        s = _calc(t, "Sun", False)[0]
        return ((m - s + 180.0) % 360.0) - 180.0

    for i in np.nonzero((elong[:-1] > 300.0) & (elong[1:] < 60.0))[0]:
        lo, hi = _jd(sky.index[i]), _jd(sky.index[i + 1])
        out.append(_jd_to_ts(_bisect(lambda t: signed(t) < 0, lo, hi)))
    return pd.DatetimeIndex(out)


def eclipses(start=SKY_START, end=SKY_END):
    """[(peak timestamp UT, 'solar'|'lunar')] between start and end."""
    jd_end = _jd(pd.Timestamp(end), 0.0)
    out = []
    for kind, fn in (("solar", swe.sol_eclipse_when_glob), ("lunar", swe.lun_eclipse_when)):
        jd = _jd(pd.Timestamp(start), 0.0)
        while True:
            _flag, tret = fn(jd, swe.FLG_SWIEPH, 0, False)
            peak = tret[0]
            if not peak or peak > jd_end:
                break
            out.append((_jd_to_ts(peak), kind))
            jd = peak + 1.0
    return sorted(out)
