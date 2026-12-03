"""
backfill_bse_codes.py - fill missing BSE scrip codes in trendlyne_all_stocks_master.csv
from BSE's own recent filings.

Why: the master had a BSE code for only ~1,800 of ~6,200 rows (RELIANCE,
HDFCBANK, INFY ... had none), and the stock page's Announcements tab and the
concall agent's BSE source cannot query BSE for a stock without its code.

How: every "Result" and "Board Meeting" filing of the last --days (default 140,
two results seasons) is read through fetchers/bse_client, and each filing
company is matched to a master row the way the Results Watcher matches it: by
normalised company name, or by BSE security ID when the names agree too. A
BSE-only row whose Ticker is itself the scrip code matches on that. A row is
filled only when
  * its BSE Ticker is blank (an existing code is never changed),
  * every filing that matched it carries the same scrip code, and
  * no other row has, or would get, that code.
Anything failing those checks is reported, not written.

    venv/Scripts/python.exe tools/backfill_bse_codes.py              # dry run
    venv/Scripts/python.exe tools/backfill_bse_codes.py --write

--cache FILE keeps the fetched filings, so a dry run and the write that follows
read BSE once. Run it again after each results season: new listings arrive
without a BSE code.

ASCII-only output: the Windows console encodes with cp1252.
"""

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from calculations.results_watcher import _norm_name, _scrip_code, _security_id  # noqa: E402
from fetchers.bse_client import fetch_announcements  # noqa: E402
from fetchers.stock_master_updater import (  # noqa: E402
    MASTER_CSV_PATH, _read_master_rows, _write_master)

CATEGORIES = ("Result", "Board Meeting")
CHUNK_DAYS = 7  # BSE caps all-company queries at about a month; small chunks show progress
BIG_CAPS = ("RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "SBIN", "LT", "ITC", "TITAN",
            "KOTAKBANK", "HINDUNILVR", "BAJFINANCE", "ONGC", "BHARTIARTL", "AXISBANK",
            "MARUTI", "SUNPHARMA", "NTPC", "TATAMOTORS", "WIPRO", "ADANIENT")


def fetch_filings(days: int, cache_path: str = None) -> list:
    """Every filing in CATEGORIES over the last `days`, as slim dicts.

    With a cache file, each finished chunk is saved straight away and skipped
    on the next run, so an interrupted fetch resumes where it stopped.
    """
    chunks = {}
    if cache_path and os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            chunks = json.load(f).get("chunks", {})
        print(f"  resuming: {len(chunks)} chunk(s) already in {cache_path}", flush=True)

    end = datetime.now()
    start = end - timedelta(days=days)
    for category in CATEGORIES:
        lo = start
        while lo < end:
            hi = min(lo + timedelta(days=CHUNK_DAYS - 1), end)
            key = f"{category}|{lo:%Y-%m-%d}|{hi:%Y-%m-%d}"
            if key not in chunks:
                t0 = time.time()
                res = fetch_announcements(category=category, from_date=lo, to_date=hi,
                                          max_pages=500, context="bse code backfill")
                note = f" (INCOMPLETE: {res['error']})" if res["truncated"] else ""
                print(f"  {category:13s} {lo:%Y-%m-%d}..{hi:%Y-%m-%d}: {len(res['rows'])} filings, "
                      f"{res['pages']} pages via {res['route']} in {time.time() - t0:.0f}s{note}",
                      flush=True)
                chunks[key] = [{"SCRIP_CD": r.get("SCRIP_CD"), "SLONGNAME": r.get("SLONGNAME"),
                                "NSURL": r.get("NSURL")} for r in res["rows"]]
                if cache_path:
                    with open(cache_path, "w", encoding="utf-8") as f:
                        json.dump({"chunks": chunks}, f)
            lo = hi + timedelta(days=1)
    return [row for rows in chunks.values() for row in rows]


