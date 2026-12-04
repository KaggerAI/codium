"""
Quarterly Results Watcher - finds companies that have just published quarterly
results and refreshes their light cache (stock_analysis_{TICKER}), so the next
open shows the new quarter straight away.

Called at 8:00 AM and 5:00 PM IST by the scheduler in handler.py.

DETECTION, in order of preference
  1. BSE: every "Result" filing of the last LOOKBACK_DAYS, through
     fetchers/bse_client (which routes via RESIDENTIAL_PROXY_URL when BSE blocks
     the server). A filing is matched to an NSE ticker by BSE scrip code, then
     by company name, then by BSE security ID: the stock master has no BSE code
     for many large caps (RELIANCE, HDFCBANK, INFY ...).
  2. Screener, only when BSE could not be reached: probe the live latest-quarter
     header of cached tickers whose cached results are behind. Capped per cycle,
     least recently probed first, so successive cycles cover the whole cache.

WHEN A TICKER IS REFRESHED
  Only while its cached latest quarter is behind the most recently ended
  quarter. A refresh that ran before Screener had the new numbers therefore
  gets retried next cycle, at most MAX_ATTEMPTS_PER_QUARTER times, and a ticker
  already showing the latest quarter is never refreshed again.
"""

import asyncio
import csv
import json
import pickle
import re
import threading
import time
import traceback
import zlib
from datetime import datetime, timedelta
from typing import Dict, List, Optional

# -- Tunables ---------------------------------------------------------------
LOOKBACK_DAYS = 2                 # covers a missed run (restart, deploy)
BSE_MAX_PAGES = 40                # 50 rows a page; a peak 2-day window is ~26
MAX_ATTEMPTS_PER_QUARTER = 3      # per ticker, per quarter
SCREENER_MAX_PROBES = 150         # fallback only; ~1.5s gap + fetch time each
SCREENER_PROBE_GAP_SECONDS = 1.5  # Screener.in politeness
HISTORY_LENGTH = 14               # one week of runs at two a day

LAST_RUN_KEY = "results_watcher_last_run"
HISTORY_KEY = "results_watcher_history"
PROBED_AT_KEY = "results_watcher:probed_at"        # hash ticker -> epoch
ATTEMPTS_KEY = "results_watcher:attempts:{ticker}:{quarter}"
LOCK_KEY = "results_watcher:lock"

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_CYCLE_LOCK = threading.Lock()


def _ist_now() -> datetime:
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


# =====================================================================
# QUARTERS
# =====================================================================
def latest_ended_quarter(today: datetime) -> str:
    """'Sep 2026' for any day in Oct-Dec 2026, in Screener's header format."""
    m, y = today.month, today.year
    if m <= 3:
        return f"Dec {y - 1}"
    if m <= 6:
        return f"Mar {y}"
    if m <= 9:
        return f"Jun {y}"
    return f"Sep {y}"


def _quarter_key(label) -> Optional[tuple]:
    """'Sep 2026' -> (2026, 9); None when it isn't a month-year header."""
    m = re.match(r"\s*([A-Za-z]{3})[A-Za-z]*\s+(\d{4})", str(label or ""))
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return int(m.group(2)), _MONTHS[m.group(1).lower()]


def _is_behind(cached_q, expected_q) -> bool:
    """True when the cache does not yet show the latest ended quarter."""
    have, want = _quarter_key(cached_q), _quarter_key(expected_q)
    if not have or not want:
        return True  # no quarterly table in the cache: a refresh can only help
    return have < want


# =====================================================================
# CACHE
# =====================================================================
def get_cached_tickers(redis_client) -> List[str]:
    """Scan Redis for all stock_analysis_* keys -> list of ticker strings."""
    cached = []
    if not redis_client:
        return cached
    try:
        cursor = 0
        while True:
            cursor, keys = redis_client.scan(cursor, match="stock_analysis_*", count=200)
            for key in keys:
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                ticker = key.replace("stock_analysis_", "")
                if ticker:
                    cached.append(ticker)
            if cursor == 0:
                break
    except Exception as e:
        print(f"RESULTS_WATCHER: Redis scan failed: {e}")
    return cached


