"""
evaluate.py - score rule calls under the development / validation / holdout protocol.

A call is (rule, instrument, direction, start, end): "this instrument moves in this direction
between these dates". Because every lab rule is pure astronomy, the call is known in advance, so
it is scored from the last close BEFORE `start` to the last close ON OR BEFORE `end`, capped at
MAX_SESSIONS sessions. A window with no session inside it (a weekend, a holiday) is not a call.

Two measures per call:
    hit   - the move went the claimed way. Compared with `base`, the share of all windows of the
            same length on the same instrument in the same period that went that way.
    z     - the move in the claimed direction, minus the instrument's mean move over windows of
            that length, divided by their standard deviation. Uses magnitude, so it can detect
            effects too small to show in a hit rate; it is the test statistic.

Inference: calls are grouped into calendar-month blocks (calls on nearby dates share the same
sky, so they are not independent) and the blocks are bootstrapped. p is one-sided: the chance of
a mean z this large if the rule had no effect. Benjamini-Hochberg q-values correct for the number
of rules tested together.

Periods are assigned by a call's start date, and a call whose outcome window ends after its
period is dropped, so no outcome leaks between periods.
"""

import datetime
import hashlib
import json
import os
import zlib

import numpy as np
import pandas as pd

from agents.cosmic_backtest.lab.sky import lab_dir

SPLITS = {
    "dev": (None, "2018-12-31"),
    "validation": ("2019-01-01", "2022-12-31"),
    "holdout": ("2023-01-01", "2026-05-29"),
}
MAX_SESSIONS = 126
MAX_ENTRY_GAP_DAYS = 7
BOOTSTRAP = 2000
MIN_MONTHS = 24          # development pass needs calls in at least this many distinct months
DEV_FDR = 0.10
VALIDATION_P = 0.05
UNDERPOWERED_MDE = 0.05  # a sample that cannot detect a 5-point edge cannot rule one out


class _BaseStats:
    """Up-share, mean and spread of L-session log returns, per instrument and period."""

    def __init__(self, lp, lo_pos, hi_pos):
        self.arr = lp[lo_pos:hi_pos + 1]
        self.cache = {}

    def get(self, L):
        if L not in self.cache:
            a = self.arr
            if len(a) <= L + 20:
                self.cache[L] = (np.nan, np.nan, np.nan)
            else:
                r = a[L:] - a[:-L]
                self.cache[L] = (float(np.mean(r > 0)), float(np.mean(r)), float(np.std(r)))
        return self.cache[L]


def score_calls(calls, series, split):
    """Per-call outcomes for one period. Returns a DataFrame (empty if nothing scorable)."""
    lo, hi = SPLITS[split]
    hi_ts = pd.Timestamp(hi)
    lo_ts = pd.Timestamp(lo) if lo else None
    frames = []
    for inst, g in calls.groupby("instrument", sort=False):
        s = series.get(inst)
        if s is None or len(s) < 300:
            continue
        g = g[(g["start"] <= hi_ts) & ((g["start"] >= lo_ts) if lo_ts is not None else True)]
        if g.empty:
            continue
        idx = s.index.values
        lp = np.log(s.values)
        starts = g["start"].values.astype("datetime64[ns]")
        ends = g["end"].values.astype("datetime64[ns]")
        pos0 = np.searchsorted(idx, starts, side="left") - 1
        pos1 = np.searchsorted(idx, ends, side="right") - 1
        ok = (pos0 >= 0) & (pos1 > pos0)
        pos0c = np.clip(pos0, 0, len(idx) - 1)
        ok &= (starts - idx[pos0c]) <= np.timedelta64(MAX_ENTRY_GAP_DAYS, "D")
        pos1 = np.minimum(pos1, pos0 + MAX_SESSIONS)
        pos1c = np.clip(pos1, 0, len(idx) - 1)
        ok &= idx[pos1c] <= np.datetime64(hi_ts)
        if not ok.any():
            continue
        g = g[ok].copy()
        p0, p1 = pos0[ok], pos1[ok]

        lo_pos = 0 if lo_ts is None else int(np.searchsorted(idx, np.datetime64(lo_ts), "left"))
        hi_pos = int(np.searchsorted(idx, np.datetime64(hi_ts), "right")) - 1
        base = _BaseStats(lp, lo_pos, hi_pos)

        L = p1 - p0
        r = lp[p1] - lp[p0]
        stats = np.array([base.get(int(x)) for x in L])
        up, mu, sd = stats[:, 0], stats[:, 1], stats[:, 2]
        d = g["direction"].values.astype(float)
        g["sessions"] = L
        g["ret"] = r
        g["hit"] = (d * r > 0).astype(float)
        g["base"] = np.where(d > 0, up, 1.0 - up)
        g["z"] = d * (r - mu) / np.where(sd > 0, sd, np.nan)
        frames.append(g)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    return out[np.isfinite(out["z"]) & np.isfinite(out["base"])]


