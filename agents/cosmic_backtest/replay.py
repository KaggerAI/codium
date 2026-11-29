"""
replay.py - run the deterministic Cosmic engine as of a past date.

WHAT THE ENGINE IS ALLOWED TO SEE. On a decision day D the replay calls the engine at 02:30 UTC
(08:00 IST, the time of the daily warmup) and passes it nothing but that timestamp. Everything the
engine derives from the timestamp is astronomy - planetary positions, the dasha, yogas and the forward
event calendar (ingresses, stations, eclipses over the next 180 days). Forward astronomy is not
look-ahead: it is known in advance and the live agent uses exactly the same calendar.

The one market input is the optional Stage 7.5 price tape. With `tape=True` the replay gives the
engine trend metrics built only from closes dated strictly before D (prices.closes_before). Live
shadow mode runs with the tape OFF by default (COSMIC_ENGINE_TAPE unset), so the default backtest
replicates production; tape mode answers "what would Stage 7.5 have added".

WHAT IS SKIPPED. Historical analogues (Stage 7) only attach a citation to a signal; they never change
its probability, band or output class. They also come from a table of past events that postdates many
decision days. The replay therefore skips them - faster and cleaner. The samvatsar cabinet is likewise
narration-only. A parity test asserts that, with the tape off, the replay's signals are identical to
cosmic_engine.build_engine_state()'s on every scoring field.
"""

import datetime
import glob
import hashlib
import json
import os

from agents.cosmic_backtest.instruments import resolve
from agents.cosmic_backtest.prices import closes_before

DECISION_UTC_HOUR, DECISION_UTC_MINUTE = 2, 30  # 08:00 IST

# Fields kept per signal. Everything the scorer slices by, nothing narrative.
_KEEP = ("id", "target", "target_class", "direction", "driver_body", "probability", "confidence",
         "output_class", "tier", "counter_dasha", "counter_trend", "horizon", "event_type",
         "event_date", "rank_score")


def decision_time(day):
    """UTC timestamp at which the engine is consulted for decision day `day` (a date)."""
    return datetime.datetime(day.year, day.month, day.day, DECISION_UTC_HOUR, DECISION_UTC_MINUTE,
                             tzinfo=datetime.timezone.utc)


