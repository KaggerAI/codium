"""
instruments.py - which price series answers each Cosmic engine target.

The engine names its targets in rulebook language ("Banking (SBI, HDFC, ICICI)", "Defense PSUs,
weapons manufacturing, military exports", "Sugarcane"). To score a directional call, each target has
to resolve to something with a price history. This module is that bridge, and it is deliberately a
static, hand-written table:

  * It is committed and versioned, and it was written from the target vocabulary alone - never by
    looking at which mapping makes the engine score better. Choosing proxies after seeing results
    would be a form of look-ahead.
  * Every mapping carries a QUALITY label, so a reader can filter out the weak ones:
        direct  - the target IS the instrument (Nifty IT for "IT services", COMEX gold for "gold")
        proxy   - a real index for a closely related universe ("insurance" -> Nifty Financial Services)
        basket  - an equal-weight basket of a few liquid stocks, used where NSE has a sector index
                  but Yahoo carries no history for it (Defence, Media, Healthcare). Baskets are built
                  from today's well-known names, which carries some survivorship bias - which is
                  exactly why they are labelled and can be excluded.
  * A target that cannot be priced honestly stays UNMAPPED, with a reason. Regions and countries
    (target_class "region" / "geopolitics") are never price-scorable; they are counted, not guessed.

Matching: every rule is tried against the lower-cased target text and the rule whose keyword appears
EARLIEST in the text wins (ties go to the rule listed first). Sub-sector strings name their primary
theme first - "Dairy giants, water utilities, urban consumer staples" is a dairy call, "Oncology,
surgical instruments, military medical" is a healthcare call - so position is the better signal than
rule order. Rule order still breaks ties, so put specific phrases before general ones.
"""

import re

# ---------------------------------------------------------------------------
# Market types and sector taxonomy (the slices the admin report groups by)
# ---------------------------------------------------------------------------

MT_EQUITY_SECTOR = "Equity - Indian sector"
MT_EQUITY_BROAD = "Equity - broad market"
MT_COMMODITY = "Commodity"
MT_CURRENCY = "Currency"
MT_CRYPTO = "Crypto"
MT_VOLATILITY = "Volatility"
MT_RATES = "Bonds / rates"
MT_MACRO = "Macro indicator"
MT_NOT_SCORABLE = "Not price-scorable (region / country)"
MT_UNMAPPED = "Unmapped"

MARKET_TYPES = (MT_EQUITY_SECTOR, MT_EQUITY_BROAD, MT_COMMODITY, MT_CURRENCY, MT_CRYPTO,
                MT_VOLATILITY, MT_RATES, MT_MACRO, MT_NOT_SCORABLE, MT_UNMAPPED)

SEC_DEFENCE = "Defence"
SEC_IT = "IT & tech"
SEC_INFRA = "Infrastructure & capital goods"
SEC_METALS = "Metals & mining"
SEC_AUTO = "Auto"
SEC_FMCG = "FMCG"
SEC_MEDIA = "Media & entertainment"
SEC_BFSI = "Banks & financial services"
SEC_REALTY = "Realty"
SEC_PHARMA = "Pharma"
SEC_HEALTHCARE = "Healthcare"
SEC_ENERGY = "Energy, oil & gas"
SEC_POWER = "Power & utilities"
SEC_CONSUMER = "Consumer discretionary & luxury"
SEC_PSU = "PSU / government"
SEC_TELECOM = "Telecom"
SEC_HOSPITALITY = "Hotels & travel"
SEC_BROAD = "Broad market"

# Benchmark for relative (sector-vs-market) scoring of Indian equities.
BENCHMARK_KEY = "NIFTY50"

# ---------------------------------------------------------------------------
# Instrument registry
# ---------------------------------------------------------------------------
# key -> display name, Yahoo symbols (more than one = equal-weight basket), market type, sector

