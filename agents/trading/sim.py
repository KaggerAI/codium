"""
sim.py - a simulated broker with Dhan's methods, for dry runs of the whole flow (approve, place, fill, ledger).

State lives in the trading DB's settings (secret-free JSON): cash, holdings, orders. Holdings are priced at the market
(TradingView, up to 15 minutes late), like Dhan's last traded price. An order placed while the market is shut fills at
the next session's 9:15 price once the feed has it, or at its limit if the price only gets there later that day. An
order placed during the session fills at the price then (`ref`). One that never reaches its limit expires.
`fill_now=True` and the admin "Fill pending orders" button fill at once, at `ref` when the open isn't known yet.
"""

import datetime as dt
import json
import time

from agents.trading import etfs, store

KEY = "sim_state"


def _ist():
    return dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)


class Sim:
    name = "sim"

    def __init__(self):
        self._load()

    def _load(self):
        """Every change starts from the stored state: price lookups are slow, and another thread may have written."""
        r = store.q("SELECT v FROM settings WHERE k = ?", (KEY,), one=True)
        self.s = json.loads(r["v"]) if r else {"cash": 0.0, "holdings": {}, "orders": {}, "n": 0}

    def _save(self):
        store.run("INSERT INTO settings (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                  (KEY, json.dumps(self.s)))

    # --- setup (admin page / tests) ---------------------------------------------------------------------
    def reset(self, cash=0.0, holdings=None):
        """holdings: {symbol: {"qty", "avg_price", "ltp", "isin"}}"""
        self.s = {"cash": float(cash), "holdings": holdings or {}, "orders": {}, "n": 0}
        self._save()

    def add_cash(self, amount):
        self._load()
        self.s["cash"] += float(amount)
        self._save()

    # --- Dhan's methods ---------------------------------------------------------------------------------
    def quote(self, symbol):
        """The market price, or None when it can't be read."""
        return (etfs.prices([symbol], live=True).get(symbol.upper()) or {}).get("price")

    def holdings(self):
        # A holding whose price can't be read stays at its last fill.
        return [{"symbol": k, "security_id": "SIM-" + k, "isin": v.get("isin", "INF-SIM-" + k), "qty": int(v["qty"]),
                 "available_qty": int(v["qty"]), "t1_qty": 0, "avg_price": float(v["avg_price"]),
                 "ltp": float(self.quote(k) or v.get("ltp") or v["avg_price"])} for k, v in self.s["holdings"].items() if v["qty"] > 0]

    def funds(self):
        blocked = sum(o["qty"] * o["price"] for o in self.s["orders"].values()
                      if o["side"] == "BUY" and o["status"] == "PENDING")
        avail = self.s["cash"] - blocked
        return {"available": avail, "withdrawable": avail, "utilized": blocked, "raw": {}}

    def place(self, side, security_id, qty, price, amo=False, amo_time="OPEN", correlation_id=None, ref=None,
              symbol=None, fill_now=False):
        self._load()
        if side == "BUY" and qty * price > self.funds()["available"] + 1e-6:
            from agents.trading.dhan import DhanError
            raise DhanError("SIM-FUNDS", "insufficient funds: need %.0f, available %.0f" % (qty * price, self.funds()["available"]))
        sym = symbol or str(security_id).replace("SIM-", "")
        if side == "SELL" and self.s["holdings"].get(sym, {}).get("qty", 0) < qty:
            from agents.trading.dhan import DhanError
            raise DhanError("SIM-QTY", "not enough %s to sell" % sym)
        self.s["n"] += 1
        oid = "SIM%06d" % self.s["n"]
        session = None      # an order sent during the session is priced at `ref`
        if amo:
            d = _ist()
            day = d.date()
            if d.weekday() >= 5 or (d.hour, d.minute) >= (9, 15):
                day += dt.timedelta(days=1)
            while day.weekday() >= 5:
                day += dt.timedelta(days=1)
            session = day.isoformat()
        self.s["orders"][oid] = {"side": side, "symbol": sym, "qty": int(qty), "price": float(price),
                                 "ref": float(ref or price), "status": "PENDING", "filled": 0, "avg": 0.0,
                                 "correlation_id": correlation_id, "placed": time.time(), "session": session}
        self._save()
        if fill_now:
            self.fill(oid, force=True)
        return {"order_id": oid, "status": "PENDING"}

    def fill(self, oid, force=False):
        o = self.s["orders"][oid]
        if o["status"] != "PENDING":
            return
        bar = None
        if o["session"] and _ist().isoformat() >= o["session"] + "T09:15":
            bar = etfs.session(o["symbol"], dt.date.fromisoformat(o["session"]))
        if o["session"] and not bar and not force:
            return   # its session hasn't opened, or the feed doesn't have it yet
        bar = bar or {"open": o["ref"], "done": True}
        self._load()
        o = self.s["orders"][oid]
        if o["status"] != "PENDING":
            return
        # At the open if the limit allows it, else at the limit if the session trades through it.
        px, limit = None, o["price"]
        if "open" in bar:
            buy = o["side"] == "BUY"
            if bar["open"] <= limit if buy else bar["open"] >= limit:
                px = bar["open"]
            elif "low" in bar and (bar["low"] <= limit if buy else bar["high"] >= limit):
                px = limit
        if px is None:
            if bar["done"]:
                o["status"] = "EXPIRED"   # a day order lapses and frees its cash
                self._save()
            return
        h = self.s["holdings"].setdefault(o["symbol"], {"qty": 0, "avg_price": px, "ltp": px})
        if o["side"] == "BUY":
            cost = o["qty"] * px * 1.0007
            h["avg_price"] = (h["qty"] * h["avg_price"] + o["qty"] * px) / (h["qty"] + o["qty"])
            h["qty"] += o["qty"]
            self.s["cash"] -= cost
        else:
            h["qty"] -= o["qty"]
            self.s["cash"] += o["qty"] * px * (1 - 0.0006) - 15
        h["ltp"] = px
        o.update(status="TRADED", filled=o["qty"], avg=px)
        self._save()

    def fill_all(self):
        for oid in list(self.s["orders"]):
            self.fill(oid, force=True)

    def _maybe_fill(self, oid):
        o = self.s["orders"][oid]
        if o["session"] or time.time() - o["placed"] > 60:
            self.fill(oid)

    def order(self, oid):
        self._maybe_fill(oid)
        o = self.s["orders"][oid]
        return {"order_id": oid, "status": o["status"], "qty": o["qty"], "filled_qty": o["filled"],
                "avg_price": o["avg"], "error": None, "correlation_id": o["correlation_id"], "symbol": o["symbol"],
                "side": o["side"]}

    def orders(self):
        return [self.order(k) for k in self.s["orders"]]

    def cancel(self, oid):
        self._load()
        o = self.s["orders"].get(oid)
        if o and o["status"] == "PENDING":
            o["status"] = "CANCELLED"
            self._save()

    def get_ip(self):
        return {}

    def renew(self):
        return {}
