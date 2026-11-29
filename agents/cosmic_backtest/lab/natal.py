"""
natal.py - India's 1947 chart and its Ashtakavarga.

Chart: 15 Aug 1947 00:00 IST, New Delhi, Lahiri - the chart the rulebook's dasha section uses.
It casts to the standard figure: Taurus ascendant; Sun, Moon, Mercury, Venus and Saturn in Cancer;
Mars in Gemini; Jupiter in Libra; Rahu in Taurus. The Moon is pinned to the rulebook's calibrated
longitude (agents/cosmic_engine/kb/dasha.py) so the natal nakshatra is the same one the engine
uses (Pushya).

Ashtakavarga: the Parashari bhinnashtakavarga tables (BPHS). For each of the seven planets, each
contributor (the seven planets plus the ascendant) gives one bindu to the signs at the listed
house distances from itself. The tables are checked against their classical totals (Sun 48,
Moon 49, Mars 39, Mercury 54, Jupiter 56, Venus 52, Saturn 39; 337 in all), so a transcription
slip cannot pass silently.
"""

import swisseph as swe

from agents.cosmic_backtest.lab.sky import ascendant_sign, positions_at

INDIA_JD = swe.julday(1947, 8, 14, 18.5)  # 15 Aug 1947 00:00 IST
INDIA_MOON_LON = 94.3857                   # rulebook-calibrated (kb/dasha.py)

PLANETS7 = ("Sun", "Moon", "Mars", "Mercury", "Jupiter", "Venus", "Saturn")

# BAV[planet][contributor] = houses (counted from the contributor, 1 = its own sign) that receive
# a bindu in `planet`'s bhinnashtakavarga.
BAV = {
    "Sun": {
        "Sun": (1, 2, 4, 7, 8, 9, 10, 11), "Moon": (3, 6, 10, 11),
        "Mars": (1, 2, 4, 7, 8, 9, 10, 11), "Mercury": (3, 5, 6, 9, 10, 11, 12),
        "Jupiter": (5, 6, 9, 11), "Venus": (6, 7, 12), "Saturn": (1, 2, 4, 7, 8, 9, 10, 11),
        "Asc": (3, 4, 6, 10, 11, 12)},
    "Moon": {
        "Sun": (3, 6, 7, 8, 10, 11), "Moon": (1, 3, 6, 7, 10, 11), "Mars": (2, 3, 5, 6, 9, 10, 11),
        "Mercury": (1, 3, 4, 5, 7, 8, 10, 11), "Jupiter": (1, 4, 7, 8, 10, 11, 12),
        "Venus": (3, 4, 5, 7, 9, 10, 11), "Saturn": (3, 5, 6, 11), "Asc": (3, 6, 10, 11)},
    "Mars": {
        "Sun": (3, 5, 6, 10, 11), "Moon": (3, 6, 11), "Mars": (1, 2, 4, 7, 8, 10, 11),
        "Mercury": (3, 5, 6, 11), "Jupiter": (6, 10, 11, 12), "Venus": (6, 8, 11, 12),
        "Saturn": (1, 4, 7, 8, 9, 10, 11), "Asc": (1, 3, 6, 10, 11)},
    "Mercury": {
        "Sun": (5, 6, 9, 11, 12), "Moon": (2, 4, 6, 8, 10, 11), "Mars": (1, 2, 4, 7, 8, 9, 10, 11),
        "Mercury": (1, 3, 5, 6, 9, 10, 11, 12), "Jupiter": (6, 8, 11, 12),
        "Venus": (1, 2, 3, 4, 5, 8, 9, 11), "Saturn": (1, 2, 4, 7, 8, 9, 10, 11),
        "Asc": (1, 2, 4, 6, 8, 10, 11)},
    "Jupiter": {
        "Sun": (1, 2, 3, 4, 7, 8, 9, 10, 11), "Moon": (2, 5, 7, 9, 11),
        "Mars": (1, 2, 4, 7, 8, 10, 11), "Mercury": (1, 2, 4, 5, 6, 9, 10, 11),
        "Jupiter": (1, 2, 3, 4, 7, 8, 10, 11), "Venus": (2, 5, 6, 9, 10, 11),
        "Saturn": (3, 5, 6, 12), "Asc": (1, 2, 4, 5, 6, 7, 9, 10, 11)},
    "Venus": {
        "Sun": (8, 11, 12), "Moon": (1, 2, 3, 4, 5, 8, 9, 11, 12), "Mars": (3, 5, 6, 9, 11, 12),
        "Mercury": (3, 5, 6, 9, 11), "Jupiter": (5, 8, 9, 10, 11),
        "Venus": (1, 2, 3, 4, 5, 8, 9, 10, 11), "Saturn": (3, 4, 5, 8, 9, 10, 11),
        "Asc": (1, 2, 3, 4, 5, 8, 9, 11)},
    "Saturn": {
        "Sun": (1, 2, 4, 7, 8, 10, 11), "Moon": (3, 6, 11), "Mars": (3, 5, 6, 10, 11, 12),
        "Mercury": (6, 8, 9, 10, 11, 12), "Jupiter": (5, 6, 11, 12), "Venus": (6, 11, 12),
        "Saturn": (3, 5, 6, 11), "Asc": (1, 3, 4, 6, 10, 11)},
}
BAV_TOTALS = {"Sun": 48, "Moon": 49, "Mars": 39, "Mercury": 54, "Jupiter": 56, "Venus": 52,
              "Saturn": 39}


def india_chart():
    """{'Asc': sign, planet: sign, 'Moon_nak': index} for India 1947."""
    pos = positions_at(INDIA_JD)
    chart = {b: int(pos[b] // 30) for b in PLANETS7 + ("Rahu", "Ketu")}
    chart["Moon"] = int(INDIA_MOON_LON // 30)
    chart["Moon_nak"] = int(INDIA_MOON_LON // (360.0 / 27.0))
    chart["Asc"] = ascendant_sign(INDIA_JD)
    return chart


def ashtakavarga(chart):
    """Returns (bav, sav): bav[planet] = 12 bindu counts by sign; sav = their sum by sign."""
    for planet, table in BAV.items():
        total = sum(len(h) for h in table.values())
        if total != BAV_TOTALS[planet]:
            raise ValueError("BAV table for %s sums to %d, expected %d"
                             % (planet, total, BAV_TOTALS[planet]))
    bav = {}
    for planet, table in BAV.items():
        counts = [0] * 12
        for contributor, houses in table.items():
            base = chart["Asc"] if contributor == "Asc" else chart[contributor]
            for h in houses:
                counts[(base + h - 1) % 12] += 1
        bav[planet] = counts
    sav = [sum(bav[p][s] for p in PLANETS7) for s in range(12)]
    if sum(sav) != 337:
        raise ValueError("SAV sums to %d, expected 337" % sum(sav))
    return bav, sav