def read_cached_quarter(redis_client, ticker: str) -> tuple:
    """(latest quarter header, is_consolidated) from the cached payload.

    Reads the header exactly the way /analyze's smart-refresh check does, so
    the two always agree. ('', False) when there is no usable payload.
    """
    try:
        raw = redis_client.get(f"stock_analysis_{ticker}")
    except Exception:
        return "", False
    if not raw:
        return "", False
    data = None
    try:
        data = pickle.loads(zlib.decompress(raw))
    except Exception:
        try:
            data = pickle.loads(raw)
        except Exception:
            return "", False
    if not isinstance(data, dict):
        return "", False
    consolidated = bool(data.get("is_consolidated", False))
    try:
        q_json = (data.get("fundamentals") or {}).get("Quarterly Results")
        if not q_json:
            return "", consolidated
        # Quarter labels only: an entry holding some other table under this
        # name (the pre-Dec-2026 pre-cache bug) then reads as '' -> behind.
        headers = [str(h).strip() for h in json.loads(q_json).get("index", [])
                   if _quarter_key(str(h).strip())]
        return (headers[-1] if headers else ""), consolidated
    except Exception:
        return "", consolidated


# =====================================================================
# STOCK MASTER -> lookup tables
# =====================================================================
def _norm_name(name: str) -> str:
    """Lowercase, alnum only, no trailing 'limited'/'ltd'.

    Same rule as agents.live_concall._norm_company_name, copied so this module
    doesn't import that one's Flask/Gemini dependencies.
    """
    # BSE says "The Phoenix Mills Ltd" where the stock master says "Phoenix
    # Mills Ltd" (and sometimes the other way round). Whole word only, so
    # "Thermax" stays "thermax".
    s = re.sub(r"^\s*the\s+", "", (name or "").lower())
    s = re.sub(r"[^a-z0-9]", "", s)
    for suf in ("limited", "ltd"):
        if s.endswith(suf):
            s = s[: -len(suf)]
    return s


def _scrip_code(value) -> str:
    """'532540', 532540, '532540.0' -> '532540'."""
    s = str(value or "").strip()
    return s[:-2] if s.endswith(".0") else s


def load_master(csv_path: str = "trendlyne_all_stocks_master.csv") -> dict:
    """Lookup tables for matching BSE filings to NSE tickers."""
    by_scrip, by_name, names = {}, {}, {}
    ambiguous = set()
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                nse = str(row.get("Ticker", "")).strip().upper()
                if not nse:
                    continue
                name = _norm_name(row.get("Stock Name", ""))
                names[nse] = name
                bse = _scrip_code(row.get("BSE Ticker", ""))
                if bse:
                    by_scrip[bse] = nse
                if name:
                    if name in by_name and by_name[name] != nse:
                        ambiguous.add(name)
                    by_name.setdefault(name, nse)
    except Exception as e:
        print(f"RESULTS_WATCHER: Failed to load CSV: {e}")
    for name in ambiguous:
        by_name.pop(name, None)  # never guess between two listings
    print(f"RESULTS_WATCHER: stock master -> {len(names)} tickers, "
          f"{len(by_scrip)} BSE codes, {len(by_name)} unique names")
    return {"by_scrip": by_scrip, "by_name": by_name, "names": names}


def _security_id(nsurl: str) -> str:
    """'.../stock-share-price/ashok-leyland-ltd/ashokley/500477/' -> 'ASHOKLEY'."""
    parts = [p for p in str(nsurl or "").split("/") if p]
    return parts[-2].upper() if len(parts) >= 2 else ""


def match_filing(filing: dict, master: dict) -> str:
    """NSE ticker for a BSE filing, or ''."""
    scrip = _scrip_code(filing.get("SCRIP_CD"))
    ticker = master["by_scrip"].get(scrip)
    if ticker:
        return ticker

    bse_name = _norm_name(filing.get("SLONGNAME", ""))
    ticker = master["by_name"].get(bse_name)
    if ticker:
        return ticker

    # BSE security IDs often equal the NSE symbol (ASHOKLEY, RELIANCE). Accept
    # one only when the names agree too, so an unrelated company that happens
    # to share a short symbol can't be picked up.
    sec = _security_id(filing.get("NSURL", ""))
    if sec and sec in master["names"]:
        ours = master["names"][sec]
        if ours and bse_name and (ours[:6] == bse_name[:6]):
            return sec
    return ""


# =====================================================================
# DETECTION
# =====================================================================
def _filing_time(filing: dict) -> str:
    return str(filing.get("NEWS_DT") or filing.get("DT_TM") or "")


def _is_results_outcome(filing: dict) -> bool:
    """A board-meeting outcome that carries financial results.

    Many companies (HDFC Bank among them) file results only as the outcome of
    the board meeting that approved them, never under the "Result" category.
    """
    sub = str(filing.get("SUBCATNAME") or "").lower()
    text = f"{filing.get('HEADLINE') or ''} {filing.get('NEWSSUB') or ''}".lower()
    return "outcome" in sub and "result" in text


