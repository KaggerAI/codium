"""
dhan.py - DhanHQ v2 REST client for one individual account (plain requests, no SDK).

From Dhan's docs (docs.dhanhq.co, export of 2026-11-25):
  * Every call sends the header access-token; the token lasts 24 hours. GET /v2/RenewToken (headers access-token,
    dhanClientId) renews an active token for another 24 hours; an expired one has to be generated again.
  * Getting a token: generate it on web.dhan.co (Profile > Trading & Data APIs), or the API key + secret consent flow:
    POST auth.dhan.co/app/generate-consent?client_id=.. (headers app_id, app_secret) -> consentAppId; the browser
    opens auth.dhan.co/login/consentApp-login?consentAppId=..; Dhan redirects to your redirect URL with ?tokenId=..;
    POST auth.dhan.co/app/consumeApp-consent?tokenId=.. (same headers) -> accessToken, expiryTime.
  * Placing, modifying and cancelling orders only works from a whitelisted static IP (two slots, locked 7 days after
    a change). Reads (holdings, funds, order book) work from anywhere.
  * Market quotes need the paid Data API plan, so prices here come from holdings (lastTradedPrice) or TradingView.
  * Errors: {"errorType", "errorCode", "errorMessage"}; DH-901 = token invalid or expired.
"""

import io
import os
import re
import time

import requests

BASE = "https://api.dhan.co/v2"
SANDBOX = "https://sandbox.dhan.co/v2"
AUTH = "https://auth.dhan.co"
SCRIP_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"


class DhanError(Exception):
    def __init__(self, code, message, status=None):
        super().__init__("%s: %s" % (code, message))
        self.code, self.message, self.status = code, message, status

    @property
    def auth(self):
        return self.code in ("DH-901", "807", "808", "809") or self.status == 401


def _raise(r):
    try:
        j = r.json()
    except Exception:
        j = {}
    code = j.get("errorCode") or j.get("errorType") or "HTTP %d" % r.status_code
    msg = j.get("errorMessage") or j.get("message") or r.text[:200]
    raise DhanError(code, msg, r.status_code)


class Dhan:
    name = "dhan"

    def __init__(self, token, client_id, base=BASE, timeout=20):
        self.token, self.client_id, self.base, self.timeout = token, str(client_id or ""), base, timeout

    def _req(self, method, path, body=None, headers=None):
        h = {"access-token": self.token, "Accept": "application/json", "Content-Type": "application/json"}
        if self.client_id:
            h["client-id"] = self.client_id
        h.update(headers or {})
        r = requests.request(method, self.base + path, json=body, headers=h, timeout=self.timeout)
        if r.status_code >= 400:
            _raise(r)
        if not r.content:
            return None
        try:
            return r.json()
        except Exception:
            return None

    # --- account -----------------------------------------------------------------------------------------
    def profile(self):
        return self._req("GET", "/profile")

    def renew(self):
        """A fresh 24-hour token for an active one: {accessToken, expiryTime, givenPowerOfAttorney, ...}."""
        return self._req("GET", "/RenewToken", headers={"dhanClientId": self.client_id})

    def holdings(self):
        try:
            rows = self._req("GET", "/holdings") or []
        except DhanError as e:
            if "no holding" in (e.message or "").lower():   # Dhan answers an empty demat with an error
                return []
            raise
        out = []
        for h in rows if isinstance(rows, list) else []:
            out.append({"symbol": h.get("tradingSymbol"), "security_id": str(h.get("securityId") or ""),
                        "isin": h.get("isin") or "", "qty": int(h.get("totalQty") or 0),
                        "available_qty": int(h.get("availableQty") or 0), "t1_qty": int(h.get("t1Qty") or 0),
                        "avg_price": float(h.get("avgCostPrice") or 0), "ltp": float(h.get("lastTradedPrice") or 0)})
        return out

    def funds(self):
        f = self._req("GET", "/fundlimit") or {}
        avail = f.get("availabelBalance", f.get("availableBalance"))   # Dhan's own spelling is availabelBalance
        return {"available": float(avail or 0), "withdrawable": float(f.get("withdrawableBalance") or 0),
                "utilized": float(f.get("utilizedAmount") or 0), "raw": f}

    def get_ip(self):
        return self._req("GET", "/ip/getIP") or {}

    def edis_status(self, isin="ALL"):
        return self._req("GET", "/edis/inquire/%s" % isin)

    # --- orders ------------------------------------------------------------------------------------------
    def place(self, side, security_id, qty, price, amo=False, amo_time="OPEN", correlation_id=None):
        body = {"dhanClientId": self.client_id, "transactionType": side, "exchangeSegment": "NSE_EQ",
                "productType": "CNC", "orderType": "LIMIT", "validity": "DAY", "securityId": str(security_id),
                "quantity": int(qty), "price": round(float(price), 2), "afterMarketOrder": bool(amo)}
        if amo:
            body["amoTime"] = amo_time
        if correlation_id:
            body["correlationId"] = correlation_id[:30]
        r = self._req("POST", "/orders", body) or {}
        return {"order_id": str(r.get("orderId") or ""), "status": r.get("orderStatus")}

    def order(self, order_id):
        return _order(self._req("GET", "/orders/%s" % order_id) or {})

    def order_by_correlation(self, correlation_id):
        r = self._req("GET", "/orders/external/%s" % correlation_id)
        if isinstance(r, list):
            r = r[0] if r else {}
        return _order(r or {})

    def orders(self):
        return [_order(o) for o in (self._req("GET", "/orders") or [])]

    def cancel(self, order_id):
        return self._req("DELETE", "/orders/%s" % order_id)


