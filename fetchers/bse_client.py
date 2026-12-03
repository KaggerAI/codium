"""
bse_client.py - one client for BSE's corporate-announcements API.

Used by the Results Watcher (calculations/results_watcher.py), the stock page's
Announcements tab (handler.fetch_bse_announcements) and the concall agent's BSE
source (fetchers/bse_fetcher.py).

ENDPOINT: AnnSubCategoryGetData. BSE retired AnnGetData, which now fails even
from a browser on bseindia.com. Results come 50 rows to a page, newest first;
Table1[0].ROWCNT is the total across pages.

NETWORK: api.bseindia.com sits behind Akamai, which answers plain requests /
httpx / curl with 403 "Access Denied" whatever headers they send. Same approach
as analyst_reports/trendlyne_auth.py: curl_cffi impersonating Chrome, direct
first; on a block the request is retried through RESIDENTIAL_PROXY_URL, and the
proxy is then used straight away for 30 minutes.
BSE_PROXY_MODE = fallback (default) | always | off.
"""

import asyncio
import math
import os
import sys
import threading
import time
from datetime import date, datetime

ANN_API = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
PAGE_SIZE = 50
PROXY_STICKY_SECONDS = 30 * 60
IMPERSONATE = "chrome131"

# Sent as an XHR from the BSE site. A top-level navigation to the API is
# redirected to a "show interest" page, so the request must not look like one.
# No User-Agent: curl_cffi supplies one that matches its TLS fingerprint, and a
# hand-set UA that disagrees with it is exactly what a bot filter looks for.
_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://www.bseindia.com",
    "Referer": "https://www.bseindia.com/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
}

_TRANSIENT_MARKERS = ("(28)", "(35)", "(52)", "(56)", "(7)", "reset", "timed out", "Timeout")


class BseUnavailable(Exception):
    """Every route failed or was blocked."""


class BseBadRequest(BseUnavailable):
    """BSE rejected the query itself (HTTP 400). Not a block, so no proxy retry."""


_lock = threading.Lock()
_direct_blocked_until = 0.0
_net: dict = {}


def _log(msg: str) -> None:
    print(f"BSE_CLIENT: {msg}", file=sys.stderr)


def _proxies():
    url = os.environ.get("RESIDENTIAL_PROXY_URL")
    return {"http": url, "https": url} if url else None


def _proxy_mode() -> str:
    mode = (os.getenv("BSE_PROXY_MODE") or "fallback").strip().lower()
    return mode if mode in ("fallback", "always", "off") else "fallback"


def _routes() -> list:
    """Order to try: False = direct, True = via proxy."""
    mode = _proxy_mode()
    proxy_ok = bool(_proxies()) and mode != "off"
    if mode == "always" and proxy_ok:
        return [True]
    if proxy_ok and time.time() < _direct_blocked_until:
        return [True, False]
    return [False, True] if proxy_ok else [False]


def _new_session(use_proxy: bool):
    from curl_cffi import requests as cr
    return cr.Session(impersonate=IMPERSONATE, proxies=_proxies() if use_proxy else None)


def _ymd(d) -> str:
    if isinstance(d, (date, datetime)):
        return d.strftime("%Y%m%d")
    return str(d)


def _parse(resp):
    """(rows, total) from a response, or None when it is a block / not the API."""
    if resp.status_code != 200:
        return None
    text = resp.text or ""
    try:
        payload = resp.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        # An all-company query over more than about a month returns one blank
        # placeholder row instead of data; drop anything that isn't a filing.
        rows = [r for r in (payload.get("Table") or [])
                if isinstance(r, dict) and (r.get("NEWSID") or r.get("SCRIP_CD"))]
        t1 = payload.get("Table1") or []
        total = len(rows)
        if t1 and isinstance(t1[0], dict):
            try:
                total = int(t1[0].get("ROWCNT") or 0)
            except (TypeError, ValueError):
                pass
        return rows, total
    # BSE answers a bare JSON string ("No Record Found!") when there is nothing.
    if isinstance(payload, str) or text.strip().strip('"').lower().startswith("no record"):
        return [], 0
    return None  # HTML (Akamai page, challenge, redirect target): not the API


def _describe(resp) -> str:
    head = (resp.text or "")[:400]
    if "Access Denied" in head:
        return f"HTTP {resp.status_code} Access Denied"
    if 300 <= resp.status_code < 400:
        return f"HTTP {resp.status_code} redirect to {resp.headers.get('location', '?')}"
    return f"HTTP {resp.status_code} ({(resp.headers.get('content-type') or '?').split(';')[0]})"


def _get(session, params: dict, timeout: float, attempts: int = 3):
    """One GET, retried on transient network errors (resets, timeouts)."""
    attempts = max(1, attempts)
    for attempt in range(attempts):
        try:
            return session.get(ANN_API, params=params, headers=_HEADERS,
                               timeout=timeout, allow_redirects=False)
        except Exception as e:
            msg = str(e)
            if attempt < attempts - 1 and any(s in msg for s in _TRANSIENT_MARKERS):
                time.sleep(3 * (attempt + 1))
                continue
            raise