def engine_version():
    """Short hash of the engine's source. Recorded on every run; keys the replay cache."""
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cosmic_engine")
    h = hashlib.sha1()
    for path in sorted(glob.glob(os.path.join(root, "**", "*.py"), recursive=True)):
        h.update(os.path.relpath(path, root).replace("\\", "/").encode())
        with open(path, "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:12]


def _rule_label(basis):
    """Which rulebook generator produced a signal, from the first line of its `basis`."""
    first = (basis or [""])[0]
    for prefix, label in (
            ("S1 planet-commodity", "S1 planet condition -> commodity"),
            ("S20 retrograde", "S20 retrograde -> sector"),
            ("S20 planet-sector", "S20 planet dignity -> sector"),
            ("S25 pada", "S25 pada -> sub-sector"),
            ("S20 axis rule", "S20 Rahu/Ketu axis -> commodity"),
            ("S20 cycle", "S20 Jupiter/Saturn ingress -> sector"),
            ("S17 eclipse", "S17/18 eclipse -> country"),
            ("S18 eclipse", "S17/18 eclipse -> country"),
            ("S13 nakshatra-zone", "S13 nakshatra zone -> region"),
            ("S3 ingress", "S3 Sun ingress -> commodity"),
            ("S3A transmission", "S3A Sun ingress -> sector"),
            ("S8 weekday", "S8 weekday repetition"),
            ("S9 Sun pair", "S9 Sun conjunction"),
            ("S5 eclipse market", "S5 eclipse -> market"),
            ("model proposal", "model proposal")):
        if first.startswith(prefix):
            return label
    return first.split(":")[0][:40] or "unknown"


def compact(signal):
    """The scorer's view of one arbitrated signal."""
    out = {k: signal.get(k) for k in _KEEP}
    out["rule"] = _rule_label(signal.get("basis"))
    trace = signal.get("trace") or {}
    out["gate"] = (trace.get("gate") or {}).get("status")
    out["divisional_band"] = (trace.get("divisional") or {}).get("band")
    out["eclipse_status"] = (trace.get("eclipse") or {}).get("status")
    out["tape_agreement"] = (trace.get("tape") or {}).get("agreement")
    out["conflict_role"] = (signal.get("conflict") or {}).get("role")
    return out


def build_state(dt_utc, tape_by_target_fn=None):
    """
    The engine state the scorer needs, built from the same modules and in the same order as
    cosmic_engine.build_engine_state(), minus narration-only layers (analogues, samvatsar).

    `tape_by_target_fn(targets) -> {target: metrics}` supplies Stage 7.5 input, or None for the
    production default (tape unchecked).
    """
    from agents.cosmic_engine import EVENT_WINDOW_DAYS, chart, dasha, events, pipeline, signals, yogas

    cast = chart.cast(dt_utc)
    state = {
        "chart": cast,
        "dasha": dasha.state(dt_utc),
        "yogas": yogas.detect(cast),
        "events": events.scan(dt_utc, days=EVENT_WINDOW_DAYS),
        "analogues": None,
    }
    tape_by_target = {}
    if tape_by_target_fn is not None:
        targets = sorted({s["target"] for s in signals.build(state["chart"], state["events"])})
        tape_by_target = tape_by_target_fn(targets) or {}
    state["signals"], state["conflict_log"] = pipeline.run(state, tape_by_target)
    return state


def make_tape_fn(day, instrument_map):
    """
    Stage 7.5 input for decision day `day`: trend metrics per target from closes STRICTLY before
    `day`, via the same _trend_metrics the live price feed uses. Unmapped targets are left out, which
    the engine reports as "not checked" - the honest reading.
    """
    from agents.utils.market_data import _trend_metrics

    def fn(targets):
        out = {}
        for target in targets:
            key = resolve(target)["instrument"]
            series = instrument_map.get(key) if key else None
            if series is None:
                continue
            closes = closes_before(series, day, n=30)
            if len(closes) >= 11:
                out[target] = _trend_metrics(closes)
        return out

    return fn


def replay_day(day, instrument_map=None, tape=False):
    """Compact signals for decision day `day`. `instrument_map` is required when tape=True."""
    fn = make_tape_fn(day, instrument_map) if tape else None
    state = build_state(decision_time(day), fn)
    return [compact(s) for s in state["signals"]]


# ---------------------------------------------------------------------------
# Cache of tape-off replays (pure function of date + engine source)
# ---------------------------------------------------------------------------

class ReplayCache:
    """
    JSONL cache of tape-off replays, one file per engine version. A tape-off replay depends only on
    the date and the engine source, so a cached day is exactly what a fresh replay would produce; the
    file is keyed on the engine hash so any rule change starts a fresh cache.
    """

    def __init__(self, root, version):
        os.makedirs(root, exist_ok=True)
        self.path = os.path.join(root, "replay_%s.jsonl" % version)
        self.days = {}
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        self.days[rec["date"]] = rec["signals"]
                    except Exception:
                        continue

    def get(self, day):
        return self.days.get(day.isoformat())

    def put_many(self, items):
        with open(self.path, "a", encoding="utf-8") as f:
            for day, sigs in items:
                self.days[day.isoformat()] = sigs
                f.write(json.dumps({"date": day.isoformat(), "signals": sigs}) + "\n")


def set_extra_rules(enabled):
    """Switch the engine's extra generators (signals_extra.py) on or off for this process."""
    from agents.cosmic_engine import signals_extra
    signals_extra.EXTRA_RULES = bool(enabled)


def _worker_replay(args):
    """Process-pool entry point: replay a chunk of days. Top-level so it pickles under spawn."""
    days, tape = args[0], args[1]
    set_extra_rules(args[2] if len(args) > 2 else False)
    instrument_map = None
    if tape:
        from agents.cosmic_backtest.prices import build_instrument_map, load_prices
        instrument_map = build_instrument_map(load_prices(offline=True))
    return [(d, replay_day(d, instrument_map, tape)) for d in days]
