"""
scoring.py - turn replayed signals into accuracy numbers that do not flatter the engine.

THE UNIT OF SCORING. The engine re-issues a standing call every day it stays true: "Banking UP while
Jupiter holds Leo" appears on ~250 consecutive trading days. Counting each day as a fresh prediction
would inflate the sample a hundredfold and let one long, lucky call dominate. So the headline unit is
the EPISODE: a contiguous run of days on which the same (target, direction, driver) call is live,
scored once, from its first day. The day-level view is kept for calibration curves and labelled as
overlapping.

WHAT "CORRECT" MEANS. A call is a hit when the instrument moves in the called direction between the
entry close (first close on or after the decision day) and the close `h` trading days later. Hit rate
alone is misleading - Indian equities rise over most 6-month windows, so "UP" is right ~60% of the time
by default. Every hit rate is therefore shown beside a BASE RATE: how often that instrument moved in
that direction over the same horizon across all decision days in the run. EDGE = hit rate - base rate.
For Indian equity calls a RELATIVE view scores the call against Nifty 50 (sector beat / lagged the
market), which is closer to what "leading" and "headwind" sectors mean in the rulebook.

UNCERTAINTY. Calls on the same day share a driver and are correlated, so binomial p-values would be
far too confident. Confidence intervals on the edge come from a block bootstrap that resamples whole
calendar months.

COMPARATOR. A naive momentum rule (call UP if the instrument rose over the last 20 sessions before the
decision day) is scored on exactly the same observations, so the engine can be compared with
something that costs nothing.
"""

import math
import re

import numpy as np
import pandas as pd

from agents.cosmic_backtest.instruments import BENCHMARK_KEY, MT_EQUITY_BROAD, MT_EQUITY_SECTOR, resolve
from agents.cosmic_backtest.prices import entry_positions

HORIZONS = (5, 21, 63, 126)              # trading days: ~1 week, 1 month, 3 months, 6 months
HORIZON_LABELS = {"5": "1 week", "21": "1 month", "63": "3 months", "126": "6 months",
                  "nat": "signal's own horizon", "life": "while the signal stays live"}
PUBLISHED_CLASSES = ("crystal_ball", "trigger_calendar", "counter_dasha_watch")
MOMENTUM_LOOKBACK = 20
BOOTSTRAP_RESAMPLES = 400
MIN_N_FOR_VERDICT = 30
EPISODE_GAP_SAMPLES = 1                  # a key absent for more than this many sample days ends an episode

_FAST = ("Moon",)
_MEDIUM = ("Sun", "Mercury", "Venus", "Mars")
_SLOW = ("Jupiter", "Saturn", "Rahu", "Ketu", "Uranus", "Neptune", "Pluto")


# ---------------------------------------------------------------------------
# Natural horizon: the engine's own horizon text, mapped onto the trading-day grid
# ---------------------------------------------------------------------------

def natural_horizon(horizon_text, driver):
    """
    Map a signal's stated horizon to the nearest grid horizon. The engine states horizons in prose
    ("tactical (days to weeks)", "while Venus holds Libra", "4.0 months (S5)"); this keeps the reading
    mechanical and documented.
    """
    text = (horizon_text or "").lower()
    m = re.search(r"([\d.]+)\s*months", text)
    if m and "18 months" not in text and "12 months" not in text:
        months = float(m.group(1))
        return 21 if months <= 1.5 else (63 if months <= 4.5 else 126)
    if "tactical" in text:
        return 21
    if "sustained" in text or "18 months" in text or "12 months" in text or "years" in text:
        return 126
    if "stations direct" in text:
        if driver == "Mercury" or driver == "Venus":
            return 21
        if driver == "Mars" or driver in ("Jupiter", "Saturn"):
            return 63
        return 126
    if text.startswith("while") or text.startswith("until"):
        if driver in _FAST:
            return 5
        if driver in _MEDIUM:
            return 21
        return 126
    if "not claimed" in text:
        return 63
    return 21


def _confidence_label(conf):
    c = (conf or "").upper()
    for label in ("HIGH", "MEDIUM", "LOW"):
        if c.startswith(label):
            return label
    return "SUPPRESSED"


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------