INSTRUMENTS = {
    # Indian indices (Yahoo carries these from 2007-2011)
    "NIFTY50":     {"name": "Nifty 50", "symbols": ["^NSEI"], "market_type": MT_EQUITY_BROAD, "sector": SEC_BROAD},
    "BANK":        {"name": "Nifty Bank", "symbols": ["^NSEBANK"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "PSUBANK":     {"name": "Nifty PSU Bank", "symbols": ["^CNXPSUBANK"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "FINSERV":     {"name": "Nifty Financial Services", "symbols": ["NIFTY_FIN_SERVICE.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "IT":          {"name": "Nifty IT", "symbols": ["^CNXIT"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_IT},
    "PHARMA":      {"name": "Nifty Pharma", "symbols": ["^CNXPHARMA"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_PHARMA},
    "FMCG":        {"name": "Nifty FMCG", "symbols": ["^CNXFMCG"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_FMCG},
    "METAL":       {"name": "Nifty Metal", "symbols": ["^CNXMETAL"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_METALS},
    "REALTY":      {"name": "Nifty Realty", "symbols": ["^CNXREALTY"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_REALTY},
    "ENERGY":      {"name": "Nifty Energy", "symbols": ["^CNXENERGY"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_ENERGY},
    "INFRA":       {"name": "Nifty Infrastructure", "symbols": ["^CNXINFRA"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_INFRA},
    "AUTO":        {"name": "Nifty Auto", "symbols": ["^CNXAUTO"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_AUTO},
    "PSE":         {"name": "Nifty PSE", "symbols": ["^CNXPSE"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_PSU},
    "CONSUMPTION": {"name": "Nifty India Consumption", "symbols": ["^CNXCONSUM"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_CONSUMER},

    # Equal-weight baskets where Yahoo has no index history (NSE's own feed rejects long ranges)
    "DEFENCE":     {"name": "Defence basket (BEL, HAL, BDL, Mazagon Dock)", "symbols": ["BEL.NS", "HAL.NS", "BDL.NS", "MAZDOCK.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_DEFENCE},
    "MEDIA":       {"name": "Media basket (Zee, Sun TV, PVR INOX)", "symbols": ["ZEEL.NS", "SUNTV.NS", "PVRINOX.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_MEDIA},
    "HEALTHCARE":  {"name": "Hospitals basket (Apollo, Fortis, Max)", "symbols": ["APOLLOHOSP.NS", "FORTIS.NS", "MAXHEALTH.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_HEALTHCARE},
    "INSURANCE":   {"name": "Insurance basket (SBI Life, HDFC Life, ICICI Lombard)", "symbols": ["SBILIFE.NS", "HDFCLIFE.NS", "ICICIGI.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "AMC":         {"name": "AMC basket (HDFC AMC, Nippon AMC)", "symbols": ["HDFCAMC.NS", "NAM-INDIA.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "POWER":       {"name": "Power basket (NTPC, Power Grid, Tata Power)", "symbols": ["NTPC.NS", "POWERGRID.NS", "TATAPOWER.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_POWER},
    "CEMENT":      {"name": "Cement basket (UltraTech, Ambuja, Shree)", "symbols": ["ULTRACEMCO.NS", "AMBUJACEM.NS", "SHREECEM.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_INFRA},
    "HOTELS":      {"name": "Hotels basket (Indian Hotels, EIH)", "symbols": ["INDHOTEL.NS", "EIHOTEL.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_HOSPITALITY},
    "AVIATION":    {"name": "InterGlobe Aviation", "symbols": ["INDIGO.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_HOSPITALITY},
    "TELECOM":     {"name": "Bharti Airtel", "symbols": ["BHARTIARTL.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_TELECOM},
    "JEWELLERY":   {"name": "Titan", "symbols": ["TITAN.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_CONSUMER},
    "COAL":        {"name": "Coal India", "symbols": ["COALINDIA.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_METALS},
    "SHIPPING":    {"name": "Shipping basket (SCI, GE Shipping)", "symbols": ["SCI.NS", "GESHIP.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_INFRA},
    "POWERFIN":    {"name": "Power finance basket (PFC, REC)", "symbols": ["PFC.NS", "RECLTD.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_BFSI},
    "CITYGAS":     {"name": "Gas basket (IGL, MGL, GAIL)", "symbols": ["IGL.NS", "MGL.NS", "GAIL.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_ENERGY},
    "CHEMICALS":   {"name": "Chemicals basket (SRF, Pidilite, Aarti)", "symbols": ["SRF.NS", "PIDILITIND.NS", "AARTIIND.NS"], "market_type": MT_EQUITY_SECTOR, "sector": SEC_ENERGY},

    # Commodities (COMEX / NYMEX / CBOT / ICE front-month continuous)
    "GOLD":        {"name": "Gold (COMEX)", "symbols": ["GC=F"], "market_type": MT_COMMODITY, "sector": "Precious metals"},
    "SILVER":      {"name": "Silver (COMEX)", "symbols": ["SI=F"], "market_type": MT_COMMODITY, "sector": "Precious metals"},
    "PLATINUM":    {"name": "Platinum (NYMEX)", "symbols": ["PL=F"], "market_type": MT_COMMODITY, "sector": "Precious metals"},
    "COPPER":      {"name": "Copper (COMEX)", "symbols": ["HG=F"], "market_type": MT_COMMODITY, "sector": "Base metals"},
    "CRUDE":       {"name": "Crude oil (WTI)", "symbols": ["CL=F"], "market_type": MT_COMMODITY, "sector": "Energy commodities"},
    "NATGAS":      {"name": "Natural gas (NYMEX)", "symbols": ["NG=F"], "market_type": MT_COMMODITY, "sector": "Energy commodities"},
    "SUGAR":       {"name": "Sugar #11 (ICE)", "symbols": ["SB=F"], "market_type": MT_COMMODITY, "sector": "Agri commodities"},
    "WHEAT":       {"name": "Wheat (CBOT)", "symbols": ["ZW=F"], "market_type": MT_COMMODITY, "sector": "Agri commodities"},
    "RICE":        {"name": "Rough rice (CBOT)", "symbols": ["ZR=F"], "market_type": MT_COMMODITY, "sector": "Agri commodities"},
    "CORN":        {"name": "Corn (CBOT)", "symbols": ["ZC=F"], "market_type": MT_COMMODITY, "sector": "Agri commodities"},
    "COTTON":      {"name": "Cotton (ICE)", "symbols": ["CT=F"], "market_type": MT_COMMODITY, "sector": "Agri commodities"},

    # Other asset classes
    "BTC":         {"name": "Bitcoin (USD)", "symbols": ["BTC-USD"], "market_type": MT_CRYPTO, "sector": "Crypto"},
    "INDIAVIX":    {"name": "India VIX", "symbols": ["^INDIAVIX"], "market_type": MT_VOLATILITY, "sector": "Volatility"},
}

# ---------------------------------------------------------------------------
# Target -> instrument rules
# ---------------------------------------------------------------------------
# (keywords, instrument_key or None, quality, note). First match wins. A None instrument means
# "recognised, deliberately not priced", and the note says why.

_RULES = [
    # --- explicitly unpriceable, matched first so a keyword below cannot grab them ---------------
    (("forex", "currency derivatives", "fx trading", "ndf"), None, "unmapped",
     "currency call with no stated pair or direction convention (is 'forex UP' a stronger rupee?)"),
    (("government securities", "sovereign bonds", "govt bonds"),
     None, "unmapped", "no Indian G-sec price history on the data feed"),
    (("water utilities", "water treatment", "sewage", "desalination"), None, "unmapped",
     "no listed water-utility universe in India"),
    (("education", "edtech", "coaching", "consulting", "advisory services", "esg", "sports leagues",
      "gaming"), None, "unmapped", "no index or liquid basket for this theme"),
    (("private equity", "dark pools", "private credit", "distressed", "restructuring plays",
      "contrarian value", "short-selling", "value stocks"), None, "unmapped",
     "strategy or private-market label, not a listed universe"),
    (("religious", "faith", "spiritual", "pilgrimage", "temple", "meditation", "ayurveda exports"),
     None, "unmapped", "no listed universe for the faith economy"),

    # --- defence before metals/auto/aviation (sub-sectors mix them) --------------------------------
    (("defense", "defence", "weapons", "military", "arms trade", "ammunition", "war materiel",
      "missiles", "fighter aircraft"), "DEFENCE", "basket", ""),

    # --- banks & financial services ---------------------------------------------------------------
    (("psu banks", "govt-backed banking", "public sector insurance", "regional/cooperative banking"),
     "PSUBANK", "direct", ""),
    (("power finance", "ireda", "development banking", "govt-backed lending"), "POWERFIN", "basket", ""),
    (("insurance",), "INSURANCE", "basket", ""),
    (("mutual funds", "amcs", "asset mgmt", "wealth management", "wealth advisory", "retirement planning"),
     "AMC", "basket", ""),
    (("banking it", "payment rails", "fintech"), "FINSERV", "proxy", "fintech has no index; Nifty Fin Services"),
    (("banking", "bank"), "BANK", "direct", ""),
    (("nbfc", "lending", "corp credit", "trade finance", "housing finance"), "FINSERV", "proxy", ""),

    # --- IT & tech ----------------------------------------------------------------------------------
    (("it services", "pure it", "bpo", "knowledge process", "saas", "cloud", "big data",
      "e-governance", "govt it", "healthcare data", "hospital it", "legal-tech", "regtech",
      "tech disruption analytics", "ai infrastructure", "disruptive tech", "ai/tech"),
     "IT", "proxy", "tech themes scored against Nifty IT"),

    # --- telecom & media ---------------------------------------------------------------------------
    (("telecom",), "TELECOM", "proxy", "single stock (Bharti Airtel)"),
    (("media", "film", "entertainment", "cinema", "multiplex", "ott", "streaming"), "MEDIA", "basket", ""),

    # --- energy, power, utilities ------------------------------------------------------------------
    (("crude oil",), "CRUDE", "direct", ""),
    (("lng", "city gas", "gas import"), "CITYGAS", "basket", ""),
    (("natural gas",), "NATGAS", "direct", ""),
    (("oil & gas", "oil exploration", "upstream", "oil refining", "downstream", "petrochemicals",
      "pipeline infra"), "ENERGY", "proxy", "Nifty Energy"),
    (("chemicals", "industrial gases", "hazmat"), "CHEMICALS", "basket", ""),
    (("power generation", "electricity distribution", "utilities", "transmission grids",
      "hydropower", "nuclear", "renewable energy", "solar energy", "wind energy"),
     "POWER", "basket", ""),

    # --- metals & mining ---------------------------------------------------------------------------
    (("coal",), "COAL", "proxy", "single stock (Coal India)"),
    (("steel", "iron ore", "iron shares", "ferro-alloys", "mining", "rare earth", "specialty metals"),
     "METAL", "direct", ""),

    # --- infra, capital goods, realty ----------------------------------------------------------------
    (("cement", "building materials", "sanitaryware"), "CEMENT", "basket", ""),
    (("real estate",), "REALTY", "direct", ""),
    (("infrastructure", "heavy infra", "construction", "epc", "public infra", "engineering services",
      "industrial automation", "ports", "logistics infra", "water infra", "power infra",
      "sustainable infra"), "INFRA", "direct", ""),
    (("shipping", "maritime", "ocean logistics", "marine infra"), "SHIPPING", "basket", ""),

    # --- autos -------------------------------------------------------------------------------------
    (("ev manufacturing", "battery tech", "premium electric auto", "evs", "luxury auto"),
     "AUTO", "proxy", "EV and luxury-auto themes scored against Nifty Auto"),
    (("auto",), "AUTO", "direct", ""),

    # --- pharma & healthcare -----------------------------------------------------------------------
    (("pharma", "drug", "biosimilar", "generic", "cdmo", "contract research", "vaccines", "biotech"),
     "PHARMA", "direct", ""),
    (("hospital", "cardiology", "healthcare", "oncology", "pediatric", "maternal", "telemedicine",
      "diagnostic", "medical", "dental", "dermatology", "aesthetic", "cosmetic surgery", "wellness",
      "eldercare"), "HEALTHCARE", "basket", ""),

    # --- consumer ----------------------------------------------------------------------------------
    (("luxury jewelry", "jewelry", "jewellery", "bridal", "gold retail", "luxury goods", "diamond"),
     "JEWELLERY", "proxy", "single stock (Titan)"),
    (("fmcg", "consumer staples", "dairy", "milk", "edible oil", "packaged food", "baby food",
      "personal care", "hygiene", "beverages", "energy drinks", "sports nutrition", "chocolates"),
     "FMCG", "direct", ""),
    (("hotel", "hospitality", "tourism", "spa", "travel"), "HOTELS", "basket", ""),
    (("aviation", "airlines"), "AVIATION", "proxy", "single stock (IndiGo)"),
    (("consumer durables", "e-commerce", "d2c", "retail", "fashion", "cosmetics", "beauty",
      "designer", "premium imports", "wedding", "textile", "quick-commerce"),
     "CONSUMPTION", "proxy", "Nifty India Consumption"),

    # --- PSU ---------------------------------------------------------------------------------------
    (("psu stocks", "govt psus", "maharatna", "psu underperformance"), "PSE", "direct", ""),

    # --- broad market ------------------------------------------------------------------------------
    (("large-cap indices", "shares"), "NIFTY50", "direct", ""),

    # --- crypto & volatility -----------------------------------------------------------------------
    (("crypto", "cryptocurrency", "blockchain"), "BTC", "direct", ""),
    (("vix", "volatility products"), "INDIAVIX", "direct", ""),

    # --- commodities (single words, so last) -------------------------------------------------------
    (("platinum", "palladium"), "PLATINUM", "direct", ""),
    (("silver",), "SILVER", "direct", ""),
    (("gold",), "GOLD", "direct", ""),
    (("copper",), "COPPER", "direct", ""),
    (("sugarcane", "sugar", "gur"), "SUGAR", "direct", "ICE raw sugar for Indian sugar themes"),
    (("white wheat", "wheat"), "WHEAT", "direct", "CBOT wheat for Indian wheat themes"),
    (("rice",), "RICE", "direct", "CBOT rough rice for Indian rice themes"),
    (("maize",), "CORN", "direct", ""),
    (("cotton",), "COTTON", "direct", ""),
    (("oil",), "CRUDE", "proxy", "classical 'oil' read as crude oil"),
    (("iron",), "METAL", "proxy", "classical 'iron' read as Nifty Metal"),
]

# Target classes that name places, not markets.
_NON_MARKET_CLASSES = ("region", "geopolitics")


def _norm(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def resolve(target, target_class=None):
    """
    Map an engine target to an instrument.

    Returns a dict: instrument (key or None), name, market_type, sector, quality
    ("direct" | "proxy" | "basket" | "not_scorable" | "unmapped"), note.
    Never raises; an unknown target comes back unmapped with a reason.
    """
    if target_class in _NON_MARKET_CLASSES:
        return {"instrument": None, "name": None, "market_type": MT_NOT_SCORABLE, "sector": None,
                "quality": "not_scorable",
                "note": "%s calls name a place, not a traded market" % target_class}

    text = _norm(target)
    best = None  # (position, rule_index, rule)
    for idx, rule in enumerate(_RULES):
        positions = [p for p in (_keyword_pos(k, text) for k in rule[0]) if p is not None]
        if positions:
            cand = (min(positions), idx, rule)
            if best is None or cand[:2] < best[:2]:
                best = cand

    if best is None:
        return {"instrument": None, "name": None, "market_type": MT_UNMAPPED, "sector": None,
                "quality": "unmapped", "note": "no price series matches this target"}

    _keywords, key, quality, note = best[2]
    if key is None:
        return {"instrument": None, "name": None, "market_type": MT_UNMAPPED, "sector": None,
                "quality": "unmapped", "note": note}
    inst = INSTRUMENTS[key]
    # A commodity call answered by an equity index ("milk" -> Nifty FMCG) is at best a proxy.
    if target_class == "commodity" and inst["market_type"] != MT_COMMODITY and quality == "direct":
        quality, note = "proxy", (note or "commodity call scored against an equity proxy")
    return {"instrument": key, "name": inst["name"], "market_type": inst["market_type"],
            "sector": inst["sector"], "quality": quality, "note": note}


def _keyword_pos(keyword, text):
    """
    Position of `keyword` in `text`, or None.

    Every keyword must start on a word boundary. Single words must also end on one, with an optional
    plural "s" for words of five letters or more - so 'hospital' matches 'hospitals' but not
    'hospitality', 'auto' never matches 'automation', and 'oil' never matches 'oils'. Phrases (anything
    with a space) only need the leading boundary.
    """
    if " " in keyword:
        pattern = r"(?<![a-z])" + re.escape(keyword)
    else:
        plural = "s?" if len(keyword) >= 5 else ""
        pattern = r"(?<![a-z])%s%s(?![a-z])" % (re.escape(keyword), plural)
    m = re.search(pattern, text)
    return m.start() if m else None


def all_symbols():
    """Every Yahoo symbol any instrument needs, de-duplicated, benchmark included."""
    out = []
    for inst in INSTRUMENTS.values():
        for s in inst["symbols"]:
            if s not in out:
                out.append(s)
    return out
