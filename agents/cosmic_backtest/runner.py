"""
runner.py - orchestrate one backtest run and persist it.

A run lives in <data_dir>/runs/<run_id>/:
    config.json          what was asked for
    status.json          state / progress / message, rewritten as the run advances
    meta.json            small headline record for the runs list
    summary.json         every precomputed table the admin page renders
    observations.csv.gz  one row per (decision day, signal) with outcomes, for offline analysis
    log.txt              the worker process's stderr (admin-launched runs only)

Runs are launched from the admin page as a separate OS process (see routes.py), so a 20-minute replay
never holds the web server's GIL and survives a dev-server hot reload.
"""

import datetime
import gzip
import json
import math
import os
import shutil
import time
import traceback
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np

from agents.cosmic_backtest import replay, scoring
from agents.cosmic_backtest.instruments import BENCHMARK_KEY
from agents.cosmic_backtest.prices import build_instrument_map, data_dir, load_prices

EARLIEST_START = datetime.date(2008, 1, 1)   # Nifty 50 history on the feed starts late 2007
CHUNK_DAYS = 15

OBS_EXPORT_COLUMNS = (
    ["date", "target", "target_class", "direction", "driver", "probability", "confidence",
     "output_class", "published", "tier", "gate", "counter_dasha", "counter_trend", "rule",
     "horizon_text", "natural_h", "instrument", "instrument_name", "market_type", "sector", "quality",
     "episode_id", "episode_start", "episode_len", "mom_sign"]
    + ["%s_%d" % (c, h) for h in scoring.HORIZONS for c in ("ret", "hit", "base", "rel", "relhit")]
    + ["ret_life", "hit_life", "life_days"])


def runs_dir():
    d = os.path.join(data_dir(), "runs")
    os.makedirs(d, exist_ok=True)
    return d


def new_run_id():
    return "bt_%s_%s" % (datetime.datetime.now().strftime("%Y%m%d_%H%M%S"), uuid.uuid4().hex[:4])


def run_path(run_id):
    if not run_id or any(c in run_id for c in "/\\.") or not run_id.startswith("bt_"):
        raise ValueError("bad run id")
    return os.path.join(runs_dir(), run_id)


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------

def _clean_json(obj):
    """Recursively convert numpy scalars to Python and NaN/inf to None, so browsers can parse it."""
    if isinstance(obj, dict):
        return {str(k): _clean_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_json(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if (math.isnan(f) or math.isinf(f)) else round(f, 5)
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (datetime.date, datetime.datetime)):
        return obj.isoformat()
    return obj


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_clean_json(obj), f, separators=(",", ":"))
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def normalize_config(raw):
    """Validate and fill defaults. Raises ValueError with a readable message."""
    raw = raw or {}
    today = datetime.date.today()

    def _date(v, default):
        if not v:
            return default
        return datetime.date.fromisoformat(str(v)[:10])

    start = _date(raw.get("start"), datetime.date(2012, 1, 1))
    end = _date(raw.get("end"), today)
    if start < EARLIEST_START:
        raise ValueError("start must be on or after %s (price history limit)" % EARLIEST_START)
    if end > today:
        end = today
    if end <= start:
        raise ValueError("end must be after start")
    step = int(raw.get("step") or 1)
    if step < 1 or step > 20:
        raise ValueError("step must be between 1 and 20 trading days")
    workers = int(raw.get("workers") or max(1, min(4, (os.cpu_count() or 2) - 1)))
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "step": step,
        "tape": bool(raw.get("tape")),
        # Rulebook sections 3/3A, 8, 9 and eclipse-to-market (agents/cosmic_engine/signals_extra.py).
        "extra_rules": bool(raw.get("extra_rules")),
        "workers": max(1, min(workers, 8)),
        "label": str(raw.get("label") or "")[:80],
        "refresh_prices": bool(raw.get("refresh_prices")),
    }


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

class Status:
    def __init__(self, run_dir):
        self.path = os.path.join(run_dir, "status.json")
        self.data = read_json(self.path, {}) or {}

    def update(self, **kw):
        self.data.update(kw)
        self.data["updated_at"] = time.time()
        self.data["pid"] = os.getpid()
        write_json(self.path, self.data)