def build_observations(replayed, sample_days):
    """
    Flatten replayed days into one row per (decision day, signal), with mapping, episode id and
    natural horizon. `replayed` is {date: [compact signal, ...]}, `sample_days` the ordered decision
    days (needed so an episode can tell a gap from a weekend).
    """
    day_index = {d: i for i, d in enumerate(sample_days)}
    mapping_cache = {}
    rows = []
    for day in sample_days:
        for s in replayed.get(day) or []:
            mk = (s["target"], s["target_class"])
            if mk not in mapping_cache:
                mapping_cache[mk] = resolve(s["target"], s["target_class"])
            m = mapping_cache[mk]
            rows.append({
                "date": pd.Timestamp(day),
                "day_idx": day_index[day],
                "key": "%s|%s|%s|%s" % (s["target_class"], s["target"], s["direction"], s["driver_body"]),
                "target": s["target"],
                "target_class": s["target_class"],
                "direction": s["direction"],
                "dir_sign": 1 if s["direction"] == "UP" else -1,
                "driver": s["driver_body"],
                "probability": s.get("probability") or 0,
                "confidence": _confidence_label(s.get("confidence")),
                "output_class": s.get("output_class"),
                "published": s.get("output_class") in PUBLISHED_CLASSES,
                "tier": s.get("tier"),
                "gate": s.get("gate") or "n/a",
                "counter_dasha": bool(s.get("counter_dasha")),
                "counter_trend": s.get("counter_trend"),
                "rule": s.get("rule") or "unknown",
                "horizon_text": s.get("horizon") or "",
                "natural_h": natural_horizon(s.get("horizon"), s["driver_body"]),
                "instrument": m["instrument"],
                "instrument_name": m["name"],
                "market_type": m["market_type"],
                "sector": m["sector"] or "-",
                "quality": m["quality"],
                "mapping_note": m["note"],
            })
    obs = pd.DataFrame(rows)
    if obs.empty:
        return obs

    # Episodes: per key, a new episode starts whenever the previous live sample is more than
    # EPISODE_GAP_SAMPLES sample-days back.
    obs = obs.sort_values(["key", "day_idx"]).reset_index(drop=True)
    gap = obs.groupby("key")["day_idx"].diff()
    new_ep = gap.isna() | (gap > EPISODE_GAP_SAMPLES)
    obs["episode_start"] = new_ep
    obs["episode_id"] = new_ep.cumsum()
    ep_last = obs.groupby("episode_id")["day_idx"].transform("max")
    obs["episode_last_idx"] = ep_last
    obs["episode_len"] = obs.groupby("episode_id")["day_idx"].transform("count")
    return obs.sort_values(["date", "key"]).reset_index(drop=True)