def _bootstrap(frame, rng):
    """Month-block bootstrap. Returns (p_one_sided, edge_lo, edge_hi)."""
    month = frame["start"].dt.to_period("M")
    blocks = frame.groupby(month).agg(z=("z", "sum"), hit=("hit", "sum"), base=("base", "sum"),
                                      n=("z", "size"))
    B = len(blocks)
    if B < 3:
        return np.nan, np.nan, np.nan
    z, h, b, n = (blocks[c].values for c in ("z", "hit", "base", "n"))
    pick = rng.integers(0, B, size=(BOOTSTRAP, B))
    nn = n[pick].sum(1)
    mz = z[pick].sum(1) / nn
    edge = (h[pick].sum(1) - b[pick].sum(1)) / nn
    obs = z.sum() / n.sum()
    p = float((np.sum((mz - obs) >= obs) + 1) / (BOOTSTRAP + 1))
    return p, float(np.percentile(edge, 2.5)), float(np.percentile(edge, 97.5))


def summarize(scored, rule):
    if scored.empty:
        return {"rule": rule, "n": 0}
    rng = np.random.default_rng(zlib.crc32(rule.encode("utf-8")))  # reproducible per rule
    p, elo, ehi = _bootstrap(scored, rng)
    hit, base = scored["hit"].mean(), scored["base"].mean()
    return {
        "rule": rule,
        "n": int(len(scored)),
        "months": int(scored["start"].dt.to_period("M").nunique()),
        "instruments": int(scored["instrument"].nunique()),
        "first": str(scored["start"].min().date()),
        "last": str(scored["start"].max().date()),
        "hit": float(hit), "base": float(base), "edge": float(hit - base),
        "edge_lo": elo, "edge_hi": ehi,
        "mean_z": float(scored["z"].mean()),
        "p": p,
        # Smallest hit-rate edge this sample could reliably detect (80% power, one-sided 5%),
        # from the bootstrap spread: 2.5 standard errors = 1.27 x the 95% half-width.
        "mde": float(1.27 * (ehi - elo) / 2.0) if np.isfinite(elo) else np.nan,
        "median_sessions": float(scored["sessions"].median()),
    }


def bh_qvalues(pvals):
    p = np.asarray(pvals, dtype=float)
    q = np.full(len(p), np.nan)
    ok = np.isfinite(p)
    if not ok.any():
        return q
    pv = p[ok]
    order = np.argsort(pv)
    m = len(pv)
    ranked = pv[order] * m / (np.arange(m) + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    qq = np.empty(m)
    qq[order] = np.minimum(ranked, 1.0)
    q[ok] = qq
    return q


def verdict(row, split):
    if row.get("n", 0) == 0:
        return "no scorable calls"
    if split == "dev":
        if row["months"] < MIN_MONTHS:
            return "too few months"
        if row["q"] <= DEV_FDR and row["edge"] > 0:
            return "PASS"
    elif row["p"] <= VALIDATION_P and row["edge"] > 0:
        return "PASS"
    if row["p"] >= 0.95:
        return "worse than chance"
    # "No edge" is only informative when the sample could have seen one.
    if not np.isfinite(row.get("mde", np.nan)) or row["mde"] > UNDERPOWERED_MDE:
        return "underpowered"
    return "no edge"


def registry_append(results, split, code_hashes, note=""):
    path = os.path.join(lab_dir(), "registry.jsonl")
    stamp = datetime.datetime.now().isoformat(timespec="seconds")
    with open(path, "a", encoding="utf-8") as f:
        for r in results:
            rec = dict(r, split=split, at=stamp, code=code_hashes.get(r["rule"]), note=note)
            f.write(json.dumps(rec, default=float) + "\n")
    return path


def registry_counts():
    """{split: number of distinct (rule, code) pairs ever evaluated}."""
    path = os.path.join(lab_dir(), "registry.jsonl")
    seen = {}
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            seen.setdefault(r.get("split"), set()).add((r.get("rule"), r.get("code")))
    return {k: len(v) for k, v in seen.items()}


def code_hash(fn):
    import inspect
    try:
        src = inspect.getsource(fn)
    except (OSError, TypeError):
        src = repr(fn)
    return hashlib.sha1(src.encode("utf-8")).hexdigest()[:10]