def _order(o):
    if isinstance(o, list):
        o = o[0] if o else {}
    return {"order_id": str(o.get("orderId") or ""), "status": o.get("orderStatus"), "qty": int(o.get("quantity") or 0),
            "filled_qty": int(o.get("filledQty") or 0), "avg_price": float(o.get("averageTradedPrice") or 0),
            "error": o.get("omsErrorDescription") or None, "correlation_id": o.get("correlationId"),
            "symbol": o.get("tradingSymbol"), "side": o.get("transactionType")}


# Order statuses that will not change any more
FINAL = {"TRADED", "REJECTED", "CANCELLED", "EXPIRED", "CLOSED"}


# ---------------------------------------------------------------------------
# consent flow (API key + secret)
# ---------------------------------------------------------------------------

def generate_consent(app_id, app_secret, client_id):
    r = requests.post("%s/app/generate-consent" % AUTH, params={"client_id": client_id},
                      headers={"app_id": app_id, "app_secret": app_secret}, timeout=20)
    if r.status_code >= 400:
        _raise(r)
    j = r.json()
    if not j.get("consentAppId"):
        raise DhanError("consent", "Dhan returned no consentAppId: %s" % str(j)[:200])
    return j["consentAppId"]


def login_url(consent_id):
    return "%s/login/consentApp-login?consentAppId=%s" % (AUTH, consent_id)


def consume_consent(app_id, app_secret, token_id):
    r = requests.post("%s/app/consumeApp-consent" % AUTH, params={"tokenId": token_id},
                      headers={"app_id": app_id, "app_secret": app_secret}, timeout=20)
    if r.status_code >= 400:
        _raise(r)
    return r.json()


def token_expiry(token):
    """Expiry (epoch seconds) read from the JWT, or None."""
    import base64
    import json
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return float(json.loads(base64.urlsafe_b64decode(part)).get("exp"))
    except Exception:
        return None


def parse_expiry(text):
    """Dhan's expiryTime ("2025-01-01T09:00:00.000", IST) -> epoch seconds."""
    import datetime as dt
    try:
        d = dt.datetime.fromisoformat(str(text)[:19])
        return (d - dt.timedelta(hours=5, minutes=30)).replace(tzinfo=dt.timezone.utc).timestamp()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# scrip master: NSE equity-segment symbol -> security id, ISIN, tick size
# ---------------------------------------------------------------------------

_SCRIP = {"at": 0, "map": None}


def _scrip_path():
    from agents.trading.store import DB_PATH
    return os.path.join(os.path.dirname(DB_PATH), "dhan_scrip_master.csv")


def scrip_map(max_age_days=3, log=print):
    """{trading symbol: {"security_id", "tick", "isin"}} for NSE cash-segment instruments."""
    if _SCRIP["map"] is not None and time.time() - _SCRIP["at"] < 3600:
        return _SCRIP["map"]
    import pandas as pd
    path = _scrip_path()
    if not os.path.exists(path) or time.time() - os.path.getmtime(path) > max_age_days * 86400:
        try:
            r = requests.get(SCRIP_URL, timeout=120)
            r.raise_for_status()
            with open(path, "wb") as f:
                f.write(r.content)
        except Exception as e:
            log("scrip master download failed: %s" % e)
            if not os.path.exists(path):
                return {}
    head = pd.read_csv(path, nrows=0).columns
    pick = lambda *names: next((c for c in head if c in names), None)
    col = {"exch": pick("SEM_EXM_EXCH_ID", "EXCH_ID"), "seg": pick("SEM_SEGMENT", "SEGMENT"),
           "id": pick("SEM_SMST_SECURITY_ID", "SECURITY_ID"), "sym": pick("SEM_TRADING_SYMBOL", "SYMBOL_NAME"),
           "tick": pick("SEM_TICK_SIZE", "TICK_SIZE"), "isin": pick("ISIN", "SEM_ISIN")}
    if not (col["exch"] and col["id"] and col["sym"]):
        log("scrip master columns not recognised: %s" % list(head)[:20])
        return {}
    df = pd.read_csv(path, usecols=[c for c in col.values() if c], dtype=str, low_memory=False)
    df = df[df[col["exch"]] == "NSE"]
    if col["seg"]:
        df = df[df[col["seg"]] == "E"]
    out = {}
    for _, r in df.iterrows():
        sym = str(r[col["sym"]]).strip().upper()
        tick = r[col["tick"]] if col["tick"] else None
        try:
            tick = float(tick)
            tick = tick / 100 if tick >= 1 else tick   # some masters give the tick in paise
        except Exception:
            tick = 0.01
        out[sym] = {"security_id": str(r[col["id"]]).split(".")[0], "tick": tick or 0.01,
                    "isin": str(r[col["isin"]]) if col["isin"] and isinstance(r[col["isin"]], str) else ""}
    _SCRIP.update(at=time.time(), map=out)
    return out


def instrument(symbol, log=print):
    return scrip_map(log=log).get(re.sub(r"-EQ$", "", str(symbol).upper()))
