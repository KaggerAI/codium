"""
cosmic_ledger.py - an append-only record of every published Cosmic Macro report.

WHY. The live report is written by the LLM, and `store_latest_result` keeps only the latest report
per focus, so past calls were lost. Replaying an LLM into the past leaks hindsight, so the only honest
way to measure the published calls (or trade them, as in agents/cosmic_backtest/dip_strategy.py) is
to record each one at the moment it is published and score it later. This module is that record.

WHERE. SQLite at /home/cosmic_ledger.db on Azure App Service (/home persists across restarts and
deployments, the same place auth/database.py keeps kagger.db; Redis is wiped by patching). Locally:
data/cosmic_ledger.db.

WHAT. One `reports` row per completed run (metadata, the parsed report, and the inputs the model saw,
zlib-compressed) and one `calls` row per crystal-ball prediction and trigger-calendar entry, with
the fields copied verbatim. Rows are never updated or deleted by the app.

Recording must never break a report: `record_report` swallows and logs every error.
"""

import datetime
import json
import os
import sqlite3
import sys
import zlib

if os.path.exists("/home") and os.name != "nt":
    DB_PATH = "/home/cosmic_ledger.db"
else:
    DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "cosmic_ledger.db")

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    run_id TEXT PRIMARY KEY,
    published_at_utc TEXT NOT NULL,
    published_at_ist TEXT NOT NULL,
    region_focus TEXT,
    model TEXT,
    reasoning_effort TEXT,
    engine_mode TEXT,
    analysis_seconds REAL,
    structured_ok INTEGER,
    n_crystal_ball INTEGER,
    n_trigger_calendar INTEGER,
    report_json_z BLOB,
    inputs_json_z BLOB
);
CREATE TABLE IF NOT EXISTS calls (
    run_id TEXT NOT NULL,
    section TEXT NOT NULL,
    seq INTEGER NOT NULL,
    published_at_utc TEXT NOT NULL,
    region_focus TEXT,
    prediction TEXT,
    claim_type TEXT,
    call_type TEXT,
    benchmark TEXT,
    probability TEXT,
    confidence TEXT,
    timeframe TEXT,
    category TEXT,
    planetary_trigger TEXT,
    counter_dasha INTEGER,
    counter_trend INTEGER,
    tradeable_instruments TEXT,
    trigger_date TEXT,
    action TEXT,
    markets_affected TEXT,
    raw_json TEXT,
    PRIMARY KEY (run_id, section, seq)
);
CREATE INDEX IF NOT EXISTS idx_calls_published ON calls (published_at_utc);
"""


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _z(obj):
    return zlib.compress(json.dumps(obj, default=str, ensure_ascii=False).encode("utf-8"), 6)


def _unz(blob):
    return json.loads(zlib.decompress(blob).decode("utf-8")) if blob else None


def _bool(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return int(v.strip().lower() == "true")
    return None


def _text(v):
    if v is None:
        return None
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)


def record_report(result_data):
    """Append one completed report. Returns the run_id, or None on any failure (logged, never raised)."""
    try:
        ts = float(result_data.get("analyzed_at") or 0) or datetime.datetime.now(datetime.timezone.utc).timestamp()
        utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        focus = result_data.get("region_focus") or "GLOBAL"
        run_id = "cosmic_%s_%s" % (str(focus).replace(" ", "_"), utc.strftime("%Y%m%dT%H%M%S%fZ"))
        structured = result_data.get("structured")
        s = structured if isinstance(structured, dict) else {}
        cb = [c for c in (s.get("crystal_ball") or []) if isinstance(c, dict)]
        tc = [c for c in (s.get("trigger_calendar") or []) if isinstance(c, dict)]
        inputs = {k: result_data.get(k) for k in ("geopolitical_context", "astro_context", "economic_context")}
        report = structured if structured is not None else {"raw_analysis": result_data.get("analysis")}
        utc_s = utc.isoformat()

        with _connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO reports VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, utc_s, utc.astimezone(IST).isoformat(), focus, result_data.get("model_used"),
                 result_data.get("reasoning_effort"), result_data.get("engine_mode"),
                 result_data.get("analysis_time_seconds"), int(structured is not None), len(cb), len(tc),
                 _z(report), _z(inputs)))
            rows = []
            for i, c in enumerate(cb):
                rows.append((run_id, "crystal_ball", i, utc_s, focus, _text(c.get("prediction")),
                             _text(c.get("claim_type")), _text(c.get("call_type")), _text(c.get("benchmark")),
                             _text(c.get("probability")), _text(c.get("confidence")), _text(c.get("timeframe")),
                             _text(c.get("category")), _text(c.get("planetary_trigger")),
                             _bool(c.get("counter_dasha")), _bool(c.get("counter_trend")),
                             _text(c.get("tradeable_instruments")), None, None, None,
                             json.dumps(c, ensure_ascii=False, default=str)))
            for i, c in enumerate(tc):
                rows.append((run_id, "trigger_calendar", i, utc_s, focus, _text(c.get("prediction")),
                             None, None, None, None, _text(c.get("conviction")), None, None,
                             _text(c.get("trigger")), _bool(c.get("counter_dasha")), None, None,
                             _text(c.get("date")), _text(c.get("action")), _text(c.get("markets_affected")),
                             json.dumps(c, ensure_ascii=False, default=str)))
            conn.executemany("INSERT OR IGNORE INTO calls VALUES (%s)" % ",".join("?" * 21), rows)
        print("COSMIC_LEDGER: recorded %s (%d crystal-ball, %d trigger-calendar) in %s"
              % (run_id, len(cb), len(tc), DB_PATH), file=sys.stderr)
        return run_id
    except Exception as e:  # never let the ledger break a published report
        print("COSMIC_LEDGER: failed to record report: %s" % e, file=sys.stderr)
        return None


def list_reports(limit=200):
    with _connect() as conn:
        cur = conn.execute(
            "SELECT run_id, published_at_utc, published_at_ist, region_focus, model, reasoning_effort, "
            "engine_mode, analysis_seconds, structured_ok, n_crystal_ball, n_trigger_calendar "
            "FROM reports ORDER BY published_at_utc DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in cur.fetchall()]


def list_calls(since=None, section=None):
    q = ("SELECT run_id, section, seq, published_at_utc, region_focus, prediction, claim_type, call_type, "
         "benchmark, probability, confidence, timeframe, category, planetary_trigger, counter_dasha, "
         "counter_trend, tradeable_instruments, trigger_date, action, markets_affected FROM calls WHERE 1=1")
    args = []
    if since:
        q += " AND published_at_utc >= ?"
        args.append(since)
    if section:
        q += " AND section = ?"
        args.append(section)
    q += " ORDER BY published_at_utc, section, seq"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(q, args).fetchall()]


def get_report(run_id):
    with _connect() as conn:
        r = conn.execute("SELECT * FROM reports WHERE run_id = ?", (run_id,)).fetchone()
        if not r:
            return None
        out = {k: r[k] for k in r.keys() if not k.endswith("_z")}
        out["report"] = _unz(r["report_json_z"])
        out["inputs"] = _unz(r["inputs_json_z"])
        return out
