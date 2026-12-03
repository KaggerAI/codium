"""
redis_health.py - notice when Redis loses its data, and report on its health.

WHY: on Azure the cache is kagger-cache, an Azure Cache for Redis on the Basic
tier: one node, no replica, nothing saved to disk. When Azure patches it, it
comes back empty. Azure Monitor shows that on 2026-09-23, 10-21, 10-31 and
11-10: keys and memory dropped to zero with no evictions and nothing in the
activity log. Each time every cached stock analysis, agent result, watchlist
warmer registry and scheduler record went, and nobody knew until pages were
slow again.

HOW: a sentinel key with no expiry, which the app never deletes. If it is gone,
Redis was emptied. It is checked every few minutes, and the Redis run_id
(which changes on every server restart) is remembered between checks, so three
cases are told apart:
  * wiped, restarted   - Redis restarted empty (Basic-tier patching)
  * wiped, no restart  - data cleared on a running server (FLUSHALL or similar)
  * restart kept data  - e.g. a Standard-tier failover to the replica
A wipe calls on_wipe, which handler.py uses to start rebuilding the watchlist.

The event history is a JSON file on the persistent /home share, not in Redis,
so it outlives the wipes it records.
"""

import json
import os
import sys
import tempfile
import threading
import time

SENTINEL_KEY = "kagger:redis_sentinel"
CHECK_INTERVAL_SECONDS = 300
FIRST_CHECK_DELAY_SECONDS = 30
HISTORY_LENGTH = 30
REBUILD_MIN_GAP_SECONDS = 3600  # one rebuild per hour, however often Redis flaps
SCAN_KEY_LIMIT = 20000

if os.name != "nt" and os.path.isdir("/home"):
    EVENTS_PATH = "/home/kagger_redis_events.json"  # Azure: persistent share
else:
    EVENTS_PATH = os.path.join(tempfile.gettempdir(), "kagger_redis_events.json")

# First match wins, so the old Flask copy is listed before "Other Flask cache".
KEY_GROUPS = (
    ("Stock analyses", "stock_analysis_"),
    ("Stock analyses (old second copy)", "flask_cache_stock_analysis_"),
    ("Agent results", "agent_result_"),
    ("Agent jobs", "agent_job_"),
    ("Watchlist warmer", "wl_warm"),
    ("Results watcher", "results_watcher"),
    ("Other Flask cache", "flask_cache_"),
    ("Redis monitor", "kagger:"),
)

_lock = threading.Lock()
_status = {"running": False, "interval_seconds": CHECK_INTERVAL_SECONDS,
           "last_check_at": None, "last_ok_at": None, "last_error": None}
_last_rebuild_at = 0.0
_started = False


def _log(msg: str) -> None:
    print(f"REDIS_HEALTH: {msg}", file=sys.stderr)


def _load() -> dict:
    try:
        with open(EVENTS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        _log(f"could not read {EVENTS_PATH}: {e}")
        return {}


def _save(state: dict) -> None:
    tmp = EVENTS_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, EVENTS_PATH)
    except Exception as e:
        _log(f"could not write {EVENTS_PATH}: {e}")


def _db0(info: dict) -> dict:
    db0 = info.get("db0")
    return db0 if isinstance(db0, dict) else {}