def attach_returns(obs, instrument_map, sample_days):
    """
    Add forward returns, hits, base rates, relative-to-Nifty results and the momentum comparator.
    Only the instrument's own closes on/after the decision day are used for outcomes; the momentum
    comparator reads closes strictly before it.
    """
    if obs.empty:
        return obs
    obs = obs.copy()
    n = len(obs)
    for h in HORIZONS:
        for col in ("ret_%d", "rel_%d"):
            obs[col % h] = np.nan
    obs["life_ret"] = np.nan
    obs["life_days"] = np.nan
    obs["mom_sign"] = np.nan

    bench = instrument_map.get(BENCHMARK_KEY)
    equity_types = (MT_EQUITY_SECTOR, MT_EQUITY_BROAD)
    last_sample_idx = len(sample_days) - 1

    for key, idx in obs.groupby("instrument").groups.items():
        series = instrument_map.get(key)
        if series is None:
            continue
        idx = np.asarray(list(idx))
        days = obs.loc[idx, "date"].values
        vals = series.values
        pos = entry_positions(series, days)
        valid = pos >= 0
        relative = (bench is not None and key != BENCHMARK_KEY
                    and obs.loc[idx[0], "market_type"] in equity_types)
        bpos = entry_positions(bench, days) if relative else None

        for h in HORIZONS:
            exit_pos = pos + h
            ok = valid & (exit_pos < len(vals))
            r = np.full(len(idx), np.nan)
            r[ok] = vals[exit_pos[ok]] / vals[pos[ok]] - 1.0
            obs.loc[idx, "ret_%d" % h] = r

            if relative:
                bexit = bpos + h
                bok = (bpos >= 0) & (bexit < len(bench.values))
                br = np.full(len(idx), np.nan)
                br[bok] = bench.values[bexit[bok]] / bench.values[bpos[bok]] - 1.0
                obs.loc[idx, "rel_%d" % h] = r - br

        # Momentum comparator: sign of the 20-session move up to the last close BEFORE the decision day.
        before = pos - 1  # last close strictly before the entry close
        ref = before - MOMENTUM_LOOKBACK
        mok = valid & (ref >= 0)
        ms = np.full(len(idx), np.nan)
        ms[mok] = np.sign(vals[before[mok]] / vals[ref[mok]] - 1.0)
        obs.loc[idx, "mom_sign"] = ms

        # Life horizon: hold from the episode's first day to the first sample day after it ended.
        starts = obs.loc[idx, "episode_start"].values
        last_idx = obs.loc[idx, "episode_last_idx"].values
        exit_sample = last_idx + 1
        ended = starts & (exit_sample <= last_sample_idx)
        if ended.any():
            exit_days = [sample_days[int(e)] for e in exit_sample[ended]]
            epos = entry_positions(series, exit_days)
            lr = np.full(len(idx), np.nan)
            ld = np.full(len(idx), np.nan)
            sub = np.where(ended)[0]
            good = (epos >= 0) & (pos[sub] >= 0) & (epos > pos[sub])
            lr[sub[good]] = vals[epos[good]] / vals[pos[sub][good]] - 1.0
            ld[sub[good]] = epos[good] - pos[sub][good]
            obs.loc[idx, "life_ret"] = lr
            obs.loc[idx, "life_days"] = ld

    # Hits and base rates per horizon.
    for h in HORIZONS:
        ret = obs["ret_%d" % h]
        obs["hit_%d" % h] = np.where(ret.notna(), (np.sign(ret) == obs["dir_sign"]).astype(float), np.nan)
        obs["mom_hit_%d" % h] = np.where(ret.notna() & obs["mom_sign"].notna() & (obs["mom_sign"] != 0),
                                         (np.sign(ret) == obs["mom_sign"]).astype(float), np.nan)
        rel = obs["rel_%d" % h]
        obs["relhit_%d" % h] = np.where(rel.notna(), (np.sign(rel) == obs["dir_sign"]).astype(float), np.nan)

        # Base rate: share of decision days in this run on which the instrument moved UP over h.
        p_up = _base_up(obs, "ret_%d" % h)
        obs["base_%d" % h] = np.where(obs["dir_sign"] > 0, p_up, 1.0 - p_up)
        obs.loc[ret.isna(), "base_%d" % h] = np.nan
        rp_up = _base_up(obs, "rel_%d" % h)
        obs["relbase_%d" % h] = np.where(obs["dir_sign"] > 0, rp_up, 1.0 - rp_up)
        obs.loc[rel.isna(), "relbase_%d" % h] = np.nan

    # Natural horizon: pick the grid columns the signal's own horizon maps to.
    for col in ("ret", "hit", "base", "rel", "relhit", "relbase", "mom_hit"):
        obs["%s_nat" % col] = np.nan
        for h in HORIZONS:
            sel = obs["natural_h"] == h
            obs.loc[sel, "%s_nat" % col] = obs.loc[sel, "%s_%d" % (col, h)]

    # Life horizon: hit, and a base rate taken at the nearest grid horizon to the holding period.
    life = obs["life_ret"]
    obs["hit_life"] = np.where(life.notna(), (np.sign(life) == obs["dir_sign"]).astype(float), np.nan)
    obs["ret_life"] = life
    nearest = obs["life_days"].apply(lambda d: min(HORIZONS, key=lambda h: abs(h - d)) if pd.notna(d) else None)
    obs["base_life"] = np.nan
    for h in HORIZONS:
        sel = nearest == h
        obs.loc[sel, "base_life"] = obs.loc[sel, "base_%d" % h]
    obs.loc[life.isna(), "base_life"] = np.nan
    return obs


