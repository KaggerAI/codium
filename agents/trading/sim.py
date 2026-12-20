"""
sim.py - a simulated broker with Dhan's methods, for dry runs of the whole flow (approve, place, fill, ledger).

State lives in the trading DB's settings (secret-free JSON): cash, holdings, orders. A placed order fills at its
reference price (the price it was sized at) once its session's open (09:15 IST) has passed, if the limit allows;
`fill_now=True` fills at once (tests and the admin "simulate fills" button).
"""

import json
import time

from agents.trading import store

KEY = "sim_state"


def _ist():
    import datetime as dt
    return dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)


class Sim:
    name = "sim"

    def __init__(self):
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
        self.s["cash"] += float(amount)
        self._save()

    # --- Dhan's methods ---------------------------------------------------------------------------------
    def holdings(self):
        return [{"symbol": k, "security_id": "SIM-" + k, "isin": v.get("isin", "INF-SIM-" + k), "qty": int(v["qty"]),
                 "available_qty": int(v["qty"]), "t1_qty": 0, "avg_price": float(v["avg_price"]),
                 "ltp": float(v.get("ltp") or v["avg_price"])} for k, v in self.s["holdings"].items() if v["qty"] > 0]

    def funds(self):
        blocked = sum(o["qty"] * o["price"] for o in self.s["orders"].values()
                      if o["side"] == "BUY" and o["status"] == "PENDING")
        avail = self.s["cash"] - blocked
        return {"available": avail, "withdrawable": avail, "utilized": blocked, "raw": {}}

    def place(self, side, security_id, qty, price, amo=False, amo_time="OPEN", correlation_id=None, ref=None,
              symbol=None, fill_now=False):
        if side == "BUY" and qty * price > self.funds()["available"] + 1e-6:
            from agents.trading.dhan import DhanError
            raise DhanError("SIM-FUNDS", "insufficient funds: need %.0f, available %.0f" % (qty * price, self.funds()["available"]))
        sym = symbol or str(security_id).replace("SIM-", "")
        if side == "SELL" and self.s["holdings"].get(sym, {}).get("qty", 0) < qty:
            from agents.trading.dhan import DhanError
            raise DhanError("SIM-QTY", "not enough %s to sell" % sym)
        self.s["n"] += 1
        oid = "SIM%06d" % self.s["n"]
        d = _ist()
        session = d.date().isoformat() if (d.weekday() < 5 and d.hour < 15) else None
        self.s["orders"][oid] = {"side": side, "symbol": sym, "qty": int(qty), "price": float(price),
                                 "ref": float(ref or price), "status": "PENDING", "filled": 0, "avg": 0.0,
                                 "correlation_id": correlation_id, "placed": time.time(), "session": session}
        self._save()
        if fill_now:
            self.fill(oid)
        return {"order_id": oid, "status": "PENDING"}

    def fill(self, oid):
        o = self.s["orders"][oid]
        if o["status"] != "PENDING":
            return
        px = o["ref"]
        if (o["side"] == "BUY" and px > o["price"]) or (o["side"] == "SELL" and px < o["price"]):
            return   # the limit was not reached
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
            self.fill(oid)

    def _maybe_fill(self, oid):
        o = self.s["orders"][oid]
        d = _ist()
        opened = d.weekday() < 5 and (d.hour, d.minute) >= (9, 15)
        if o["status"] == "PENDING" and opened and (o["session"] is None or o["session"] <= d.date().isoformat()) \
                and time.time() - o["placed"] > 60:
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
        o = self.s["orders"].get(oid)
        if o and o["status"] == "PENDING":
            o["status"] = "CANCELLED"
            self._save()

    def get_ip(self):
        return {}

    def renew(self):
        return {}