# (BSE category, row filter) - every source that announces quarterly results.
BSE_SOURCES = (
    ("Result", None),
    ("Board Meeting", _is_results_outcome),
)


def detect_via_bse(master: dict, now_ist: datetime) -> dict:
    """Tickers with a results filing in the lookback window, oldest filing first.

    Raises fetchers.bse_client.BseUnavailable when BSE can't be reached at all.
    If only a later source fails, the result is marked truncated instead.
    """
    from fetchers.bse_client import BseUnavailable, fetch_announcements

    rows, routes, pages, notes = [], set(), 0, []
    for i, (category, keep) in enumerate(BSE_SOURCES):
        try:
            res = fetch_announcements(
                category=category,
                from_date=now_ist - timedelta(days=LOOKBACK_DAYS),
                to_date=now_ist,
                max_pages=BSE_MAX_PAGES,
                context=f"results watcher ({category})",
            )
        except BseUnavailable as e:
            if i == 0:
                raise
            notes.append(f"{category}: {e}")
            continue
        routes.add(res["route"])
        pages += res["pages"]
        if res["truncated"]:
            notes.append(f"{category}: {res['error']}")
        rows.extend(r for r in res["rows"] if keep is None or keep(r))

    first_filed: Dict[str, str] = {}
    unmatched = set()
    for filing in rows:
        ticker = match_filing(filing, master)
        if not ticker:
            unmatched.add(_scrip_code(filing.get("SCRIP_CD")))
            continue
        when = _filing_time(filing)
        if ticker not in first_filed or when < first_filed[ticker]:
            first_filed[ticker] = when

    tickers = sorted(first_filed, key=lambda t: (first_filed[t], t))
    route = "/".join(sorted(routes))
    print(f"RESULTS_WATCHER: BSE via {route}: {len(rows)} results filings "
          f"({pages} page(s)), {len(tickers)} matched to NSE tickers, "
          f"{len(unmatched)} companies not in the stock master")
    if notes:
        print(f"RESULTS_WATCHER: WARNING - BSE list incomplete: {'; '.join(notes)}")
    return {
        "tickers": tickers,
        "route": route,
        "filings": len(rows),
        "pages": pages,
        "truncated": bool(notes),
        "error": "; ".join(notes) or None,
        "unmatched_companies": len(unmatched),
    }


def _probe_live_quarter(ticker: str, consolidated: bool) -> str:
    """Live Screener latest-quarter header; '' means unknown, never 'new'."""
    try:
        from fetchers.screener_fetcher import fetch_latest_quarter_header_async
        return asyncio.run(fetch_latest_quarter_header_async(ticker, consolidated=consolidated)) or ""
    except Exception as e:
        print(f"RESULTS_WATCHER: Screener probe failed for {ticker}: {e}")
        return ""


def detect_via_screener(redis_client, candidates: Dict[str, tuple],
                        max_probes: int = SCREENER_MAX_PROBES,
                        probe_fn=_probe_live_quarter) -> dict:
    """Probe Screener for tickers whose cache is behind; return the ones that moved.

    candidates: {ticker: (cached_quarter, is_consolidated)}
    """
    probed_at = {}
    if redis_client:
        try:
            raw = redis_client.hgetall(PROBED_AT_KEY) or {}
            probed_at = {(k.decode() if isinstance(k, bytes) else k): float(v)
                         for k, v in raw.items()}
        except Exception as e:
            print(f"RESULTS_WATCHER: could not read probe history: {e}")

    order = sorted(candidates, key=lambda t: (probed_at.get(t, 0.0), t))
    batch = order[:max_probes]
    print(f"RESULTS_WATCHER: Screener fallback probing {len(batch)} of "
          f"{len(order)} cached ticker(s) that are behind")

    moved, failed = [], []
    for i, ticker in enumerate(batch):
        if i:
            time.sleep(SCREENER_PROBE_GAP_SECONDS)
        cached_q, consolidated = candidates[ticker]
        live = probe_fn(ticker, consolidated)
        if not live:
            failed.append(ticker)
        elif live != cached_q:
            print(f"RESULTS_WATCHER: {ticker} Screener shows {live} (cached {cached_q or 'none'})")
            moved.append(ticker)
        if redis_client and live:
            try:
                redis_client.hset(PROBED_AT_KEY, ticker, time.time())
            except Exception:
                pass

    return {"tickers": moved, "candidates": len(order), "probed": len(batch),
            "probe_failed": len(failed), "remaining": max(0, len(order) - len(batch))}