def check(r, on_wipe=None, now: float = None) -> dict:
    """One check. Returns the event it recorded, or None when nothing changed.

    Raises when Redis can't be reached; the watchdog logs that and carries on.
    """
    global _last_rebuild_at
    now = now or time.time()
    _status["last_check_at"] = now
    info = r.info()
    run_id = str(info.get("run_id") or "")
    uptime = int(info.get("uptime_in_seconds") or 0)

    event = None
    with _lock:
        state = _load()
        prev_run = state.get("last_run_id") or ""
        if prev_run and run_id:
            restarted = prev_run != run_id
        else:
            # No run_id to compare: fall back to "up for less time than has
            # passed since this process last reached it".
            prev_ok = _status.get("last_ok_at")
            restarted = bool(prev_ok and uptime < now - prev_ok)
        restart_known = bool(prev_run and run_id) or restarted
        dirty = False

        if r.get(SENTINEL_KEY) is None:
            # NX: if two processes notice together, only one records the event.
            if r.set(SENTINEL_KEY, json.dumps({"set_at": now, "run_id": run_id}), nx=True):
                if state.get("sentinel_seen"):
                    event = {
                        "kind": "wiped",
                        "detail": ("Redis restarted empty" if restarted else
                                   "Data cleared while Redis kept running (FLUSHALL or similar)"
                                   if restart_known else "Redis came back empty"),
                    }
                else:
                    event = {"kind": "monitoring_started",
                             "detail": "First check on this server; sentinel created"}
                state["sentinel_seen"] = True
                dirty = True
        elif restarted:
            event = {"kind": "restart_kept_data",
                     "detail": "Redis restarted but its data survived (e.g. failover to a replica)"}

        if run_id and run_id != prev_run:
            state["last_run_id"] = run_id
            dirty = True

        if event:
            event.update(
                detected_at=now,
                redis_started_at=(now - uptime) if restarted else None,
                keys_at_detection=int(_db0(info).get("keys", 0)),
                run_id=run_id[:12],
                prev_run_id=prev_run[:12],
            )
            if event["kind"] == "wiped" and on_wipe:
                if now - _last_rebuild_at < REBUILD_MIN_GAP_SECONDS:
                    event["rebuild"] = "skipped: a rebuild started less than an hour ago"
                else:
                    _last_rebuild_at = now
                    try:
                        event["rebuild"] = on_wipe(event) or "started"
                    except Exception as e:
                        event["rebuild"] = f"failed to start: {e}"
            state["events"] = ([event] + list(state.get("events") or []))[:HISTORY_LENGTH]
            dirty = True
            _log(f"{event['kind']}: {event['detail']} ({event['keys_at_detection']} keys now)"
                 + (f"; rebuild: {event['rebuild']}" if event.get("rebuild") else ""))

        if dirty:
            _save(state)

    _status.update(last_ok_at=now, last_error=None)
    return event


def start_watchdog(r, on_wipe=None, interval: int = CHECK_INTERVAL_SECONDS,
                   first_delay: int = FIRST_CHECK_DELAY_SECONDS) -> bool:
    """Check every `interval` seconds on a daemon thread. Idempotent."""
    global _started
    if not r or _started:
        return False
    _started = True
    _status.update(running=True, interval_seconds=interval)

    def loop():
        time.sleep(first_delay)
        while True:
            try:
                check(r, on_wipe=on_wipe)
            except Exception as e:
                _status["last_error"] = str(e)[:300]
                _log(f"check failed: {e}")
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="redis-watchdog").start()
    _log(f"watchdog started (every {interval}s, events in {EVENTS_PATH})")
    return True


def _key_groups(r, limit: int = SCAN_KEY_LIMIT) -> dict:
    counts, seen, cursor = {}, 0, 0
    while True:
        cursor, keys = r.scan(cursor, count=1000)
        for k in keys:
            name = k.decode("utf-8", "replace") if isinstance(k, bytes) else str(k)
            label = next((lbl for lbl, pre in KEY_GROUPS if name.startswith(pre)), "Other")
            counts[label] = counts.get(label, 0) + 1
            seen += 1
        if not cursor or seen >= limit:
            break
    return {"groups": sorted(counts.items(), key=lambda x: -x[1]),
            "scanned": seen, "complete": not cursor}


def health(r) -> dict:
    """Everything the admin panel shows. Never raises."""
    now = time.time()
    out = {"configured": bool(r), "now": now, "watchdog": dict(_status),
           "events": _load().get("events") or [], "events_path": EVENTS_PATH}
    if not r:
        return out
    try:
        info = r.info()
    except Exception as e:
        out.update(connected=False, error=str(e)[:300])
        return out

    used = int(info.get("used_memory") or 0)
    maxmem = int(info.get("maxmemory") or 0)
    uptime = int(info.get("uptime_in_seconds") or 0)
    db0 = _db0(info)
    out.update(
        connected=True,
        server={"version": info.get("redis_version"), "uptime_seconds": uptime,
                "started_at": now - uptime, "run_id": str(info.get("run_id") or "")[:12]},
        memory={"used": used, "used_human": info.get("used_memory_human"),
                "peak_human": info.get("used_memory_peak_human"), "max": maxmem,
                "percent": round(100.0 * used / maxmem, 1) if maxmem else None,
                "policy": info.get("maxmemory_policy")},
        stats={k: info.get(k) for k in ("evicted_keys", "expired_keys", "keyspace_hits",
                                        "keyspace_misses", "connected_clients")},
        keys={"total": int(db0.get("keys", 0)), "with_expiry": int(db0.get("expires", 0))},
    )
    try:
        raw = r.get(SENTINEL_KEY)
        out["sentinel"] = json.loads(raw) if raw else None
    except Exception:
        out["sentinel"] = None
    try:
        out["key_groups"] = _key_groups(r)
    except Exception as e:
        out["key_groups"] = {"error": str(e)[:200]}
    return out