def _base_up(obs, ret_col):
    """Per-instrument share of distinct decision days with a positive return in `ret_col`, mapped to rows."""
    daily = obs[["instrument", "date", ret_col]].dropna().drop_duplicates(["instrument", "date"])
    rates = daily.groupby("instrument")[ret_col].apply(lambda r: float((r > 0).mean()))
    return obs["instrument"].map(rates).astype(float).values


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _wilson(hits, n, z=1.96):
    if n == 0:
        return (None, None)
    p = hits / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (centre - half, centre + half)


def _bootstrap_edge(frame, hit_col, base_col, rng):
    """95% CI on (hit rate - base rate) by resampling calendar months with replacement."""
    if frame.empty:
        return (None, None)
    month = frame["date"].dt.to_period("M")
    g = frame.groupby(month).agg(h=(hit_col, "sum"), b=(base_col, "sum"), n=(hit_col, "count"))
    if len(g) < 3:
        return (None, None)
    h, b, n = g["h"].values, g["b"].values, g["n"].values
    picks = rng.integers(0, len(g), size=(BOOTSTRAP_RESAMPLES, len(g)))
    nn = n[picks].sum(axis=1)
    edges = (h[picks].sum(axis=1) - b[picks].sum(axis=1)) / np.maximum(nn, 1)
    return (float(np.percentile(edges, 2.5)), float(np.percentile(edges, 97.5)))


def _verdict(n, lo, hi):
    if n < MIN_N_FOR_VERDICT or lo is None:
        return "too few calls"
    if lo > 0:
        return "beats base rate"
    if hi < 0:
        return "worse than base rate"
    return "no measurable edge"


def metrics(frame, hz, rng):
    """One row of the report for a slice of observations at horizon key `hz` ("21", "nat", "life")."""
    hit_col, base_col, ret_col = "hit_%s" % hz, "base_%s" % hz, "ret_%s" % hz
    sub = frame[frame[hit_col].notna()]
    n = int(len(sub))
    out = {"n": n}
    if n == 0:
        out.update({"hit_rate": None, "verdict": "too few calls"})
        return out
    hits = float(sub[hit_col].sum())
    hit_rate = hits / n
    base = float(sub[base_col].mean())
    lo, hi = _bootstrap_edge(sub, hit_col, base_col, rng)
    w_lo, w_hi = _wilson(hits, n)
    dir_ret = sub[ret_col] * sub["dir_sign"]
    out.update({
        "hits": int(hits),
        "hit_rate": hit_rate,
        "hit_ci": [w_lo, w_hi],
        "base_rate": base,
        "edge": hit_rate - base,
        "edge_ci": [lo, hi],
        "verdict": _verdict(n, lo, hi),
        "avg_dir_return_pct": float(dir_ret.mean() * 100.0),
        "median_dir_return_pct": float(dir_ret.median() * 100.0),
        "avg_probability": float(sub["probability"].mean()),
    })
    prob_rows = sub[sub["probability"] > 0]
    if len(prob_rows):
        out["brier"] = float(((prob_rows["probability"] / 100.0 - prob_rows[hit_col]) ** 2).mean())

    if hz != "life":
        mom = sub["mom_hit_%s" % hz].dropna()
        if len(mom):
            out["momentum_hit_rate"] = float(mom.mean())
        rel = sub[sub["relhit_%s" % hz].notna()]
        if len(rel) >= 1:
            out["rel_n"] = int(len(rel))
            out["rel_hit_rate"] = float(rel["relhit_%s" % hz].mean())
            out["rel_base_rate"] = float(rel["relbase_%s" % hz].mean())
            out["rel_edge"] = out["rel_hit_rate"] - out["rel_base_rate"]
            rlo, rhi = _bootstrap_edge(rel, "relhit_%s" % hz, "relbase_%s" % hz, rng)
            out["rel_edge_ci"] = [rlo, rhi]
            out["rel_verdict"] = _verdict(len(rel), rlo, rhi)
    return out


def _group_table(frame, by, hz, rng, order=None, min_n=1):
    rows = []
    for value, grp in frame.groupby(by, dropna=False):
        m = metrics(grp, hz, rng)
        if m["n"] < min_n:
            continue
        m["group"] = "-" if value is None or (isinstance(value, float) and math.isnan(value)) else str(value)
        rows.append(m)
    if order:
        rank = {v: i for i, v in enumerate(order)}
        rows.sort(key=lambda r: (rank.get(r["group"], len(rank)), -r["n"]))
    else:
        rows.sort(key=lambda r: -r["n"])
    return rows