# =====================================================================
# ORCHESTRATOR
# =====================================================================
def _attempts_used(redis_client, ticker: str, quarter: str) -> int:
    if not redis_client:
        return 0
    try:
        raw = redis_client.get(ATTEMPTS_KEY.format(ticker=ticker, quarter=quarter.replace(" ", "")))
        return int(raw or 0)
    except Exception:
        return 0


def _count_attempt(redis_client, ticker: str, quarter: str) -> None:
    if not redis_client:
        return
    key = ATTEMPTS_KEY.format(ticker=ticker, quarter=quarter.replace(" ", ""))
    try:
        redis_client.incr(key)
        redis_client.expire(key, 120 * 86400)  # outlives the quarter's results season
    except Exception:
        pass


def run_results_watch_cycle(
    redis_client,
    run_batch_precache_fn,
    csv_path: str = "trendlyne_all_stocks_master.csv",
    max_refresh_per_cycle: int = 50,
    exclude_tickers=None,
    trigger: str = "schedule",
):
    """
    One pass: detect new results, then light-refresh the cached tickers that
    are behind. Never raises; the outcome is in results_watcher_last_run.

    exclude_tickers: tickers this cycle must not touch. Used for watchlist
    tickers, which the watchlist warmer refreshes through the FULL /analyze path.
    run_batch_precache_fn writes a light cache (no peer comparison, no ai_scores,
    company_name left as the ticker), so refreshing them here would overwrite a
    good full payload with a degraded one and make those panels slow again.
    """
    if not _CYCLE_LOCK.acquire(blocking=False):
        print("RESULTS_WATCHER: a cycle is already running - skipping this one")
        return None
    if redis_client:
        try:
            if not redis_client.set(LOCK_KEY, str(time.time()), nx=True, ex=3 * 3600):
                print("RESULTS_WATCHER: another instance holds the cycle lock - skipping")
                _CYCLE_LOCK.release()
                return None
        except Exception:
            pass  # never skip a cycle just because the lock call failed

    started = time.time()
    now_ist = _ist_now()
    expected_q = latest_ended_quarter(now_ist)
    summary = {
        "timestamp": now_ist.isoformat(),
        "trigger": trigger,
        "expected_quarter": expected_q,
        "method": None,
        "status": "running",
        "error": None,
        "bse": None,
        "screener": None,
        "cached_count": 0,
        "stale_count": 0,
        "stale_tickers": [],
        "refreshed": [],
        "deferred": [],
        "already_current": 0,
        "gave_up": [],
        "watchlist_handed_off": 0,
    }
    print(f"\n{'=' * 60}\nRESULTS_WATCHER: Starting cycle at "
          f"{now_ist.strftime('%Y-%m-%d %H:%M IST')} (latest ended quarter {expected_q})\n{'=' * 60}")

    try:
        _run_cycle(redis_client, run_batch_precache_fn, csv_path, max_refresh_per_cycle,
                   exclude_tickers, now_ist, expected_q, summary)
    except Exception as e:
        summary["status"] = "failed"
        summary["error"] = f"cycle crashed: {e}"
        print(f"RESULTS_WATCHER: cycle crashed: {e}")
        traceback.print_exc()
    finally:
        summary["duration_seconds"] = int(time.time() - started)
        summary["finished_at"] = _ist_now().isoformat()
        _log_run_summary(redis_client, summary)
        if redis_client:
            try:
                redis_client.delete(LOCK_KEY)
            except Exception:
                pass
        _CYCLE_LOCK.release()
        print(f"RESULTS_WATCHER: cycle {summary['status']} via {summary['method']} in "
              f"{summary['duration_seconds']}s - refreshed {len(summary['refreshed'])}"
              + (f" (error: {summary['error']})" if summary["error"] else "")
              + f"\n{'=' * 60}\n")
    return summary


