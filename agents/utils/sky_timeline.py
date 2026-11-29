"""
sky_timeline.py - dated planetary facts for the Cosmic Macro prompt (appended to FEED 2).

Why this exists: the positions snapshot (ephemeris.generate_cosmic_data_report) gives degrees but no
direction of travel and no dates, so the model worked dates out for itself and got them wrong. On
2026-11-28 it read "Rahu 29 deg Capricorn" as "about to enter Sagittarius" (Rahu moves backward, had
just entered Capricorn, and reaches Sagittarius in May 2028), and dated a Mars-Jupiter conjunction
three weeks after it had already been exact.

This module computes those dates instead. It is FACTS ONLY: positions, direction of motion, and the
exact moments of sign / nakshatra / pada / D10 changes, stations, conjunctions, oppositions,
combustion, lunations and eclipses, recent and upcoming; plus each graha's D9/D10 placement and
dignity, India's Vimshottari dasha periods, and which Section 29 yogas are present and when (the
model used to invent all three). Dignity, the dasha arithmetic and yoga detection come from
agents/cosmic_engine, but only as facts: nothing from its signal ledger (its calls, probabilities,
gate verdicts or yoga modulation factors) is included, so the published report and the engine stay
independent and can be compared on the forward ledger.

Conventions (the same as the existing feed and the engine):
  * Sidereal zodiac, Lahiri ayanamsa.
  * Rahu/Ketu are the TRUE node. The mean node's sign-change dates are listed alongside, because many
    Indian calendars and news reports use the mean node and the two differ by days to weeks.
  * All times are IST (UTC+5:30). UTC dates put roughly one event in four on the wrong Indian day.

Everything here is plain ASCII: on the Windows console a non-ASCII character in print() raises, and
the block is sometimes printed when debugging.
"""

import datetime

import swisseph as swe

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

SIGNS = ("Aries", "Taurus", "Gemini", "Cancer", "Leo", "Virgo",
         "Libra", "Scorpio", "Sagittarius", "Capricorn", "Aquarius", "Pisces")
NAKSHATRAS = ("Ashwini", "Bharani", "Krittika", "Rohini", "Mrigashira", "Ardra",
              "Punarvasu", "Pushya", "Ashlesha", "Magha", "Purva Phalguni", "Uttara Phalguni",
              "Hasta", "Chitra", "Swati", "Vishakha", "Anuradha", "Jyeshtha",
              "Mula", "Purva Ashadha", "Uttara Ashadha", "Shravana", "Dhanishta", "Shatabhisha",
              "Purva Bhadrapada", "Uttara Bhadrapada", "Revati")
NAK_SPAN = 360.0 / 27.0
PADA_SPAN = NAK_SPAN / 4.0

BODIES = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Rahu", "Ketu",
          "Uranus", "Neptune", "Pluto")
_SWE_ID = {
    "Sun": swe.SUN, "Moon": swe.MOON, "Mercury": swe.MERCURY, "Venus": swe.VENUS,
    "Mars": swe.MARS, "Jupiter": swe.JUPITER, "Saturn": swe.SATURN,
    "Rahu": swe.TRUE_NODE, "Ketu": swe.TRUE_NODE,
    "Rahu (mean node)": swe.MEAN_NODE, "Ketu (mean node)": swe.MEAN_NODE,
    "Uranus": swe.URANUS, "Neptune": swe.NEPTUNE, "Pluto": swe.PLUTO,
}
_FLAGS = swe.FLG_SWIEPH | swe.FLG_SIDEREAL | swe.FLG_SPEED