def _calibration(frame, hz):
    hit_col = "hit_%s" % hz
    sub = frame[frame[hit_col].notna() & (frame["probability"] > 0)]
    bins = [(0, 40), (40, 50), (50, 60), (60, 70), (70, 80), (80, 101)]
    out = []
    for lo, hi in bins:
        b = sub[(sub["probability"] >= lo) & (sub["probability"] < hi)]
        if len(b):
            out.append({"bucket": "%d-%d%%" % (lo, min(hi, 100) - (0 if hi > 100 else 1)),
                        "n": int(len(b)), "stated": float(b["probability"].mean() / 100.0),
                        "realised": float(b[hit_col].mean()),
                        "base_rate": float(b["base_%s" % hz].mean())})
    return out


def summarize(obs, rng_seed=7):
    """
    Precompute every table the admin page shows, for both scoring units (episode / daily) and every
    horizon, so switching views is instant. Returns a JSON-serialisable dict.
    """
    rng = np.random.default_rng(rng_seed)
    scorable = obs[obs["instrument"].notna()]
    views = {}
    for level in ("episode", "daily"):
        base = scorable[scorable["episode_start"]] if level == "episode" else scorable
        pub = base[base["published"]]
        views[level] = {}
        for hz in [str(h) for h in HORIZONS] + ["nat", "life"]:
            if level == "daily" and hz == "life":
                continue  # life is an episode-level quantity
            v = {
                "overall_published": metrics(pub, hz, rng),
                "overall_all": metrics(base, hz, rng),
                "by_output_class": _group_table(base, "output_class", hz, rng,
                                                order=["crystal_ball", "trigger_calendar",
                                                       "counter_dasha_watch", "suppressed"]),
                "by_confidence": _group_table(pub, "confidence", hz, rng,
                                              order=["HIGH", "MEDIUM", "LOW"]),
                "by_market_type": _group_table(pub, "market_type", hz, rng),
                "by_sector": _group_table(pub, "sector", hz, rng),
                "by_rule": _group_table(pub, "rule", hz, rng),
                "by_driver": _group_table(pub, "driver", hz, rng),
                "by_gate": _group_table(pub, "gate", hz, rng),
                "by_quality": _group_table(pub, "quality", hz, rng, order=["direct", "proxy", "basket"]),
                "by_direction": _group_table(pub, "direction", hz, rng, order=["UP", "DOWN"]),
                "by_instrument": _group_table(pub, "instrument_name", hz, rng),
                "by_year": sorted(_group_table(pub, pub["date"].dt.year, hz, rng),
                                  key=lambda r: r["group"]),
                "calibration": _calibration(pub, hz),
            }
            if level == "episode" and hz == "nat":
                v["by_confidence_and_market"] = _group_table(
                    pub.assign(_k=pub["confidence"] + " / " + pub["market_type"]), "_k", hz, rng)
            views[level][hz] = v
    return {"views": views, "coverage": coverage(obs)}


def coverage(obs):
    """What share of the engine's calls could be priced at all - reported, never hidden."""
    if obs.empty:
        return {}
    ep = obs[obs["episode_start"]]
    by_mt = (ep.groupby(["market_type", "quality"]).size().reset_index(name="episodes")
             .sort_values("episodes", ascending=False))
    unmapped = (ep[ep["instrument"].isna()].groupby(["target", "target_class", "mapping_note"])
                .size().reset_index(name="episodes").sort_values("episodes", ascending=False).head(40))
    pub_ep = ep[ep["published"]]
    return {
        "signals_total": int(len(obs)),
        "episodes_total": int(len(ep)),
        "episodes_published": int(len(pub_ep)),
        "episodes_scorable": int(ep["instrument"].notna().sum()),
        "episodes_published_scorable": int(pub_ep["instrument"].notna().sum()),
        "by_market_type": by_mt.to_dict("records"),
        "by_target_class": ep.groupby("target_class").size().sort_values(ascending=False).to_dict(),
        "by_output_class": ep.groupby("output_class").size().sort_values(ascending=False).to_dict(),
        "top_unmapped": unmapped.to_dict("records"),
        "median_episode_days": float(ep["episode_len"].median()),
    }