def _run_cycle(redis_client, run_batch_precache_fn, csv_path, max_refresh,
               exclude_tickers, now_ist, expected_q, summary):
    from fetchers.bse_client import BseUnavailable

    cached = sorted(set(get_cached_tickers(redis_client)))
    summary["cached_count"] = len(cached)
    print(f"RESULTS_WATCHER: {len(cached)} tickers in the light cache")
    if not cached:
        summary.update(status="completed", method="none",
                       error=None if redis_client else "no Redis client")
        return
    cached_set = set(cached)
    excluded = {str(t).upper() for t in (exclude_tickers or set())}

    # -- 1. Detect: BSE first, Screener when BSE can't be reached --------
    detected: List[str] = []
    master = load_master(csv_path)
    try:
        bse = detect_via_bse(master, now_ist)
        detected = [t for t in bse["tickers"] if t in cached_set]
        summary["bse"] = {k: v for k, v in bse.items() if k != "tickers"}
        summary["bse"].update(matched=len(bse["tickers"]), cached_matches=len(detected))
        summary["method"] = "bse"
        if bse["truncated"]:
            summary["error"] = f"BSE list incomplete: {bse['error']}"
    except BseUnavailable as e:
        summary["error"] = f"BSE unavailable: {e}"
        print(f"RESULTS_WATCHER: BSE unavailable ({e}) - falling back to Screener")
        summary["method"] = "screener_fallback"

    if summary["method"] == "screener_fallback":
        candidates = {}
        for ticker in cached:
            if ticker.upper() in excluded:
                continue
            cached_q, consolidated = read_cached_quarter(redis_client, ticker)
            if _is_behind(cached_q, expected_q):
                candidates[ticker] = (cached_q, consolidated)
        scr = detect_via_screener(redis_client, candidates)
        detected = scr["tickers"]
        summary["screener"] = {k: v for k, v in scr.items() if k != "tickers"}
        summary["screener"]["moved"] = len(detected)

    # -- 2. Watchlist tickers go to the warmer (full /analyze path) -------
    handed_off = [t for t in detected if t.upper() in excluded]
    if handed_off:
        detected = [t for t in detected if t.upper() not in excluded]
        summary["watchlist_handed_off"] = len(handed_off)
        print(f"RESULTS_WATCHER: {len(handed_off)} watchlist ticker(s) left to the "
              f"watchlist warmer (full refresh): {', '.join(sorted(handed_off)[:20])}")

    # -- 3. Keep only caches that are still behind, within the retry cap --
    stale = []
    for ticker in detected:
        cached_q, _ = read_cached_quarter(redis_client, ticker)
        if not _is_behind(cached_q, expected_q):
            summary["already_current"] += 1
            continue
        if _attempts_used(redis_client, ticker, expected_q) >= MAX_ATTEMPTS_PER_QUARTER:
            summary["gave_up"].append(ticker)
            continue
        stale.append(ticker)

    summary["stale_count"] = len(stale)
    summary["stale_tickers"] = stale[:100]
    if summary["already_current"]:
        print(f"RESULTS_WATCHER: {summary['already_current']} already show {expected_q} - skipped")
    if summary["gave_up"]:
        print(f"RESULTS_WATCHER: {len(summary['gave_up'])} still behind after "
              f"{MAX_ATTEMPTS_PER_QUARTER} refreshes - not retrying: "
              f"{', '.join(summary['gave_up'][:20])}")

    # -- 4. Refresh ------------------------------------------------------
    batch = stale[:max_refresh]
    summary["deferred"] = stale[max_refresh:][:100]
    if batch:
        if len(stale) > max_refresh:
            print(f"RESULTS_WATCHER: WARNING - capped at {max_refresh} "
                  f"(total stale: {len(stale)}); the rest next cycle")
        print(f"RESULTS_WATCHER: [REFRESH] {', '.join(batch)}")
        for ticker in batch:
            _count_attempt(redis_client, ticker, expected_q)
        job_id = f"auto_{now_ist.strftime('%Y%m%d_%H%M')}"
        run_batch_precache_fn(job_id, batch)
        summary["refreshed"] = batch
    else:
        print("RESULTS_WATCHER: [OK] nothing to refresh")

    if summary["status"] == "running":
        if summary["method"] == "screener_fallback":
            summary["status"] = "fallback"
        elif (summary["bse"] or {}).get("truncated"):
            summary["status"] = "partial"
        else:
            summary["status"] = "completed"


def _log_run_summary(redis_client, summary: dict) -> None:
    """Persist the run for the admin page: latest run plus a short history."""
    if not redis_client:
        return
    try:
        payload = json.dumps(summary, default=str)
        redis_client.setex(LAST_RUN_KEY, 3 * 86400, payload)
        redis_client.lpush(HISTORY_KEY, payload)
        redis_client.ltrim(HISTORY_KEY, 0, HISTORY_LENGTH - 1)
        redis_client.expire(HISTORY_KEY, 30 * 86400)
    except Exception as e:
        print(f"RESULTS_WATCHER: could not save run summary: {e}")


def load_run_history(redis_client) -> list:
    if not redis_client:
        return []
    try:
        out = []
        for raw in redis_client.lrange(HISTORY_KEY, 0, HISTORY_LENGTH - 1) or []:
            try:
                out.append(json.loads(raw))
            except Exception:
                pass
        return out
    except Exception:
        return []