NODES = ("Rahu", "Ketu")
STATION_BODIES = ("Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Uranus", "Neptune", "Pluto")
SLOW_BODIES = ("Jupiter", "Saturn", "Rahu", "Ketu")  # pada/decanate changes are tracked for these
OUTER_BODIES = ("Uranus", "Neptune", "Pluto")
# The nine grahas, for "which bodies share a sign". The outer planets are listed but not counted.
GRAHAS = ("Sun", "Moon", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Rahu", "Ketu")
# Bodies paired for exact conjunctions/oppositions. Ketu is covered through Rahu (a body opposite
# Rahu is conjunct Ketu). The Moon is left out: it meets every body monthly, which is noise at a
# six-month horizon, and its meetings with the Sun are listed as lunations.
PAIR_BODIES = ("Sun", "Mercury", "Venus", "Mars", "Jupiter", "Saturn", "Rahu")
# Same orbs as ephemeris.COMBUSTION_ORBS, so the two blocks of FEED 2 agree on who is combust.
COMBUSTION_ORBS = {"Mercury": 14.0, "Venus": 10.0, "Mars": 17.0, "Jupiter": 11.0, "Saturn": 15.0}

RECENT_DAYS = 30        # past events still listed (recent ingresses and exact contacts stay in force)
UPCOMING_DAYS = 180     # the rulebook's six-month forecasting horizon
CLOSE_ORB = 10.0        # a conjunction/opposition is shown as "in force now" inside this orb
MAJOR_ORB = 3.0         # rulebook section 22: major conjunctions count within 3 degrees
ECLIPSE_LOOKBACK_DAYS = 365
ECLIPSE_LOOKAHEAD_DAYS = 365


# ---------------------------------------------------------------------------
# Primitives
# ---------------------------------------------------------------------------

def _pos(jd, body):
    """Sidereal (Lahiri) longitude and daily speed. Ketu is Rahu + 180."""
    swe.set_sid_mode(swe.SIDM_LAHIRI)
    res = swe.calc_ut(jd, _SWE_ID[body], _FLAGS)[0]
    lon = res[0] + (180.0 if body.startswith("Ketu") else 0.0)
    return lon % 360.0, res[3]


def _jd(dt_utc):
    dt_utc = dt_utc.astimezone(datetime.timezone.utc)
    hour = dt_utc.hour + dt_utc.minute / 60.0 + dt_utc.second / 3600.0
    return swe.julday(dt_utc.year, dt_utc.month, dt_utc.day, hour)


def _ist(jd, weekday=False):
    """Julian day (UT) -> 'YYYY-MM-DD HH:MM IST' (optionally with the weekday)."""
    y, m, d, h = swe.revjul(jd)
    utc = datetime.datetime(y, m, d, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=h)
    t = (utc + datetime.timedelta(seconds=30)).astimezone(IST)  # round to the minute
    if weekday:
        return t.strftime("%Y-%m-%d %a %H:%M IST")
    return t.strftime("%Y-%m-%d %H:%M IST")


def _dm(deg):
    """Degrees within a sign -> "29 deg 38'"."""
    d = int(deg)
    m = int(round((deg - d) * 60))
    if m == 60:
        d, m = d + 1, 0
    return "%d deg %02d'" % (d, m)


def _where(lon):
    return "%s %s" % (SIGNS[int(lon // 30) % 12], _dm(lon % 30))


def _sign(lon):
    return int(lon // 30) % 12


def _nak(lon):
    return int(lon // NAK_SPAN) % 27


def _pada_index(lon):
    """0..107 across the zodiac; nakshatra = index // 4, pada = index % 4 + 1."""
    return int(lon // PADA_SPAN) % 108


def _decanate_index(lon):
    """0..35 across the zodiac; decanate within the sign = index % 3 + 1."""
    return int(lon // 10.0) % 36


def _pada_label(idx, with_d9=False):
    """"Magha pada 1"; with_d9 adds the navamsa sign, which changes at every pada boundary."""
    label = "%s pada %d" % (NAKSHATRAS[idx // 4], idx % 4 + 1)
    return label + (" (D9 %s)" % _d9_of_pada(idx) if with_d9 else "")


def _d9_of_pada(idx):
    """Navamsa sign of a pada. The 108 navamsas cycle the zodiac nine times from 0 Aries, which
    is the rulebook's movable/fixed/dual start rule (Section 25) without special cases."""
    return SIGNS[idx % 12]


def _d10_index(lon):
    """0..119 across the zodiac: dashamsa parts are 3 degrees."""
    return int(lon // 3.0) % 120


def _d10_sign(lon):
    """Dashamsa sign, Section 27: odd signs count from themselves, even signs from the 9th."""
    sign_idx = _sign(lon)
    part = int((lon % 30.0) // 3.0)
    start = sign_idx if sign_idx % 2 == 0 else (sign_idx + 8) % 12
    return SIGNS[(start + part) % 12]


def _bisect(fn, lo, hi, iterations=40):
    """The moment in [lo, hi] where fn changes value (40 halvings of a day is ~0.1 s)."""
    v_lo = fn(lo)
    for _ in range(iterations):
        mid = (lo + hi) / 2.0
        if fn(mid) == v_lo:
            lo = mid
        else:
            hi = mid
    return hi


def _next_change(fn, jd, step, max_days):
    """First moment after jd where fn changes value -> (jd, value_before, value_after) or None."""
    v0 = fn(jd)
    t = jd
    for _ in range(int(max_days / step) + 1):
        t2 = t + step
        v = fn(t2)
        if v != v0:
            exact = _bisect(fn, t, t2)
            return exact, v0, fn(exact)
        t = t2
    return None


def _prev_change(fn, jd, step, max_days):
    """Last moment before jd where fn changed value -> (jd, value_before, value_after) or None."""
    v0 = fn(jd)
    t = jd
    for _ in range(int(max_days / step) + 1):
        t2 = t - step
        v = fn(t2)
        if v != v0:
            exact = _bisect(fn, t2, t)
            return exact, v, v0
        t = t2
    return None


def _changes_in(fn, jd0, jd1, step=1.0):
    """Every moment in [jd0, jd1] where fn changes value -> [(jd, before, after)]."""
    out = []
    t, v = jd0, fn(jd0)
    while t < jd1:
        t2 = min(t + step, jd1)
        v2 = fn(t2)
        if v2 != v:
            exact = _bisect(fn, t, t2)
            out.append((exact, v, v2))
        t, v = t2, v2
    return out


def _step(body):
    return 1.0 / 24.0 if body == "Moon" else 1.0


def _sign_search_days(body):
    """How far to look for the previous/next sign change before giving up."""
    if body == "Moon":
        return 4.0
    if body in OUTER_BODIES:
        return 45 * 365.0   # sidereal Pluto spends ~20+ years in a sign
    if body in ("Saturn",) or body.startswith(("Rahu", "Ketu")):
        return 4 * 365.0
    return 2 * 365.0


def _separation(a, b):
    d = abs(a - b) % 360.0
    return 360.0 - d if d > 180.0 else d


# ---------------------------------------------------------------------------
# Per-body facts
# ---------------------------------------------------------------------------

def _sign_changes_around(body, jd_now, n_next=2):
    fn = lambda t: _sign(_pos(t, body)[0])  # noqa: E731
    step, span = _step(body), _sign_search_days(body)
    prev = _prev_change(fn, jd_now, step, span)
    nxt = []
    t = jd_now
    for _ in range(n_next):
        c = _next_change(fn, t, step, span)
        if not c:
            break
        nxt.append(c)
        t = c[0] + step / 4.0
    return prev, nxt


def _station_text(body, jd_now):
    fn = lambda t: _pos(t, body)[1] >= 0  # noqa: E731
    prev = _prev_change(fn, jd_now, 1.0, 400)
    nxt = _next_change(fn, jd_now, 1.0, 800)
    direct = _pos(jd_now, body)[1] >= 0
    bits = []
    if direct:
        bits.append("direct")
        if prev and jd_now - prev[0] <= 60:
            bits.append("since turning direct %s at %s" % (_ist(prev[0]), _where(_pos(prev[0], body)[0])))
    else:
        bits.append("RETROGRADE")
        if prev:
            bits.append("since %s (station at %s)" % (_ist(prev[0]), _where(_pos(prev[0], body)[0])))
    if nxt:
        lon = _pos(nxt[0], body)[0]
        going = "direct" if nxt[2] else "retrograde"
        days = nxt[0] - jd_now
        txt = "stations %s %s at %s (in %.0f days" % (going, _ist(nxt[0]), _where(lon), days)
        if days <= 60:
            # How much further it travels before turning: this is what says whether a boundary
            # just ahead is reached at all.
            txt += "; only %.2f deg %s from today's position" % (
                _separation(lon, _pos(jd_now, body)[0]), "further on" if direct else "further back")
        bits.append(txt + ")")
    return ", ".join(bits)


def _body_block(body, jd_now):
    lon, spd = _pos(jd_now, body)
    pidx = _pada_index(lon)
    head = "- %s: %s (%s, decanate %d of 3)" % (body, _where(lon), _pada_label(pidx),
                                               _decanate_index(lon) % 3 + 1)
    lines = [head]

    if body in NODES:
        motion = ("moves BACKWARD through the zodiac, always (nodes are permanently retrograde); "
                  "its next sign is the one BEFORE %s" % SIGNS[_sign(lon)])
        if body == "Ketu":
            motion += "; always exactly opposite Rahu"
    elif body in ("Sun", "Moon"):
        motion = "direct (never retrograde)"
    else:
        motion = _station_text(body, jd_now)
    lines.append("    motion: " + motion)

    prev, nxt = _sign_changes_around(body, jd_now, n_next=1 if body == "Moon" else 2)
    if prev:
        entered = "in %s since %s (from %s%s)" % (
            SIGNS[prev[2]], _ist(prev[0]), SIGNS[prev[1]],
            ", entered while retrograde" if body not in NODES and _pos(prev[0], body)[1] < 0 else "")
    else:
        entered = "in %s for longer than the search span" % SIGNS[_sign(lon)]
    lines.append("    sign: " + entered)
    if nxt:
        parts = []
        for c in nxt:
            retro = body not in NODES and body not in ("Sun", "Moon") and _pos(c[0], body)[1] < 0
            parts.append("%s on %s%s" % (SIGNS[c[2]], _ist(c[0]), " (retrograde)" if retro else ""))
        lines.append("    next sign change: " + "; then ".join(parts))

    if body in SLOW_BODIES:
        fp = lambda t: _pada_index(_pos(t, body)[0])  # noqa: E731
        fd = lambda t: _decanate_index(_pos(t, body)[0])  # noqa: E731
        fn = lambda t: _nak(_pos(t, body)[0])  # noqa: E731
        f10 = lambda t: _d10_index(_pos(t, body)[0])  # noqa: E731
        cp = _next_change(fp, jd_now, 1.0, 900)
        cd = _next_change(fd, jd_now, 1.0, 1500)
        cn = _next_change(fn, jd_now, 1.0, 1500)
        c10 = _next_change(f10, jd_now, 1.0, 900)
        bits = []
        if cp:
            bits.append("pada -> %s on %s" % (_pada_label(cp[2], with_d9=True), _ist(cp[0])))
        if cn:
            bits.append("nakshatra -> %s on %s" % (NAKSHATRAS[cn[2]], _ist(cn[0])))
        if cd:
            bits.append("decanate -> %d on %s" % (cd[2] % 3 + 1, _ist(cd[0])))
        if c10:
            bits.append("D10 -> %s on %s" % (_d10_sign(_pos(c10[0] + 1e-4, body)[0]), _ist(c10[0])))
        if bits:
            lines.append("    next: " + "; ".join(bits))
    elif body not in OUTER_BODIES:
        fn = lambda t: _nak(_pos(t, body)[0])  # noqa: E731
        cn = _next_change(fn, jd_now, _step(body), 60)
        if cn:
            lines.append("    next nakshatra: %s on %s" % (NAKSHATRAS[cn[2]], _ist(cn[0])))

    if body in NODES:
        mean = body + " (mean node)"
        mlon = _pos(jd_now, mean)[0]
        mprev, mnext = _sign_changes_around(mean, jd_now, n_next=2)
        txt = "    mean node (used by many Indian calendars): %s" % _where(mlon)
        if mprev:
            txt += ", in %s since %s" % (SIGNS[mprev[2]], _ist(mprev[0]))
        if mnext:
            txt += ", next: " + "; then ".join("%s on %s" % (SIGNS[c[2]], _ist(c[0])) for c in mnext)
        lines.append(txt)
    return lines


# ---------------------------------------------------------------------------
# Events between bodies
# ---------------------------------------------------------------------------

def _pair_label(a, b, target):
    if b == "Rahu":
        if target == 0.0:
            return "%s conjunct Rahu (opposite Ketu)" % a
        return "%s conjunct Ketu (opposite Rahu)" % a
    return "%s-%s %s" % (a, b, "conjunction" if target == 0.0 else "opposition")


def _pair_gap(a, b, target):
    """Signed distance from exact aspect, in (-180, 180]."""
    def g(t):
        d = (_pos(t, a)[0] - _pos(t, b)[0] - target) % 360.0
        return d - 360.0 if d > 180.0 else d
    return g


def _pair_events(jd0, jd1):
    """Exact conjunctions and oppositions among PAIR_BODIES in [jd0, jd1]."""
    days = int(jd1 - jd0) + 2
    grid = [jd0 + k for k in range(days)]
    lons = {b: [_pos(t, b)[0] for t in grid] for b in PAIR_BODIES}
    out = []
    for i, a in enumerate(PAIR_BODIES):
        for b in PAIR_BODIES[i + 1:]:
            for target in (0.0, 180.0):
                def gap_at(k, a=a, b=b, target=target):
                    d = (lons[a][k] - lons[b][k] - target) % 360.0
                    return d - 360.0 if d > 180.0 else d
                g = _pair_gap(a, b, target)
                prev = gap_at(0)
                for k in range(1, days):
                    cur = gap_at(k)
                    # A sign flip near zero is a contact; one near +/-180 is just the wrap.
                    if abs(prev) < 30.0 and abs(cur) < 30.0 and (prev < 0.0) != (cur < 0.0):
                        exact = _bisect(lambda t: g(t) < 0.0, grid[k - 1], grid[k])
                        if jd0 <= exact <= jd1:
                            out.append({"jd": exact, "a": a, "b": b, "target": target,
                                        "lon": _pos(exact, a)[0],
                                        "text": "%s exact at %s" % (_pair_label(a, b, target),
                                                                    _where(_pos(exact, a)[0]))})
                    prev = cur
    return out


def _orb_window(a, b, target, jd_exact, orb=MAJOR_ORB, max_days=400):
    """The stretch around an exact contact during which the pair stays within `orb`."""
    g = _pair_gap(a, b, target)
    inside = lambda t: abs(g(t)) <= orb  # noqa: E731
    start = _prev_change(inside, jd_exact, 0.25, max_days)
    end = _next_change(inside, jd_exact, 0.25, max_days)
    return (start[0] if start else None), (end[0] if end else None)


def _close_pairs(jd_now, pair_events):
    """Conjunctions/oppositions within CLOSE_ORB right now, applying or separating."""
    lines = []
    for i, a in enumerate(PAIR_BODIES):
        for b in PAIR_BODIES[i + 1:]:
            for target in (0.0, 180.0):
                g = _pair_gap(a, b, target)
                gap = abs(g(jd_now))
                if gap > CLOSE_ORB:
                    continue
                applying = abs(g(jd_now + 0.05)) < gap
                mine = [e for e in pair_events if (e["a"], e["b"], e["target"]) == (a, b, target)]
                ref = None
                if applying:
                    future = [e for e in mine if e["jd"] >= jd_now]
                    ref = min(future, key=lambda e: e["jd"]) if future else None
                else:
                    past = [e for e in mine if e["jd"] <= jd_now]
                    ref = max(past, key=lambda e: e["jd"]) if past else None
                txt = "- %s: %.1f deg from exact, %s" % (_pair_label(a, b, target), gap,
                                                         "APPLYING (getting closer)" if applying
                                                         else "SEPARATING (moving apart)")
                if ref:
                    txt += "; %s exact %s at %s" % ("next" if applying else "last", _ist(ref["jd"]),
                                                    _where(ref["lon"]))
                    s, e = _orb_window(a, b, target, ref["jd"])
                    if s and e:
                        txt += "; within %d deg from %s to %s" % (MAJOR_ORB, _ist(s)[:10], _ist(e)[:10])
                elif applying:
                    txt += "; no exact contact in the next 12 months (one of them turns back first)"
                lines.append(txt)
    return lines


def _combustion_events(jd0, jd1):
    out = []
    for body, orb in COMBUSTION_ORBS.items():
        fn = lambda t, b=body, o=orb: _separation(_pos(t, b)[0], _pos(t, "Sun")[0]) <= o  # noqa: E731
        for jd, _before, after in _changes_in(fn, jd0, jd1):
            out.append({"jd": jd, "text": "%s %s combustion (within %d deg of the Sun)" % (
                body, "enters" if after else "leaves", orb)})
    return out


def _combust_now(jd_now):
    lines = []
    sun = _pos(jd_now, "Sun")[0]
    for body, orb in COMBUSTION_ORBS.items():
        sep = _separation(_pos(jd_now, body)[0], sun)
        if sep > orb:
            continue
        fn = lambda t, b=body, o=orb: _separation(_pos(t, b)[0], _pos(t, "Sun")[0]) <= o  # noqa: E731
        start = _prev_change(fn, jd_now, 1.0, 200)
        end = _next_change(fn, jd_now, 1.0, 200)
        lines.append("- %s combust: %.1f deg from the Sun (orb %d), since %s, until %s" % (
            body, sep, orb, _ist(start[0]) if start else "?", _ist(end[0]) if end else "?"))
    return lines


def _lunations(jd0, jd1):
    def elong(t):
        return (_pos(t, "Moon")[0] - _pos(t, "Sun")[0]) % 360.0
    out = []
    t, prev = jd0, elong(jd0)
    while t < jd1:
        t2 = min(t + 0.5, jd1)
        cur = elong(t2)
        kind = None
        if cur < prev:
            kind, fn = "Amavasya / new moon", (lambda x: elong(x) > 180.0)
        elif prev < 180.0 <= cur:
            kind, fn = "Purnima / full moon", (lambda x: elong(x) < 180.0)
        if kind:
            exact = _bisect(fn, t, t2)
            lon = _pos(exact, "Moon")[0]
            out.append({"jd": exact, "text": "%s, Moon in %s (%s)" % (
                kind, SIGNS[_sign(lon)], NAKSHATRAS[_nak(lon)])})
        t, prev = t2, cur
    return out


def _single_body_events(jd0, jd1):
    """Sign changes, stations and slow-body pada changes in [jd0, jd1]."""
    out = []
    sign_events = {}  # body -> [event], so a pada change at the same moment folds into it
    for body in BODIES:
        if body in ("Moon", "Ketu"):
            continue  # Moon: every ~2.3 days. Ketu: always the same moment as Rahu (noted there).
        fn = lambda t, b=body: _sign(_pos(t, b)[0])  # noqa: E731
        for jd, before, after in _changes_in(fn, jd0, jd1):
            if body == "Rahu":
                text = "Rahu enters %s from %s (true node; Ketu enters %s)" % (
                    SIGNS[after], SIGNS[before], SIGNS[(after + 6) % 12])
            else:
                retro = body != "Sun" and _pos(jd, body)[1] < 0
                text = "%s enters %s from %s%s" % (body, SIGNS[after], SIGNS[before],
                                                   " (retrograde)" if retro else "")
            ev = {"jd": jd, "text": text}
            out.append(ev)
            sign_events.setdefault(body, []).append(ev)
    fn = lambda t: _sign(_pos(t, "Rahu (mean node)")[0])  # noqa: E731
    for jd, before, after in _changes_in(fn, jd0, jd1):
        out.append({"jd": jd, "text": "Rahu (MEAN node) enters %s from %s (the date most calendars "
                                      "and news use; same event as the true-node entry)" % (
                                          SIGNS[after], SIGNS[before])})
    for body in STATION_BODIES:
        fn = lambda t, b=body: _pos(t, b)[1] >= 0  # noqa: E731
        for jd, _before, after in _changes_in(fn, jd0, jd1):
            out.append({"jd": jd, "text": "%s stations %s at %s" % (
                body, "direct" if after else "retrograde", _where(_pos(jd, body)[0]))})
    for body in ("Jupiter", "Saturn", "Rahu"):
        fn = lambda t, b=body: _pada_index(_pos(t, b)[0])  # noqa: E731
        for jd, before, after in _changes_in(fn, jd0, jd1):
            def label(b_idx, a_idx):
                return (_pada_label(a_idx, with_d9=True)
                        + (" (new nakshatra)" if b_idx // 4 != a_idx // 4 else ""))
            text = "%s enters %s" % (body, label(before, after))
            if body == "Rahu":
                # 180 deg is exactly 54 padas, so Ketu always changes pada at the same moment.
                text += "; Ketu enters %s" % label((before + 54) % 108, (after + 54) % 108)
            same = [e for e in sign_events.get(body, []) if abs(e["jd"] - jd) < 1e-3]
            if same:
                same[0]["text"] += "; into " + text.split(" enters ", 1)[1]
            else:
                ev = {"jd": jd, "text": text}
                out.append(ev)
                sign_events.setdefault(body, []).append(ev)
        # D10 changes every 3 degrees. Every sign boundary is also a D10 boundary, so those fold
        # into the sign-change line instead of getting their own.
        f10 = lambda t, b=body: _d10_index(_pos(t, b)[0])  # noqa: E731
        for jd, _before, _after in _changes_in(f10, jd0, jd1):
            lon = _pos(jd + 1e-4, body)[0]
            text = "D10 %s" % _d10_sign(lon)
            if body == "Rahu":
                # 180 deg is exactly 60 dashamsa parts, so Ketu's D10 changes at the same moment.
                text += ", Ketu D10 %s" % _d10_sign((lon + 180.0) % 360.0)
            same = [e for e in sign_events.get(body, []) if abs(e["jd"] - jd) < 1e-3]
            if same:
                same[0]["text"] += "; " + text
            else:
                out.append({"jd": jd, "text": "%s enters %s" % (body, text)})
    return out


def _divisional_lines(jd_now):
    """D1/D9/D10 sign and dignity for each graha, plus who shares a D9 sign."""
    from agents.cosmic_engine.chart import dignity  # same dignity tables as the engine
    from agents.cosmic_engine.kb.dignity import SIGN_LORD

    lines, d9_groups = [], {}
    for body in GRAHAS:
        lon = _pos(jd_now, body)[0]
        d1, d9, d10 = SIGNS[_sign(lon)], _d9_of_pada(_pada_index(lon)), _d10_sign(lon)
        d9_groups.setdefault(SIGNS.index(d9), []).append(body)
        lines.append("- %s: D1 %s (%s) | D9 %s (lord %s; %s)%s | D10 %s (lord %s; %s)" % (
            body, d1, dignity(body, d1, lon % 30.0), d9, SIGN_LORD[d9], dignity(body, d9),
            " | VARGOTTAMA (same sign in D1 and D9)" if d9 == d1 else "",
            d10, SIGN_LORD[d10], dignity(body, d10)))
    shared = ["%s: %s" % (SIGNS[i], ", ".join(g)) for i, g in sorted(d9_groups.items()) if len(g) >= 2]
    lines.append("- Sharing a D9 sign: " + ("; ".join(shared) if shared else "none"))
    lines.append("- Node dignity follows one convention (Rahu exalted in Taurus, debilitated in "
                 "Scorpio; Ketu the reverse). Schools differ on this.")
    lines.append("- D9 changes at every pada change and D10 every 3 deg; the slow planets' next "
                 "changes are in section A and section G.")
    return lines


def _jd_to_dt(jd):
    y, m, d, h = swe.revjul(jd)
    return datetime.datetime(y, m, d, tzinfo=datetime.timezone.utc) + datetime.timedelta(hours=h)


YOGA_GRID_STEP = 0.25  # days; the Moon moves ~3 deg in 6 hours, so no Moon-driven state is skipped
YOGA_LIST_MAX = 6      # windows listed per yoga before summarising the rest


def _yoga_lines(jd_now):
    """
    Which Section 29 yogas are present now and in which windows over the next UPCOMING_DAYS.

    Presence only. The engine's numeric modulation factors are deliberately left out: the rulebook
    states modulation in words, the numbers are the engine's own bridge (kb/yogas.py says so), and
    the model applies Section 29 itself.
    """
    from agents.cosmic_engine.chart import cast
    from agents.cosmic_engine.kb.dasha import INDIA_NATAL
    from agents.cosmic_engine.kb.yogas import YOGA_DEFINITIONS
    from agents.cosmic_engine.yogas import detect

    cache = {}

    def states(jd):
        key = round(jd, 7)
        if key not in cache:
            cache[key] = {y["name"]: y for y in detect(cast(_jd_to_dt(jd)))}
        return cache[key]

    def span(a, b):
        sa, sb = _ist(a)[:10], _ist(b)[:10]
        return sa if sa == sb else "%s to %s" % (sa, sb[5:] if sa[:4] == sb[:4] else sb)

    lagna = INDIA_NATAL["lagna"]
    grid = [jd_now + k * YOGA_GRID_STEP for k in range(int(UPCOMING_DAYS / YOGA_GRID_STEP) + 1)]
    flags = {name: [name in states(t) for t in grid] for name in YOGA_DEFINITIONS}

    lines = [
        "- This section covers the current sky: today's transits and the next six months. Yogas "
        "in an Aries ingress, eclipse or lunation chart are not computed here; do not assert them.",
        "- Lakshmi, Daridra and Vipreet Raja are defined by house lords, counted from India's %s "
        "lagna (independence chart): apply them to India predictions only." % lagna,
        "- Yogas that involve the Moon switch on and off every few days as it changes sign; the "
        "windows below say exactly when.",
        "- Readings used where Section 29 is ambiguous: Daridra counts if ANY one of its three "
        "conditions holds; Graha Malika = 4 or more consecutive signs occupied by the seven "
        "traditional planets; Chandra-Mangal conjunction = within 8 deg; Adhi needs benefics in "
        "all three of the 6th, 7th and 8th from the Moon; Kala Sarpa = all seven traditional "
        "planets in the arc from Rahu forward to Ketu.",
    ]
    for name, meta in YOGA_DEFINITIONS.items():
        f = flags[name]
        fn = lambda t, n=name: n in states(t)  # noqa: E731

        # Windows over the grid, each boundary refined to a few seconds.
        windows, k = [], 0
        while k < len(grid):
            if not f[k]:
                k += 1
                continue
            j = k
            while j + 1 < len(grid) and f[j + 1]:
                j += 1
            start = (_bisect(fn, grid[k - 1], grid[k], iterations=14) if k > 0 else None)
            end = (_bisect(fn, grid[j], grid[j + 1], iterations=14) if j + 1 < len(grid) else None)
            windows.append([start, end])
            k = j + 1

        basis = "" if name not in ("Lakshmi", "Daridra", "Vipreet Raja") else (
            " [house lords from %s lagna]" % lagna)
        head = "- %s (%s)%s: " % (name, meta["definition"], basis)
        if f[0]:
            cur = windows.pop(0)
            since = _prev_change(fn, jd_now, YOGA_GRID_STEP, 400)
            until = cur[1] or (lambda c: c[0] if c else None)(
                _next_change(fn, grid[-1], 1.0, 730))
            head += "ACTIVE now (%s), since %s, until %s." % (
                states(jd_now)[name]["evidence"], _ist(since[0]) if since else "over a year ago",
                _ist(until) if until else "beyond two years")
        else:
            head += "not active now."
        if windows:
            shown = [span(s, e if e else grid[-1]) + ("" if e else " (continues)")
                     for s, e in windows[:YOGA_LIST_MAX]]
            more = len(windows) - YOGA_LIST_MAX
            tail = ("; and %d more time%s" % (more, "" if more == 1 else "s")) if more > 0 else ""
            head += " Next %d days: %s%s." % (UPCOMING_DAYS, "; ".join(shown), tail)
        else:
            head += " Does not form%s in the next %d days." % (" again" if f[0] else "",
                                                              UPCOMING_DAYS)
        lines.append(head)
    return lines


MARGASHIRSHA_SUN_SIGN = 7   # Scorpio: the amanta month that begins with the Sun there is Margashirsha
ROHINI = 3                  # nakshatra index
PURVA_ASHADHA = 19          # nakshatra index
CLOUD_DELIVERY_DAYS = 195   # Section 11A: rain is "delivered" 195 days after conception


def _rule_fact_lines(jd_now):
    """
    Facts that particular rulebook sections need and nothing else lists: the Section 4 Samvatsar
    cabinet (Jyotish weekdays), the Section 11A conception-of-clouds window and the Section 11D
    Rohini Niwas count. Arithmetic only; the effects stay in the rulebook.
    """
    from agents.cosmic_engine import samvatsar as SV
    from agents.cosmic_engine.events import sun_ingress_moments

    lines = []

    # Section 4: the cabinet for the running samvatsar year, plus the next one if it starts soon.
    year = SV.samvatsar_year_for(_jd_to_dt(jd_now))
    years = [year]
    nxt = SV.chaitra_shukla_pratipada(year + 1)
    if nxt is not None and nxt - jd_now <= UPCOMING_DAYS:
        years.append(year + 1)
    for y in years:
        cab = SV.cabinet(y)
        if not cab.get("pratipada"):
            lines.append("- Samvatsar cabinet %d: not determinable" % y)
            continue
        lines.append("- Samvatsar cabinet (Section 4) for the year from Chaitra Shukla Pratipada %s "
                     "to %s; Jyotish weekdays at New Delhi sunrise:" % (cab["pratipada"],
                                                                         cab["window_end"]))
        for p in cab["portfolios"].values():
            if p.get("lord"):
                what = p["determined_by"].replace("enters ardra", "enters Ardra nakshatra")
                lines.append("    %s: %s, %s (%s) -> %s" % (p["portfolio"], what, p["moment"],
                                                          p["weekday"], p["lord"]))
            else:
                lines.append("    %s: not determinable" % p["portfolio"])

    # Section 11A: the Moon in Purva Ashadha during Margashirsha Shukla Paksha.
    lunations = _lunations(jd_now - 330, jd_now + UPCOMING_DAYS)
    starts = [x["jd"] for x in lunations if x["text"].startswith("Amavasya")
              and _sign(_pos(x["jd"], "Sun")[0]) == MARGASHIRSHA_SUN_SIGN]
    if starts:
        start = starts[-1]
        ends = [x["jd"] for x in lunations if x["text"].startswith("Purnima") and x["jd"] > start]
        end = ends[0] if ends else start + 15.0
        fn = lambda t: _nak(_pos(t, "Moon")[0]) == PURVA_ASHADHA  # noqa: E731
        inside = []
        t_in = start if fn(start) else None
        for jd, _before, after in _changes_in(fn, start, end, step=1.0 / 24.0):
            if after:
                t_in = jd
            elif t_in is not None:
                inside.append((t_in, jd))
                t_in = None
        if t_in is not None:
            inside.append((t_in, end))
        lines.append("- Margashirsha Shukla Paksha (Section 11A): %s to %s" % (_ist(start), _ist(end)))
        if inside:
            for a, b in inside:
                lines.append("    Moon in Purva Ashadha (conception of clouds): %s to %s; %d days "
                             "later (Section 11A delivery): %s" % (
                                 _ist(a), _ist(b), CLOUD_DELIVERY_DAYS,
                                 _ist(a + CLOUD_DELIVERY_DAYS)[:10]))
        else:
            lines.append("    The Moon does not pass through Purva Ashadha in this fortnight")

    # Section 11D: the Moon's nakshatra at the Sun's entry into Aries, counted from Rohini.
    seen = set()
    for lo, hi in ((jd_now - 365, jd_now), (jd_now, jd_now + 365)):
        moments = sun_ingress_moments(lo, hi, ["Aries"])
        for jd in moments.values():
            if round(jd, 3) in seen:
                continue
            seen.add(round(jd, 3))
            nak = _nak(_pos(jd, "Moon")[0])
            count27 = (nak - ROHINI) % 27 + 1
            passes_abhijit = nak > 20 or nak < ROHINI
            count = "%d" % count27 if not passes_abhijit else "%d (%d if Abhijit is counted)" % (
                count27, count27 + 1)
            lines.append("- Sun enters Aries %s%s: Moon in %s; count from Rohini (Rohini = 1) for "
                         "Rohini Niwas (Section 11D): %s" % (_ist(jd, weekday=True),
                                                             _jyotish_weekday_note(jd),
                                                             NAKSHATRAS[nak], count))
    return lines


def _dasha_lines(jd_now):
    """India's running Vimshottari periods and the ones ahead, with exact dates."""
    from agents.cosmic_engine import dasha as D  # the engine's Section 28 arithmetic

    def day(jd):
        # The engine's own date strings, so the feed and the engine state never disagree by a
        # day. Boundaries land near 19:00 UTC; the year-length convention makes them good to
        # about a day anyway, which the chart line says.
        return D._jd_to_iso(jd)

    def periods(parent):
        years = (parent["end_jd"] - parent["start_jd"]) / D.YEAR_DAYS
        return D._periods_from(parent["start_jd"], parent["lord"], years, D.TOTAL_CYCLE_YEARS)

    def active(items):
        return next(i for i, p in enumerate(items) if p["start_jd"] <= jd_now < p["end_jd"])

    chain = D.mahadashas()
    mi = active(chain)
    md = chain[mi]
    ads = periods(md)
    ai = active(ads)
    ad = ads[ai]
    pds = periods(ad)
    pi = active(pds)
    pd = pds[pi]

    natal_lon, source = D.natal_moon_longitude()
    how = ("computed with Lahiri for that moment" if source == "computed" else
           "pinned to reproduce the original (pre-2026-11-29) Section 28 table; calibration mode "
           "'%s'" % source)
    lines = ["- Chart: India independence, 15 Aug 1947 00:00 IST, New Delhi; natal Moon %s (%s), "
             "%s. Section 28's tables round these to the month; use these dates (each good to "
             "about a day)." % (_where(natal_lon), NAKSHATRAS[_nak(natal_lon)], how)]
    lines.append("- Mahadasha: %s, %s to %s (%d days left)" % (
        md["lord"], day(md["start_jd"]), day(md["end_jd"]), md["end_jd"] - jd_now))
    lines.append("- Antardasha: %s-%s, %s to %s (%d days left)" % (
        md["lord"], ad["lord"], day(ad["start_jd"]), day(ad["end_jd"]), ad["end_jd"] - jd_now))
    lines.append("- Pratyantardasha: %s-%s-%s, %s to %s (%d days left)" % (
        md["lord"], ad["lord"], pd["lord"], day(pd["start_jd"]), day(pd["end_jd"]),
        pd["end_jd"] - jd_now))

    ahead = [(ad, p) for p in pds[pi + 1:]]
    if ai + 1 < len(ads):
        ahead += [(ads[ai + 1], p) for p in periods(ads[ai + 1])]
    ahead = [(a, p) for a, p in ahead if p["start_jd"] <= jd_now + UPCOMING_DAYS]
    if ahead:
        lines.append("- Pratyantardashas starting in the next %d days: " % UPCOMING_DAYS + "; ".join(
            "%s-%s-%s from %s" % (md["lord"], a["lord"], p["lord"], day(p["start_jd"]))
            for a, p in ahead))
    lines.append("- Antardashas of the %s mahadasha: " % md["lord"] + "; ".join(
        "%s-%s %s to %s%s" % (md["lord"], a["lord"], day(a["start_jd"]), day(a["end_jd"]),
                              " (CURRENT)" if a is ad else "") for a in ads))
    if mi + 1 < len(chain):
        nxt = chain[mi + 1]
        lines.append("- Next mahadasha: %s, %s to %s" % (nxt["lord"], day(nxt["start_jd"]),
                                                         day(nxt["end_jd"])))
    return lines


def _eclipse_lines(jd_now):
    try:
        from agents.cosmic_engine.events import eclipses  # pure astronomy; no engine signals
    except Exception as exc:  # pragma: no cover - only if the engine package fails to import
        return ["- eclipse data unavailable (%s)" % type(exc).__name__]
    lines = []
    found = eclipses(jd_now - ECLIPSE_LOOKBACK_DAYS, jd_now + ECLIPSE_LOOKAHEAD_DAYS)
    for e in sorted(found, key=lambda x: x["jd"]):
        when = "%.0f days ago" % (jd_now - e["jd"]) if e["jd"] < jd_now else "in %.0f days" % (
            e["jd"] - jd_now)
        low, high = e.get("effect_months_kb_bracket") or ((6, 12) if e["kind"] == "solar" else (1, 3))
        if e.get("visible_locally") and e.get("duration_hours"):
            hours = e["duration_hours"]
            vis = "visible from New Delhi, %.1f h there" % hours
            if e["kind"] == "lunar":
                # Section 5: about a month per hour; Section 24 caps it to its range.
                months = min(max(hours, low), high)
                vis += ("; effect about %.1f months by Section 5's month-per-hour rule, %.1f within "
                        "Section 24's %g-%g month range" % (hours, months, low, high))
            else:
                vis += "; effect within Section 24's %g-%g month range (longer eclipses toward %g)" % (
                    low, high, high)
        else:
            vis = ("not visible from New Delhi, so no local duration; effect within Section 24's "
                   "%g-%g month range" % (low, high))
        lines.append("- %s%s (%s): %s %s eclipse in %s (%s), %s-nodal, %s" % (
            _ist(e["jd"], weekday=True), _jyotish_weekday_note(e["jd"]), when, e["eclipse_type"],
            e["kind"], e["sign"], e["nakshatra"], e["node"], vis))
    return lines


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

def _jyotish_weekday_note(jd):
    """' [before sunrise: Jyotish weekday Sunday]' when the Jyotish day differs from the civil one."""
    try:
        from agents.cosmic_engine.samvatsar import vedic_weekday
        _idx, name, _lord, shifted = vedic_weekday(jd)
    except Exception:
        return ""
    return " [before sunrise: Jyotish weekday %s]" % name if shifted else ""


def _event_line(e, jd_now):
    delta = e["jd"] - jd_now
    rel = ("%dd ago" % round(-delta)) if delta < 0 else ("in %dd" % round(delta))
    return "- %s%s (%s): %s" % (_ist(e["jd"], weekday=True), _jyotish_weekday_note(e["jd"]), rel,
                                e["text"])


def generate_sky_timeline(now_utc=None):
    """
    The dated sky block for FEED 2, as plain text. Facts only; see the module docstring.

    `now_utc` is for tests and replays; production passes nothing and gets the current moment.
    """
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc)
    jd_now = _jd(now_utc)
    jd_recent, jd_ahead = jd_now - RECENT_DAYS, jd_now + UPCOMING_DAYS

    pair_ev = _pair_events(jd_now - 120, jd_now + 365)
    events = (_single_body_events(jd_recent, jd_ahead)
              + [e for e in pair_ev if jd_recent <= e["jd"] <= jd_ahead]
              + _combustion_events(jd_recent, jd_ahead)
              + _lunations(jd_recent, jd_ahead))
    events.sort(key=lambda e: e["jd"])

    out = []
    out.append("DATED SKY TIMELINE (computed with Swiss Ephemeris; sidereal, Lahiri ayanamsa; "
               "all times IST = UTC+5:30)")
    out.append("Generated: %s" % _ist(jd_now, weekday=True))
    out.append("How to use this block:")
    out.append("- Every date you give for a sign change, nakshatra or pada change, station, "
               "conjunction, opposition, combustion, lunation or eclipse must come from this "
               "block, or follow from a listed date by a rule in the rulebook (e.g. Mercury's "
               "shadow period is a week either side of its stations). If a date is neither, say "
               "it was not calculated; do not estimate it.")
    out.append("- Weekdays are calendar (midnight-to-midnight) weekdays. Jyotish counts the day "
               "from sunrise: an event before sunrise in New Delhi shows its Jyotish weekday in "
               "brackets. Section K's Samvatsar cabinet already uses Jyotish weekdays.")
    out.append("- Do not work out the next sign from the degree. Rahu and Ketu move BACKWARD "
               "through the zodiac, and a planet near a station turns around before it reaches "
               "the boundary ahead. Each body's next sign change is stated below.")
    out.append("- Rahu/Ketu are the true node. Many Indian calendars and news reports use the "
               "mean node, whose sign changes fall days to weeks apart from the true node's. "
               "Both dates are listed; they are one event, not two.")
    out.append("- Other ayanamsas (KP, Raman) move boundary crossings by days. Use these dates.")
    out.append("- D9/D10 placements (section H), India's dasha periods (section I), which yogas "
               "are present (section J) and the rule-specific facts in section K (Samvatsar "
               "cabinet, rain and crop dates) are computed here too. Use them as given; do not "
               "recompute them.")
    out.append("- This block holds computed facts only. It makes no predictions.")
    out.append("")

    out.append("A. EACH BODY: POSITION, MOTION, SIGN TIMELINE")
    for body in BODIES:
        out.extend(_body_block(body, jd_now))
    out.append("")

    out.append("B. BODIES SHARING A SIGN NOW (grahas only)")
    by_sign = {}
    for body in GRAHAS:
        by_sign.setdefault(_sign(_pos(jd_now, body)[0]), []).append(body)
    for idx in sorted(by_sign):
        group = by_sign[idx]
        if len(group) >= 2:
            out.append("- %s: %s%s" % (SIGNS[idx], ", ".join(group),
                                       " (3 or more: a stellium)" if len(group) >= 3 else ""))
    out.append("")

    out.append("C. CONJUNCTIONS AND OPPOSITIONS IN FORCE NOW (within %d deg)" % CLOSE_ORB)
    close = _close_pairs(jd_now, pair_ev)
    out.extend(close or ["- none"])
    out.append("")

    out.append("D. COMBUSTION NOW")
    out.extend(_combust_now(jd_now) or ["- no planet is combust"])
    out.append("")

    out.append("E. ECLIPSES (past 12 months and next 12 months)")
    out.extend(_eclipse_lines(jd_now) or ["- none"])
    out.append("")

    out.append("F. RECENT EVENTS (last %d days; still relevant)" % RECENT_DAYS)
    recent = [e for e in events if e["jd"] < jd_now]
    out.extend([_event_line(e, jd_now) for e in recent] or ["- none"])
    out.append("")

    out.append("G. UPCOMING EVENTS (next %d days). Moon sign changes and fast-planet nakshatra "
               "changes are left out; Moon's next sign is in section A." % UPCOMING_DAYS)
    upcoming = [e for e in events if e["jd"] >= jd_now]
    out.extend([_event_line(e, jd_now) for e in upcoming] or ["- none"])
    out.append("")

    # The last two sections borrow the engine's dignity tables and dasha arithmetic, which are
    # facts in the same sense as positions. A failure there must not cost the dates above.
    for title, build in (
            ("H. DIVISIONAL CHARTS NOW: D9 navamsa and D10 dashamsa (Sections 25 and 27 rules)",
             lambda: _divisional_lines(jd_now)),
            ("I. INDIA VIMSHOTTARI DASHA (Section 28)", lambda: _dasha_lines(jd_now)),
            ("J. MUNDANE YOGAS (Section 29): which configurations are present, and when. "
             "Presence only; their effects are in Section 29.", lambda: _yoga_lines(jd_now)),
            ("K. RULE-SPECIFIC FACTS (Sections 4 and 11): computed moments only; the rules' "
             "meanings are in the rulebook.", lambda: _rule_fact_lines(jd_now))):
        out.append(title)
        try:
            out.extend(build())
        except Exception as exc:
            out.append("- unavailable (%s); work it out from the rulebook" % type(exc).__name__)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


if __name__ == "__main__":
    print(generate_sky_timeline())