def _record_block(context: str, error: str, via_proxy: bool) -> None:
    global _direct_blocked_until
    with _lock:
        _net.update(last_blocked_at=time.time(), last_blocked_context=context,
                    last_blocked_route="proxy" if via_proxy else "direct",
                    last_blocked_error=error[:300])
        if not via_proxy and _proxies() and _proxy_mode() != "off":
            _direct_blocked_until = time.time() + PROXY_STICKY_SECONDS


def fetch_announcements(*, scrip: str = "", category: str = "-1", from_date, to_date,
                        max_pages: int = 20, timeout: float = 30.0, attempts: int = 3,
                        context: str = "announcements") -> dict:
    """
    Announcements between two dates (inclusive), every page up to max_pages.

    scrip: BSE scrip code, or "" for every company.
    category: BSE category name ("Result", "Board Meeting", ...) or "-1" for all.
    attempts: tries per request on transient network errors. Interactive
    callers pass 1 so a slow route can't hold up a page load.

    Returns {rows, total, pages, route, truncated, error}. `truncated` is True
    when a later page failed or max_pages cut the list short; `error` then says
    why. Raises BseUnavailable when the first page could not be fetched on any
    route.
    """
    scrip = str(scrip or "").strip()
    if scrip.endswith(".0"):
        scrip = scrip[:-2]  # a pandas-written float from the stock master
    params = {
        "pageno": 1,
        "strCat": category or "-1",
        "strPrevDate": _ymd(from_date),
        "strScrip": scrip,
        "strSearch": "P",
        "strToDate": _ymd(to_date),
        "strType": "C",
        "subcategory": "-1",
    }
    routes = _routes()
    errors = []

    for via_proxy in routes:
        route = "proxy" if via_proxy else "direct"
        try:
            session = _new_session(via_proxy)
            resp = _get(session, params, timeout, attempts)
        except Exception as e:
            err = f"{route}: {str(e)[:200]}"
            errors.append(err)
            _log(f"request failed ({context}): {err}")
            _record_block(context, err, via_proxy)
            continue

        parsed = _parse(resp)
        if parsed is None and resp.status_code == 400:
            # A malformed query fails the same way on every route; retrying it
            # through the proxy would only spend proxy traffic.
            raise BseBadRequest(f"{route}: BSE rejected the query (HTTP 400) "
                                f"for scrip={scrip!r} category={params['strCat']!r}")
        if parsed is None:
            err = f"{route}: {_describe(resp)}"
            errors.append(err)
            more = via_proxy is False and len(routes) > 1
            _log(f"request blocked ({context}): {err}" + ("; retrying via proxy" if more else ""))
            _record_block(context, err, via_proxy)
            continue

        rows, total = parsed
        seen = {r.get("NEWSID") for r in rows}
        pages, truncated, page_err = 1, False, None
        wanted = math.ceil(total / PAGE_SIZE) if total else 1

        # New filings arriving mid-walk push rows down a page, which can only
        # repeat a row (dropped by NEWSID), never skip one.
        while pages < min(wanted, max_pages):
            pages += 1
            try:
                page_resp = _get(session, {**params, "pageno": pages}, timeout, attempts)
                page = _parse(page_resp)
                if page is None:
                    page_err = f"page {pages}: {_describe(page_resp)}"
            except Exception as e:
                page, page_err = None, f"page {pages}: {str(e)[:200]}"
            if page is None:
                truncated = True
                _log(f"stopped early ({context}): {page_err}")
                break
            page_rows = page[0]
            if not page_rows:
                break
            for r in page_rows:
                if r.get("NEWSID") not in seen:
                    seen.add(r.get("NEWSID"))
                    rows.append(r)

        if wanted > max_pages:
            truncated = True
            page_err = page_err or f"{total} rows; only the first {max_pages} pages were read"

        with _lock:
            _net.update(last_route=route, last_ok_at=time.time(), last_ok_context=context)
        return {"rows": rows, "total": total, "pages": pages, "route": route,
                "truncated": truncated, "error": page_err}

    if not routes or (routes == [False] and not _proxies()):
        errors.append("RESIDENTIAL_PROXY_URL is not set, so there was no proxy route to try")
    raise BseUnavailable("; ".join(errors) or "no route available")


async def fetch_announcements_async(**kwargs) -> dict:
    return await asyncio.to_thread(fetch_announcements, **kwargs)


def network_status() -> dict:
    """Routing facts for the admin page."""
    now = time.time()
    with _lock:
        out = dict(_net)
    out.update(
        proxy_configured=bool(_proxies()),
        proxy_mode=_proxy_mode(),
        proxy_sticky_until=_direct_blocked_until if _direct_blocked_until > now else None,
    )
    return out