def plan(rows: list, filings: list) -> dict:
    """Decide which rows get which code. Pure: reads nothing, writes nothing."""
    existing = {}  # code -> ticker already holding it
    names = {}     # ticker -> normalised name
    by_name, ambiguous = {}, set()
    for row in rows:
        t = (row.get("Ticker") or "").strip().upper()
        if not t:
            continue
        code = _scrip_code(row.get("BSE Ticker"))
        if code:
            existing[code] = t
        n = _norm_name(row.get("Stock Name", ""))
        names[t] = n
        if n:
            if n in by_name and by_name[n] != t:
                ambiguous.add(n)
            by_name.setdefault(n, t)
    for n in ambiguous:
        by_name.pop(n, None)
    blank = {(r.get("Ticker") or "").strip().upper() for r in rows
             if not _scrip_code(r.get("BSE Ticker")) and (r.get("Ticker") or "").strip()}

    wants = defaultdict(lambda: defaultdict(set))  # ticker -> code -> {how}
    claims = defaultdict(set)                       # code -> {tickers}
    seen = set()
    for f in filings:
        code = _scrip_code(f.get("SCRIP_CD"))
        if not code or code in existing:
            continue
        bse_name = _norm_name(f.get("SLONGNAME") or "")
        sec = _security_id(f.get("NSURL") or "")
        key = (code, bse_name, sec)
        if key in seen:
            continue
        seen.add(key)

        hits = []
        t = by_name.get(bse_name)
        if t:
            hits.append((t, "name"))
        if sec and sec in names and names[sec] and bse_name and names[sec][:6] == bse_name[:6]:
            hits.append((sec, "security id"))
        if code.upper() in names:
            hits.append((code.upper(), "ticker is the code"))
        for t, how in hits:
            if t in blank:
                wants[t][code].add(how)
                claims[code].add(t)

    fills, conflicts = {}, []
    for t, codes in wants.items():
        if len(codes) > 1:
            conflicts.append(f"{t}: filings carry several codes {sorted(codes)}")
            continue
        code, how = next(iter(codes.items()))
        if len(claims[code]) > 1:
            conflicts.append(f"{t}: code {code} also matches {sorted(claims[code] - {t})}")
            continue
        fills[t] = (code, sorted(how))
    return {"fills": fills, "conflicts": sorted(conflicts), "blank": len(blank),
            "existing": len(existing)}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--days", type=int, default=140)
    ap.add_argument("--write", action="store_true", help="update the CSV (default: dry run)")
    ap.add_argument("--cache", help="JSON file to keep/reuse the fetched filings")
    ap.add_argument("--csv", default=MASTER_CSV_PATH)
    args = ap.parse_args()

    print(f"Reading BSE filings for the last {args.days} days...", flush=True)
    filings = fetch_filings(args.days, args.cache)
    print(f"{len(filings)} filings in total", flush=True)

    fieldnames, rows = _read_master_rows(args.csv)
    p = plan(rows, filings)
    fills = p["fills"]

    by_how = defaultdict(int)
    for _code, how in fills.values():
        by_how[" + ".join(how)] += 1
    print(f"\n{len(rows)} rows, {p['existing']} with a code, {p['blank']} without")
    print(f"{len(fills)} rows can be filled:")
    for how, n in sorted(by_how.items(), key=lambda x: -x[1]):
        print(f"  {n:5d}  matched by {how}")
    print(f"{len(p['conflicts'])} left blank because the evidence disagreed:")
    for line in p["conflicts"][:25]:
        print(f"  {line}")

    print("\nLarge caps:")
    for t in BIG_CAPS:
        held = next((_scrip_code(r.get("BSE Ticker")) for r in rows
                     if (r.get("Ticker") or "").strip().upper() == t), None)
        status = (f"already {held}" if held else
                  f"-> {fills[t][0]} ({' + '.join(fills[t][1])})" if t in fills else "NOT FOUND")
        print(f"  {t:12s} {status}")

    if not args.write:
        print("\nDry run: nothing written. Re-run with --write to update the CSV.")
        return

    changed = tidied = 0
    for row in rows:
        t = (row.get("Ticker") or "").strip().upper()
        raw = (row.get("BSE Ticker") or "").strip()
        if t in fills and not _scrip_code(raw):
            row["BSE Ticker"] = fills[t][0]
            changed += 1
        elif raw and raw != _scrip_code(raw):
            # '532540.0' (a pandas float) -> '532540'; BSE rejects the former.
            row["BSE Ticker"] = _scrip_code(raw)
            tidied += 1
    _write_master(args.csv, fieldnames, rows)
    print(f"\nWrote {changed} new BSE codes to {args.csv}; "
          f"rewrote {tidied} existing codes from '532540.0' to '532540' form")


if __name__ == "__main__":
    main()