def execute(config, run_dir, log=print):
    """Run a backtest end to end. Writes everything into run_dir. Returns the summary dict."""
    os.makedirs(run_dir, exist_ok=True)
    status = Status(run_dir)
    status.update(state="running", progress=1, message="Loading prices", started_at=time.time(),
                  error=None)
    write_json(os.path.join(run_dir, "config.json"), config)
    t0 = time.time()
    try:
        version = replay.engine_version()
        extra = bool(config.get("extra_rules"))
        replay.set_extra_rules(extra)
        if extra:
            version += "-extra"   # a different ledger, so a separate replay cache
        price_map = load_prices(refresh=config.get("refresh_prices", False), log=log)
        instrument_map = build_instrument_map(price_map)
        if BENCHMARK_KEY not in instrument_map:
            raise RuntimeError("Nifty 50 history unavailable - cannot build the trading calendar")

        start = datetime.date.fromisoformat(config["start"])
        end = datetime.date.fromisoformat(config["end"])
        calendar = [d.date() for d in instrument_map[BENCHMARK_KEY].index]
        days = [d for d in calendar if start <= d <= end][::config["step"]]
        if not days:
            raise RuntimeError("no NSE trading days in the requested range")
        log("%d decision days %s -> %s (step %d), engine %s, tape %s, extra rules %s"
            % (len(days), days[0], days[-1], config["step"], version,
               "on" if config["tape"] else "off", "on" if extra else "off"))

        # ---- replay -----------------------------------------------------------------------------
        replayed = {}
        cache = None if config["tape"] else replay.ReplayCache(os.path.join(data_dir(), "replay_cache"), version)
        todo = []
        for d in days:
            hit = cache.get(d) if cache else None
            if hit is not None:
                replayed[d] = hit
            else:
                todo.append(d)
        log("%d days cached, %d to replay" % (len(replayed), len(todo)))
        status.update(progress=3, message="Replaying engine: %d of %d days cached" % (len(replayed), len(days)))

        done = len(replayed)
        if todo:
            chunks = [todo[i:i + CHUNK_DAYS] for i in range(0, len(todo), CHUNK_DAYS)]
            if config["workers"] > 1 and len(chunks) > 1:
                with ProcessPoolExecutor(max_workers=config["workers"]) as pool:
                    futures = [pool.submit(replay._worker_replay, (c, config["tape"], extra)) for c in chunks]
                    for fut in as_completed(futures):
                        items = fut.result()
                        done += _absorb(items, replayed, cache)
                        _progress(status, done, len(days), t0)
            else:
                for c in chunks:
                    items = [(d, replay.replay_day(d, instrument_map, config["tape"])) for d in c]
                    done += _absorb(items, replayed, cache)
                    _progress(status, done, len(days), t0)

        # ---- score ------------------------------------------------------------------------------
        status.update(progress=88, message="Scoring outcomes")
        obs = scoring.build_observations(replayed, days)
        obs = scoring.attach_returns(obs, instrument_map, days)
        status.update(progress=93, message="Building report tables")
        summary = scoring.summarize(obs)
        summary["run_id"] = os.path.basename(run_dir)
        summary["config"] = config
        summary["engine_version"] = version
        summary["n_days"] = len(days)
        summary["first_day"] = days[0].isoformat()
        summary["last_day"] = days[-1].isoformat()
        summary["price_last_date"] = instrument_map[BENCHMARK_KEY].index[-1].date().isoformat()
        summary["horizon_labels"] = scoring.HORIZON_LABELS
        summary["instruments_used"] = sorted(
            {k: str(v.index[0].date()) for k, v in instrument_map.items()}.items())
        summary["elapsed_seconds"] = round(time.time() - t0, 1)
        write_json(os.path.join(run_dir, "summary.json"), summary)

        cols = [c for c in OBS_EXPORT_COLUMNS if c in obs.columns]
        with gzip.open(os.path.join(run_dir, "observations.csv.gz"), "wt", encoding="utf-8", newline="") as f:
            obs[cols].to_csv(f, index=False, float_format="%.6g")

        headline = summary["views"]["episode"]["nat"]["overall_published"]
        write_json(os.path.join(run_dir, "meta.json"), {
            "run_id": summary["run_id"], "config": config, "engine_version": version,
            "n_days": len(days), "first_day": summary["first_day"], "last_day": summary["last_day"],
            "headline": headline, "coverage": {k: v for k, v in summary["coverage"].items()
                                               if not isinstance(v, (list, dict))},
            "elapsed_seconds": summary["elapsed_seconds"]})
        status.update(state="complete", progress=100, finished_at=time.time(),
                      message="Complete in %ds" % int(time.time() - t0))
        log("complete in %ds" % int(time.time() - t0))
        return summary
    except Exception as e:
        log("FAILED: %s: %s" % (type(e).__name__, e))
        log(traceback.format_exc())
        status.update(state="error", error="%s: %s" % (type(e).__name__, e), finished_at=time.time(),
                      message="Failed")
        raise


def _absorb(items, replayed, cache):
    for d, sigs in items:
        replayed[d] = sigs
    if cache is not None:
        cache.put_many(items)
    return len(items)


def _progress(status, done, total, t0):
    frac = done / float(total)
    elapsed = time.time() - t0
    eta = (elapsed / max(frac, 1e-6)) * (1 - frac) if frac > 0 else None
    status.update(progress=int(3 + 85 * frac),
                  message="Replaying engine: %d of %d days%s"
                          % (done, total, (", ~%d min left" % max(1, round(eta / 60))) if eta else ""))


# ---------------------------------------------------------------------------
# Run listing / housekeeping
# ---------------------------------------------------------------------------

STALE_RUNNING_SECONDS = 600


def list_runs():
    out = []
    for name in sorted(os.listdir(runs_dir()), reverse=True):
        d = os.path.join(runs_dir(), name)
        if not os.path.isdir(d) or not name.startswith("bt_"):
            continue
        status = read_json(os.path.join(d, "status.json"), {}) or {}
        if status.get("state") == "running" and time.time() - status.get("updated_at", 0) > STALE_RUNNING_SECONDS:
            status["state"] = "stalled"
        out.append({"run_id": name, "status": status,
                    "config": read_json(os.path.join(d, "config.json"), {}),
                    "meta": read_json(os.path.join(d, "meta.json"))})
    return out


def active_run():
    """The run currently in progress, if any (a run silent for 10 minutes is treated as dead)."""
    for r in list_runs():
        if r["status"].get("state") in ("queued", "running"):
            return r
    return None


def delete_run(run_id):
    shutil.rmtree(run_path(run_id))
