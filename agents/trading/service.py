"""
service.py - the trading flow for your account: batches, approval, placement, fills, cash nudges, the watcher.

Order states
  proposed        in a batch, waiting for your approval
  skipped         you unticked it
  scheduled       approved close order, eligible from 15:15 IST that day
  awaiting_funds  approved buy that the cash in Dhan can't cover yet (you get told how much to add)
  placing/placed  sent to the broker (after-market order when the market is shut, a day order when it is open)
  traded / part_filled / rejected / cancelled / expired / manual (you placed it yourself in Dhan)

Nothing is sent to the broker without your approval: a buy waiting for cash goes in only when you press
"Place ready orders" after adding funds (the watcher tells you when the cash is there).
"""

import datetime as dt
import json
import os
import re
import threading
import time

from agents.trading import etfs, notify, planner, store
from agents.cosmic_backtest import dip_gold, dip_prices
from agents.trading.dhan import (FINAL, Dhan, DhanError, generate_token, instrument, parse_expiry, parse_totp_secret,
                                 token_expiry, totp_code)
from agents.trading.notify import rs

ACTIVE = ("approved", "scheduled", "awaiting_funds", "placing", "placed")
_REPORT = {"mtime": None, "data": None}
_WATCH = {"started": False, "last": {}}


class NotConnected(Exception):
    pass


class TotpWait(NotConnected):
    """An automatic PIN + TOTP login was tried less than TOTP_GAP ago: try again later."""


def ist():
    return dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)


def market_open(now=None):
    now = now or ist()
    return now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) < (15, 30)


# ---------------------------------------------------------------------------
# broker and token
# ---------------------------------------------------------------------------

def token_info():
    t = store.get_secret("dhan_token") or {}
    if t.get("token") and not t.get("expiry"):
        t["expiry"] = token_expiry(t["token"])
    return t


def save_token(token, client_id=None, expiry=None, poa=None, how="pasted"):
    client_id = client_id or store.get_settings().get("dhan_client_id") or ""
    expiry = expiry or token_expiry(token)
    store.set_secret("dhan_token", {"token": token.strip(), "client_id": str(client_id), "expiry": expiry, "poa": poa,
                                    "saved_at": time.time(), "how": how})
    if client_id:
        store.set_settings({"dhan_client_id": str(client_id)})
    store.event("token", "Dhan token saved (%s), valid until %s" % (how, _fmt_ts(expiry)))


def _fmt_ts(ts):
    if not ts:
        return "unknown"
    return (dt.datetime.utcfromtimestamp(ts) + dt.timedelta(hours=5, minutes=30)).strftime("%d %b %H:%M IST")


def broker(settings=None):
    st = settings or store.get_settings()
    if st["mode"] == "sim":
        from agents.trading.sim import Sim
        return Sim()
    if st["mode"] != "dhan":
        raise NotConnected("trading is off")
    t = token_info()
    dead = not t.get("token") or (t.get("expiry") and t["expiry"] < time.time())
    if dead and not t.get("disconnected") and totp_info()["set"]:
        try:   # log in by itself rather than wait for the watcher (spaced and paused like the watcher's attempts)
            t = totp_login("a token was needed")
        except Exception:
            pass
    if not t.get("token"):
        raise NotConnected("Dhan is not connected")
    if t.get("expiry") and t["expiry"] < time.time():
        raise NotConnected("the Dhan token expired at %s" % _fmt_ts(t["expiry"]))
    return Dhan(t["token"], t.get("client_id") or st.get("dhan_client_id"))


def renew_token():
    t = token_info()
    b = Dhan(t["token"], t.get("client_id"))
    r = b.renew() or {}
    if not r.get("accessToken"):
        raise DhanError("renew", "Dhan returned no token")
    save_token(r["accessToken"], r.get("dhanClientId") or t.get("client_id"), parse_expiry(r.get("expiryTime")),
               r.get("givenPowerOfAttorney"), how="renewed")
    return token_info()


def disconnect():
    """Forget the token and stop logging in by itself (PIN + TOTP stay saved; saving a token or logging in resumes)."""
    store.set_secret("dhan_token", {"disconnected": True})
    store.event("token", "Dhan disconnected")


# ---------------------------------------------------------------------------
# PIN + TOTP: Kagger logs in by itself when the daily renewal fails or the token has expired
# ---------------------------------------------------------------------------

TOTP_GAP = 600           # seconds between automatic logins
TOTP_MAX_REFUSALS = 3    # this many refusals in a row pause automatic logins, so a wrong PIN can't lock the account
_TOTP_LOCK = threading.Lock()
_TOTP_LAST = {"at": 0.0}


def totp_info():
    """What the admin page may see: never the PIN or the secret."""
    c = store.get_secret("dhan_totp") or {}
    return {"set": bool(c.get("pin") and c.get("secret")), "paused": bool(c.get("paused")),
            "refusals": c.get("refusals", 0), "last_error": c.get("last_error"), "last_login": c.get("last_login"),
            "saved_at": c.get("saved_at")}


def _totp_update(**kw):
    c = store.get_secret("dhan_totp")
    if c:
        c.update(kw)
        store.set_secret("dhan_totp", c)


def _login_with(cid, pin, sec, how):
    code = totp_code(sec["secret"], digits=sec.get("digits", 6), period=sec.get("period", 30))
    r = generate_token(cid, pin, code)
    save_token(r["accessToken"], r.get("dhanClientId") or cid, parse_expiry(r.get("expiryTime")),
               r.get("givenPowerOfAttorney"), how=how)
    return token_info()


def save_totp(pin, secret_text, client_id=None):
    """Check the PIN + TOTP secret by logging in once; keep them (encrypted) only if Dhan accepts them."""
    pin = re.sub(r"\s", "", str(pin or ""))
    if not pin.isdigit():
        raise ValueError("the Dhan PIN is a number")
    sec = parse_totp_secret(secret_text)
    cid = str(client_id or store.get_settings().get("dhan_client_id") or token_info().get("client_id") or "").strip()
    if not cid:
        raise ValueError("enter your Dhan client ID first")
    with _TOTP_LOCK:
        _TOTP_LAST["at"] = time.time()
        try:
            t = _login_with(cid, pin, sec, how="PIN + TOTP")
        except DhanError as e:
            store.event("token", "PIN + TOTP not saved: Dhan refused the test login: %s" % e)
            raise
        store.set_secret("dhan_totp", {"pin": pin, **sec, "saved_at": time.time(), "last_login": time.time(),
                                       "refusals": 0, "paused": False, "last_error": None})
    store.set_settings({"dhan_client_id": cid})
    store.event("token", "PIN + TOTP saved: Kagger logs in by itself when a renewal fails or the token expires")
    return t


def clear_totp():
    store.set_secret("dhan_totp", None)
    store.event("token", "PIN + TOTP removed")


def totp_login(reason, manual=False):
    """Log in with the saved PIN + TOTP. Automatic attempts are TOTP_GAP apart and stop after TOTP_MAX_REFUSALS
    refusals in a row (network trouble and Dhan server errors don't count); a manual one always tries."""
    with _TOTP_LOCK:
        c = store.get_secret("dhan_totp") or {}
        if not (c.get("pin") and c.get("secret")):
            raise NotConnected("PIN + TOTP is not set up")
        if not manual:
            if c.get("paused"):
                raise NotConnected("automatic Dhan login is paused (%s)" % (c.get("last_error") or "Dhan refused it"))
            if time.time() - _TOTP_LAST["at"] < TOTP_GAP:
                raise TotpWait("waiting before the next automatic Dhan login")
        _TOTP_LAST["at"] = time.time()
        cid = str(store.get_settings().get("dhan_client_id") or token_info().get("client_id") or "")
        try:
            t = _login_with(cid, c["pin"], c, how="PIN + TOTP")
        except DhanError as e:
            refused = e.code != "network" and not (e.status and e.status >= 500)
            n = c.get("refusals", 0) + (1 if refused else 0)
            paused = bool(c.get("paused")) or (refused and n >= TOTP_MAX_REFUSALS)
            _totp_update(refusals=n, paused=paused, last_error=str(e)[:200])
            store.event("token", "PIN + TOTP login failed (%s): %s" % (reason, e))
            if paused and not c.get("paused"):
                notify.send("totp-paused:%d" % int(time.time()), "Kagger: automatic Dhan login paused",
                            ["Dhan refused Kagger's PIN + TOTP login %d times in a row. Last answer: %s" % (n, e),
                             "Automatic logins are paused so a wrong PIN can't lock your Dhan account.",
                             "If you changed your Dhan PIN or reset TOTP, enter the new ones under Connection in the "
                             "admin page. Otherwise press 'Log in with PIN + TOTP now' there."])
            raise
        _totp_update(refusals=0, paused=False, last_error=None, last_login=time.time())
        store.event("token", "new Dhan token from PIN + TOTP (%s), valid until %s" % (reason, _fmt_ts(t.get("expiry"))))
        return t


def keep_token(st, today):
    """The watcher's token step (every 10 minutes): renew in the token's last 3 hours; if that fails, or the token
    has expired or gone, log in with PIN + TOTP when it's set up; tell you (once a day) only when nothing worked."""
    t = token_info()
    if t.get("disconnected"):
        return
    left = (t["expiry"] - time.time()) if t.get("token") and t.get("expiry") else None
    if t.get("token") and (left is None or left >= 3 * 3600):
        return
    if t.get("token") and left > 0:
        if not st.get("auto_renew") and not totp_info()["set"]:
            return
        if st.get("auto_renew"):
            try:
                renew_token()
                return
            except Exception as e:
                store.event("token", "renew failed: %s" % e)
        why = "renewal failed" if st.get("auto_renew") else "token about to expire"
    else:
        why = "token expired" if t.get("token") else "no token"
    if totp_info()["set"]:
        try:
            totp_login(why)
            return
        except TotpWait:
            return   # tried moments ago (by the watcher or a page load): the next tick tries again
        except Exception:
            pass     # failed or paused: logged by totp_login
    if t.get("token") and left <= 0:
        how = ("Automatic login with PIN + TOTP didn't work either: check Connection in the admin page."
               if totp_info()["set"] else
               "Reconnect Dhan in the admin page. Set up PIN + TOTP there and Kagger logs in by itself next time.")
        notify.send("expired:%s" % today, "Kagger: Dhan token expired",
                    ["Your Dhan login token expired at %s, so Kagger can't check cash or place approved orders." % _fmt_ts(t["expiry"]),
                     how])


# ---------------------------------------------------------------------------
# strategy report (dip_live's latest.json)
# ---------------------------------------------------------------------------

def load_report(sid):
    from agents.cosmic_backtest import dip_live
    path = os.path.join(dip_live.live_dir(), "latest.json")
    if not os.path.exists(path):
        return None
    m = os.path.getmtime(path)
    if _REPORT["mtime"] != m:
        with open(path, encoding="utf-8") as f:
            _REPORT.update(mtime=m, data=json.load(f))
    for s in _REPORT["data"].get("strategies", []):
        if s["id"] == sid and s.get("kind") == "account":
            return s
    return None


def account_strategies():
    from agents.cosmic_backtest import dip_live
    return [{"id": s["id"], "label": s["label"]} for s in dip_live.STRATEGIES if s["kind"] == "account"]


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------

def _order_row(o):
    o = dict(o)
    for k in ("allocs", "info"):
        try:
            o[k] = json.loads(o[k]) if o.get(k) else ([] if k == "allocs" else {})
        except Exception:
            o[k] = [] if k == "allocs" else {}
    return o


def batch(bid):
    b = store.q("SELECT * FROM batches WHERE id = ?", (bid,), one=True)
    if not b:
        return None
    b["info"] = json.loads(b["info"]) if b.get("info") else {}
    b["orders"] = [_order_row(o) for o in store.q("SELECT * FROM orders WHERE batch_id = ? ORDER BY side DESC, priority, id", (bid,))]
    return b


def open_lots(strategy):
    return store.q("SELECT * FROM lots WHERE strategy = ? AND status = 'open' ORDER BY opened_on, id", (strategy,))


def all_lots(strategy):
    return store.q("SELECT * FROM lots WHERE strategy = ? ORDER BY status DESC, opened_on DESC, id DESC", (strategy,))


def active_orders(strategy):
    return [_order_row(o) for o in store.q(
        "SELECT o.* FROM orders o JOIN batches b ON b.id = o.batch_id WHERE b.strategy = ? AND o.status IN (%s)"
        % ",".join("?" * len(ACTIVE)), (strategy,) + ACTIVE)]


def _set_order(oid, **kw):
    kw["updated_at"] = time.time()
    for k in ("allocs", "info"):
        if k in kw and not isinstance(kw[k], str):
            kw[k] = json.dumps(kw[k], default=str)
    store.run("UPDATE orders SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in kw), tuple(kw.values()) + (oid,))


def _set_batch(bid, **kw):
    kw["updated_at"] = time.time()
    if "info" in kw and not isinstance(kw["info"], str):
        kw["info"] = json.dumps(kw["info"], default=str)
    store.run("UPDATE batches SET %s WHERE id = ?" % ", ".join("%s = ?" % k for k in kw), tuple(kw.values()) + (bid,))


def _insert_batch(strategy, kind, plan, info):
    now = time.time()
    bid = store.run("INSERT INTO batches (strategy, kind, as_of, session, status, created_at, updated_at, info) "
                    "VALUES (?, ?, ?, ?, 'proposed', ?, ?, ?)",
                    (strategy, kind, plan["as_of"], plan["session"], now, now, json.dumps(info, default=str)))
    for o in plan["orders"]:
        store.run("INSERT INTO orders (batch_id, side, idx, etf, qty, ref_price, limit_price, value, timing, status, "
                  "priority, reason, allocs, selected, info, created_at, updated_at) VALUES "
                  "(?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?, ?, ?, ?, ?)",
                  (bid, o["side"], o.get("idx"), o["etf"], o["qty"], o.get("ref_price"), o.get("limit_price"), o["value"],
                   o["timing"], o.get("priority", 0), o.get("reason"), json.dumps(o.get("allocs") or []),
                   1 if o.get("selected", True) else 0, json.dumps(o.get("info") or {}, default=str), now, now))
    return bid


# ---------------------------------------------------------------------------
# market context: holdings, prices, ETF picks
# ---------------------------------------------------------------------------

class Ctx:
    def __init__(self, st, strategy, need_broker=False):
        self.st, self.strategy = st, strategy
        self.b, self.err, self.holdings, self.funds = None, None, [], None
        try:
            self.b = broker(st)
            self.holdings = self.b.holdings()
            self.funds = self.b.funds()
        except (NotConnected, DhanError) as e:
            self.err = str(e)
            if need_broker:
                raise
        except Exception as e:
            self.err = "%s: %s" % (type(e).__name__, e)
            if need_broker:
                raise
        self.ltp = {h["symbol"].upper(): h["ltp"] for h in self.holdings if h.get("ltp")}
        self._px = {}
        self.lots = open_lots(strategy)
        self.every_lot = all_lots(strategy)

    def notional(self):
        return planner.notional(self.st, self.every_lot, self.price)

    def price(self, sym):
        if not sym:
            return None
        sym = sym.upper()
        if sym not in self._px:
            p = etfs.prices([sym], self.ltp).get(sym)
            self._px[sym] = p["price"] if p else None
        return self._px[sym]

    def held_symbols(self, idx=None):
        out = {l["etf"].upper() for l in self.lots if idx is None or l["idx"] == idx}
        out |= {h["symbol"].upper() for h in self.holdings if idx is None or etfs.index_of(h["symbol"]) == idx}
        return out

    def pick(self, idx, value, held=None):
        return etfs.pick(idx, value, held if held is not None else self.held_symbols(idx))


# ---------------------------------------------------------------------------
# building batches
# ---------------------------------------------------------------------------

def _cash_for(bid, available):
    b = batch(bid)
    return planner.cash_check(b["orders"], available) if available is not None else None


def _order_line(o):
    when = {"open": "at the open", "close": "at the close"}.get(o["timing"], o["timing"])
    return "%s %s %s (about %s, limit %.2f) %s: %s" % (
        o["side"], f"{o['qty']:,}", o["etf"], rs(o["value"]), o["limit_price"] or 0, when, o["reason"])


def build_daily(force=False, send=True):
    """After each close: tomorrow's orders for the strategy you follow. Once per close unless force."""
    st = store.get_settings()
    if st["mode"] == "off":
        return None
    s = load_report(st["strategy"])
    if not s:
        store.event("daily", "no live report for %s yet" % st["strategy"])
        return None
    as_of = s["signal"]["as_of"]
    have = store.q("SELECT id FROM batches WHERE strategy = ? AND kind = 'daily' AND as_of = ?", (st["strategy"], as_of), one=True)
    if have and not force:
        return have["id"]
    # older proposals nobody approved are replaced by this one (it carries their catch-ups)
    for o in store.q("SELECT o.id FROM orders o JOIN batches b ON b.id = o.batch_id WHERE b.strategy = ? AND "
                     "o.status = 'proposed'", (st["strategy"],)):
        _set_order(o["id"], status="expired", error="replaced by the proposal for a later close")
    store.run("UPDATE batches SET status = 'closed' WHERE strategy = ? AND status = 'proposed'", (st["strategy"],))

    ctx = Ctx(st, st["strategy"])
    busy = active_orders(st["strategy"])
    busy_keys = {a.get("key") for o in busy if o["side"] == "BUY" for a in o["allocs"]}
    busy_lots = {a.get("lot_id") for o in busy if o["side"] == "SELL" for a in o["allocs"]}
    declined = {r["model_key"] for r in store.q("SELECT model_key FROM declined WHERE strategy = ?", (st["strategy"],))}
    pending = sum(o["qty"] * (o["limit_price"] or 0) for o in busy if o["side"] == "BUY")
    external = sum(h["qty"] for h in ctx.holdings if h["symbol"].upper() == dip_gold.SYMBOL)
    external -= sum(l["qty"] for l in ctx.lots if l["etf"] == dip_gold.SYMBOL)
    plan = planner.daily_plan(s, st, ctx.lots, declined, busy_keys, busy_lots, ctx.pick, ctx.price,
                              ctx.notional(), pending, max(0, external))
    bid = _insert_batch(st["strategy"], "daily", plan, {"notional": plan["notional"], "skipped": plan["skipped"],
                                                        "broker_error": ctx.err, "label": s["label"]})
    if not plan["orders"]:
        _set_batch(bid, status="closed")
        store.event("daily", "%s close: no orders for %s" % (as_of, plan["session"]))
        return bid
    avail = ctx.funds["available"] if ctx.funds else None
    cash = _cash_for(bid, avail)
    b = batch(bid)
    b["info"]["cash"] = cash
    _set_batch(bid, info=b["info"])
    store.event("daily", "%s close: %d orders proposed for %s" % (as_of, len(plan["orders"]), plan["session"]))
    if send:
        lines = ["%s: %d order%s for %s, from the %s close." % (s["label"], len(plan["orders"]),
                                                              "s" if len(plan["orders"]) > 1 else "", plan["session"], as_of)]
        lines += [_order_line(o) for o in b["orders"]]
        lines.append("Sizes are on your notional account of %s." % rs(plan["notional"]))
        lines += _cash_lines(cash, ctx.err)
        lines.append("Approve before 8:55 AM for opening orders. Approved close orders wait until 15:15 IST.")
        notify.send("daily:%d" % bid, "Kagger: %d order%s for %s - approve" % (
            len(plan["orders"]), "s" if len(plan["orders"]) > 1 else "", plan["session"]), lines)
    return bid


def _cash_lines(cash, err=None):
    if cash is None:
        return ["Could not read your Dhan cash (%s). Connect Dhan in the admin page to check it." % (err or "not connected")]
    if not cash["buys"]:
        return []
    if cash["all_fit"]:
        return ["Cash: Dhan shows %s available; the buys need about %s. Enough." % (rs(cash["available"]), rs(cash["need"]))]
    out = ["Cash: Dhan shows %s available; the buys need about %s." % (rs(cash["available"]), rs(cash["need"])),
           "Add %s to Dhan to place every buy for the open." % rs(cash["add_now"])]
    if cash["sells_free"] > 0:
        out.append("The sells free about %s once they fill at the open; with %s added the rest can go in after "
                   "the sells fill (around 9:20 AM)." % (rs(cash["sells_free"]), rs(cash["add_if_wait"])))
    return out


def build_realign():
    """Start-up / realign: a batch that lines your holdings up with the strategy's open lots."""
    st = store.get_settings()
    if st["mode"] == "off":
        raise NotConnected("turn trading on first (Simulated or Dhan)")
    s = load_report(st["strategy"])
    if not s:
        raise ValueError("no live report for %s yet: run 'Update to latest close' on the live tab" % st["strategy"])
    ctx = Ctx(st, st["strategy"], need_broker=True)
    for o in store.q("SELECT o.id FROM orders o JOIN batches b ON b.id = o.batch_id WHERE b.strategy = ? AND "
                     "b.kind = 'realign' AND o.status = 'proposed'", (st["strategy"],)):
        _set_order(o["id"], status="expired", error="replaced by a newer realign plan")
    store.run("UPDATE batches SET status = 'closed' WHERE strategy = ? AND kind = 'realign' AND status = 'proposed'",
              (st["strategy"],))
    declined = {r["model_key"] for r in store.q("SELECT model_key FROM declined WHERE strategy = ?", (st["strategy"],))}
    active = active_orders(st["strategy"])
    busy = [o for o in active if o["side"] == "BUY"]
    pending = {}
    for o in busy:
        pending[o["idx"]] = pending.get(o["idx"], 0.0) + o["qty"] * (o["limit_price"] or 0)
    plan = planner.realign_plan(s, st, ctx.lots, declined, ctx.holdings, ctx.pick, ctx.price, etfs.index_of, etfs.kind_of,
                                ctx.notional(), {a.get("key") for o in active for a in o["allocs"]}, pending)
    bid = _insert_batch(st["strategy"], "realign", plan, {"notional": plan["notional"], "lines": plan["lines"],
                                                          "adopt": plan["adopt"], "targets": plan["targets"],
                                                          "skipped": plan.get("skipped", []), "label": s["label"]})
    b = batch(bid)
    b["info"]["cash"] = _cash_for(bid, ctx.funds["available"])
    _set_batch(bid, info=b["info"])
    store.event("realign", "plan %d: %d orders, %d holdings to adopt" % (bid, len(plan["orders"]), len(plan["adopt"])))
    return bid


# ---------------------------------------------------------------------------
# approval and placement
# ---------------------------------------------------------------------------

def approve(bid, selected_ids, decline_unselected=False):
    b = batch(bid)
    if not b or b["status"] != "proposed":
        raise ValueError("this batch is not waiting for approval")
    st = store.get_settings()
    selected_ids = {int(x) for x in selected_ids}
    gold = next((o for o in b["orders"] if o["id"] in selected_ids and o["info"].get("gold_rebalance")), None)
    if gold:
        if st["strategy"] != b["strategy"] or st["mode"] == "off" or st["mode"] != gold["info"]["mode"]:
            raise ValueError("This gold proposal is no longer for the selected trading account.")
        existing = store.q(
            "SELECT o.id FROM orders o JOIN batches b ON b.id=o.batch_id WHERE b.strategy=? AND b.session=? "
            "AND o.idx='GOLD' AND (o.status IN ('approved','scheduled','placing','placed','awaiting_funds') "
            "OR o.filled_qty>0) LIMIT 1", (b["strategy"], b["session"]), one=True)
        if existing:
            raise ValueError("A gold rebalance is already approved or filled for this session.")
    for o in b["orders"]:
        if o["status"] != "proposed":
            continue
        if o["id"] in selected_ids:
            _set_order(o["id"], selected=1, status="approved")
        else:
            _set_order(o["id"], selected=0, status="skipped")
            if decline_unselected and o["side"] == "BUY":
                for a in o["allocs"]:
                    store.run("INSERT OR IGNORE INTO declined (strategy, model_key, at) VALUES (?, ?, ?)",
                              (b["strategy"], a.get("decline_key", a["key"]), time.time()))
    if b["kind"] == "realign":
        _adopt(b, selected_ids)
    _set_batch(bid, status="approved")
    store.event("approve", "batch %d: %d of %d orders approved" % (bid, len(selected_ids), len(b["orders"])))
    return place(bid, st=st)


def _adopt(b, selected_ids):
    """Holdings on the strategy's indices that aren't in your ledger become strategy lots, split over the paper
    lots of that index in proportion to their weight (after any approved sell of the same ETF)."""
    selling = {}
    for o in b["orders"]:
        if o["side"] == "SELL" and o["id"] in selected_ids:
            selling[o["etf"].upper()] = selling.get(o["etf"].upper(), 0) + o["qty"]
    today = ist().date().isoformat()
    for a in b["info"].get("adopt") or []:
        qty = a["qty"] - selling.get(a["symbol"].upper(), 0)
        if qty <= 0 or not a["lots"]:
            continue
        tot = sum(x["weight"] for x in a["lots"]) or 1
        shares = [int(qty * x["weight"] / tot) for x in a["lots"]]
        shares[max(range(len(shares)), key=lambda i: a["lots"][i]["weight"])] += qty - sum(shares)
        for x, n in zip(a["lots"], shares):
            if n > 0:
                _add_lot(b["strategy"], x, a["idx"], a["symbol"], a.get("security_id"), a.get("isin"), n,
                         a["avg_price"], today, "adopted")
        store.event("adopt", "%d %s adopted into %d strategy lots" % (qty, a["symbol"], len(a["lots"])))


def _add_lot(strategy, alloc, idx, etf, security_id, isin, qty, price, day, source):
    have = store.q("SELECT * FROM lots WHERE strategy = ? AND model_key = ? AND etf = ? AND status = 'open'",
                   (strategy, alloc["key"], etf), one=True)
    rule = json.dumps({k: alloc.get(k) for k in ("kind", "exit_day", "stop_level", "rules")})
    if have:
        n = have["qty"] + qty
        avg = (have["qty"] * have["avg_price"] + qty * price) / n
        store.run("UPDATE lots SET qty = ?, avg_price = ?, updated_at = ? WHERE id = ?", (n, avg, time.time(), have["id"]))
    else:
        store.run("INSERT INTO lots (strategy, model_key, part, idx, etf, security_id, isin, qty, avg_price, opened_on, "
                  "source, exit_rule, status, realized, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, ?)",
                  (strategy, alloc["key"], alloc.get("part"), idx, etf, security_id, isin, int(qty), float(price), day,
                   source, rule, time.time()))


def _security(b, symbol, holdings):
    for h in holdings:
        if h["symbol"].upper() == symbol.upper():
            return h.get("security_id"), h.get("isin")
    if b.name == "sim":
        return "SIM-" + symbol.upper(), ""
    ins = instrument(symbol, log=store.log)
    if not ins:
        raise DhanError("symbol", "%s is not in Dhan's scrip master" % symbol)
    return ins["security_id"], ins.get("isin")


def _place_one(b, o, holdings, now=None, fill_now=False):
    now = now or ist()
    sec, isin = _security(b, o["etf"], holdings)
    if o["info"].get("gold_rebalance"):
        # A volume or security lookup can outlast the session. Do not send this
        # order as an after-market order or race another watcher after approval.
        if b.name != "sim":
            fresh = ist()
            if fresh.date() != now.date() or not market_open(fresh):
                _set_order(o["id"], status="expired", error="Gold trading window ended.")
                return False
        if not store.claim_close_order(o["id"], o["qty"], o["value"]):
            return False
    corr = "kg-%d-%d" % (o["batch_id"], o["id"])
    price, ref = o["limit_price"], o["ref_price"]
    amo = not market_open(now)
    if not amo and (o["timing"] == "close" or b.name == "sim"):
        ltp = b.quote(o["etf"]) if b.name == "sim" else next(
            (h["ltp"] for h in holdings if h["symbol"].upper() == o["etf"].upper() and h.get("ltp")), None)
        if ltp:
            ref = ltp   # the simulator fills an order sent during the session at this price
            # Price a closing sell off the live quote, or it cannot fill on a day the ETF has fallen.
            if o["side"] == "SELL" and o["timing"] == "close":
                price = planner.round_tick(ltp * (1 - store.get_settings()["close_sell_band"]), up=False)
    _set_order(o["id"], status="placing", security_id=sec, isin=isin, correlation_id=corr, limit_price=price)
    try:
        kw = {"ref": ref, "symbol": o["etf"], "fill_now": fill_now} if b.name == "sim" else {}
        r = b.place(o["side"], sec, o["qty"], price, amo=amo, amo_time="OPEN", correlation_id=corr, **kw)
        _set_order(o["id"], status="placed", broker_order_id=r["order_id"], placed_at=time.time(), error=None)
        store.event("order", "placed %s %d %s at %.2f%s (order %s)" % (o["side"], o["qty"], o["etf"], price,
                                                                     " as an after-market order" if amo else "", r["order_id"]))
        return True
    except DhanError as e:
        if e.auth:
            _set_order(o["id"], status="approved", error="Dhan login needed: %s" % e.message)
            notify.send("auth:%s" % now.date(), "Kagger: reconnect Dhan to place orders",
                        ["Dhan refused the login token (%s). Reconnect Dhan in the admin page, then press "
                         "'Place ready orders'." % e.message])
            raise NotConnected(e.message)
        _set_order(o["id"], status="rejected", error=str(e))
        store.event("order", "%s %d %s rejected: %s" % (o["side"], o["qty"], o["etf"], e))
        return False


def _gold_volume(day):
    # Today's developing bar is used only as a lower bound for execution volume.
    # It must never be fed into the historical or next-session signals.
    bars = dip_prices._download(dip_gold.SYMBOL, tries=2, log=store.log, n_bars=3)
    if bars is None or bars.empty or "volume" not in bars:
        return 0
    last = bars.sort_index().iloc[-1]
    if last.name.date() != day or not (0 < last.volume < float("inf")):
        return 0
    return int(last.volume)


def _place_gold(b, order, session, holdings, now, fill_now, st):
    """Both sides wait for the approved session. Never turn a missed close into an AMO."""
    if st["mode"] != order["info"]["mode"]:
        _set_order(order["id"], status="expired", error="Broker mode changed. Build a new gold proposal.")
        return False
    day = now.date().isoformat()
    if day > session or (day == session and (now.hour, now.minute) >= (15, 30)):
        _set_order(order["id"], status="expired", error="Gold trading window ended. Reassess at the next close.")
        return False
    if day < session or (now.hour, now.minute) < (15, 15) or not market_open(now):
        _set_order(order["id"], status="scheduled")
        return False
    max_units = int(_gold_volume(now.date()) * dip_gold.PARTICIPATION)
    qty = min(order["qty"], max_units)
    if order["side"] == "BUY":
        # Broker cash is a second constraint, over and above the modeled allocation.
        left = b.funds()["available"] - order["info"]["reserve"]
        waiting = sum(o["qty"] * o["limit_price"] * (1 + planner.BUY_COST)
                      for o in active_orders(st["strategy"]) if o["side"] == "BUY" and o["idx"] != "GOLD"
                      and o["status"] in ("approved", "awaiting_funds", "scheduled"))
        qty = min(qty, int((left - waiting) // (order["limit_price"] * (1 + planner.BUY_COST))))
        if qty * order["limit_price"] < st["min_order"]:
            qty = 0
    else:
        qty = min(qty, sum(h.get("available_qty", h["qty"]) or 0 for h in holdings
                           if h["symbol"].upper() == dip_gold.SYMBOL))
    if qty <= 0:
        _set_order(order["id"], status="scheduled",
                   error="Waiting for gold volume, available units or cash above the reserve.")
        return False
    if qty < order["qty"]:
        order.update(qty=qty, value=qty * (order["limit_price"] if order["side"] == "BUY" else order["ref_price"]))
    return _place_one(b, order, holdings, now, fill_now)


def place(bid=None, st=None, fill_now=False, now=None, buys=True):
    """Place opening orders first. The 15:15 watcher (buys=False) may place
    scheduled sales and gold rebalances but cannot retry unfunded equity buys."""
    st = st or store.get_settings()
    now = now or ist()
    b = broker(st)
    holdings = b.holdings()
    batches = [bid] if bid else [r["id"] for r in store.q("SELECT id FROM batches WHERE strategy = ? AND status = 'approved'",
                                                            (st["strategy"],))]
    placed = 0
    gold = []
    for x in batches:
        bt = batch(x)
        for o in bt["orders"]:
            if o["info"].get("gold_rebalance"):
                if bt["strategy"] == st["strategy"] and o["status"] in ("approved", "scheduled"):
                    gold.append((o, bt["session"]))
                continue
            if o["side"] != "SELL" or o["status"] not in ("approved", "scheduled"):
                continue
            close_day = bt["session"] if o["timing"] == "close" else None
            if close_day and (now.date().isoformat() < close_day or
                              (now.date().isoformat() == close_day and (now.hour, now.minute) < (15, 15))):
                if o["status"] != "scheduled":
                    _set_order(o["id"], status="scheduled")
                continue
            placed += _place_one(b, o, holdings, now, fill_now)
    avail = b.funds()["available"] if buys else 0
    for x in (batches if buys else []):
        bt = batch(x)
        ready = sorted([o for o in bt["orders"] if o["side"] == "BUY" and not o["info"].get("gold_rebalance")
                        and o["status"] in ("approved", "awaiting_funds")], key=lambda o: o["priority"])
        for o in ready:
            cost = o["qty"] * o["limit_price"] * (1 + planner.BUY_COST)
            if cost <= avail:
                if _place_one(b, o, holdings, now, fill_now):
                    avail -= cost
                    placed += 1
            elif o["status"] != "awaiting_funds":
                _set_order(o["id"], status="awaiting_funds")
    for order, session in gold:
        placed += _place_gold(b, order, session, holdings, now, fill_now, st)
    if not buys:
        return {"placed": placed}
    summary = cash_summary(st)
    if summary["waiting"]:
        c = summary["cash"]
        notify.send("short:%s:%d" % (",".join(map(str, summary["waiting_ids"])), int(c["add_now"])),
                    "Kagger: add %s to Dhan for %d waiting buy%s" % (rs(c["add_now"]), summary["waiting"],
                                                                     "s" if summary["waiting"] > 1 else ""),
                    ["%d approved buy%s can't be placed yet." % (summary["waiting"], "s" if summary["waiting"] > 1 else "")]
                    + _cash_lines(c) + ["Kagger checks your Dhan cash every 5 minutes and tells you when it's enough; "
                                        "then press 'Place ready orders'."])
    return {"placed": placed, **summary}


def cash_summary(st=None):
    st = st or store.get_settings()
    orders = active_orders(st["strategy"])
    waiting = [o for o in orders if o["status"] == "awaiting_funds"]
    try:
        avail = broker(st).funds()["available"]
    except Exception:
        avail = None
    cash = planner.cash_check([dict(o, status="awaiting_funds") if o["status"] == "awaiting_funds" else o for o in orders],
                              avail) if avail is not None else None
    return {"waiting": len(waiting), "waiting_ids": sorted(o["id"] for o in waiting), "cash": cash}


def place_ready(st=None):
    st = st or store.get_settings()
    return place(None, st)


def cancel_order(oid):
    o = store.q("SELECT * FROM orders WHERE id = ?", (oid,), one=True)
    if not o:
        raise ValueError("no such order")
    if o["status"] == "placed" and o["broker_order_id"]:
        broker().cancel(o["broker_order_id"])
        sync()
        o = store.q("SELECT * FROM orders WHERE id = ?", (oid,), one=True)
        if o["status"] == "placed":
            _set_order(oid, status="cancelled", error="cancel sent to the broker")
    elif o["status"] in ("proposed", "approved", "scheduled", "awaiting_funds"):
        _set_order(oid, status="cancelled")
    store.event("order", "order %d cancelled" % oid)


def mark_manual(oid, qty, price):
    """You placed it yourself in Dhan: record the fill so the ledger follows."""
    o = _order_row(store.q("SELECT * FROM orders WHERE id = ?", (oid,), one=True))
    qty, price = int(qty), float(price)
    _set_order(oid, status="manual", filled_qty=qty, avg_price=price)
    o.update(filled_qty=qty, avg_price=price)
    _apply_fill(o, qty, price)
    store.event("order", "order %d marked as done in Dhan: %d at %.2f" % (oid, qty, price))


# ---------------------------------------------------------------------------
# fills -> ledger
# ---------------------------------------------------------------------------

def _apply_fill(o, filled, avg):
    delta = int(filled) - int(o.get("applied_qty") or 0)
    if delta <= 0:
        return
    bt = store.q("SELECT strategy, kind, session FROM batches WHERE id = ?", (o["batch_id"],), one=True)
    day = ist().date().isoformat()
    if o["side"] == "BUY":
        allocs = o["allocs"] or []
        if allocs:
            shares = [int(delta * a["frac"]) for a in allocs]
            shares[max(range(len(allocs)), key=lambda i: allocs[i]["frac"])] += delta - sum(shares)
            src = "realign" if bt["kind"] == "realign" else (
                "signal" if (o.get("priority") or 0) < 50 or o["idx"] == "GOLD" else "catch-up")
            for a, n in zip(allocs, shares):
                if n > 0:
                    _add_lot(bt["strategy"], a, o["idx"] or a.get("idx"), o["etf"], o.get("security_id"), o.get("isin"),
                             n, avg, day, src)
    else:
        left = delta
        for a in o["allocs"] or []:
            if left <= 0:
                break
            l = store.q("SELECT * FROM lots WHERE id = ?", (a["lot_id"],), one=True)
            if not l or l["status"] != "open":
                continue
            n = min(left, l["qty"])
            realized = (l["realized"] or 0) + n * (avg * (1 - planner.SELL_COST) - l["avg_price"])
            q = l["qty"] - n
            store.run("UPDATE lots SET qty = ?, realized = ?, status = ?, closed_on = ?, exit_price = ?, updated_at = ? "
                      "WHERE id = ?", (q, realized, "open" if q > 0 else "closed", None if q > 0 else day, avg,
                                       time.time(), l["id"]))
            left -= n
    _set_order(o["id"], applied_qty=int(filled))


STATUS = {"TRADED": "traded", "REJECTED": "rejected", "CANCELLED": "cancelled", "EXPIRED": "expired", "CLOSED": "traded"}


def sync(st=None):
    """Read the status of placed orders and book fills into the ledger."""
    st = st or store.get_settings()
    placed = [_order_row(o) for o in store.q("SELECT * FROM orders WHERE status = 'placed'")]
    if not placed:
        return 0
    b = broker(st)
    changed = 0
    for o in placed:
        try:
            r = b.order(o["broker_order_id"])
        except DhanError as e:
            store.log("order %s status failed: %s" % (o["broker_order_id"], e))
            if e.auth:
                break
            continue
        filled, avg = r["filled_qty"], r["avg_price"] or o.get("avg_price")
        if filled and filled != o["filled_qty"]:
            _set_order(o["id"], filled_qty=filled, avg_price=avg)
            _apply_fill(o, filled, avg)
            o["applied_qty"] = filled
            changed += 1
        if r["status"] in FINAL:
            new = STATUS.get(r["status"], r["status"].lower())
            if new != "traded" and filled:
                new = "part_filled"
            _set_order(o["id"], status=new, error=r.get("error"))
            store.event("order", "%s %d %s: %s%s" % (o["side"], o["qty"], o["etf"], new,
                                                     " (%d filled at %.2f)" % (filled, avg) if filled else ""))
            changed += 1
    if changed:
        _batch_done_notes()
    return changed


def _batch_done_notes():
    for bt in store.q("SELECT id, session FROM batches WHERE status = 'approved'"):
        b = batch(bt["id"])
        live = [o for o in b["orders"] if o["status"] in ACTIVE]
        if live:
            continue
        done = [o for o in b["orders"] if o["status"] in ("traded", "part_filled", "manual")]
        bad = [o for o in b["orders"] if o["status"] in ("rejected", "expired", "cancelled")]
        lines = ["%s %s %s at %.2f%s" % (o["side"], f"{o['filled_qty']:,}", o["etf"], o["avg_price"] or 0,
                                         "" if o["status"] != "part_filled" else " (part of %s)" % f"{o['qty']:,}") for o in done]
        lines += ["%s %s %s: %s %s" % (o["side"], f"{o['qty']:,}", o["etf"], o["status"], o.get("error") or "") for o in bad]
        if bad:
            lines.append("Buys that didn't fill come back in tomorrow's proposal while the lot is still worth entering.")
        _set_batch(bt["id"], status="done")
        notify.send("done:%d" % bt["id"], "Kagger: orders for %s done (%d filled, %d not)" % (bt["session"], len(done), len(bad)), lines)


# ---------------------------------------------------------------------------
# the watcher: token renewal, fills, cash nudges, scheduled sells, expiry
# ---------------------------------------------------------------------------

def _every(name, seconds):
    now = time.time()
    if now - _WATCH["last"].get(name, 0) >= seconds:
        _WATCH["last"][name] = now
        return True
    return False


def watcher_tick(now=None):
    st = store.get_settings()
    if st["mode"] == "off":
        return
    now = now or ist()
    today = now.date().isoformat()
    hm = (now.hour, now.minute)

    if st["mode"] == "dhan" and _every("token", 600):
        try:
            keep_token(st, today)
        except Exception as e:
            store.log("token: %s: %s" % (type(e).__name__, e))

    if _every("sync", 300):
        try:
            sync(st)
        except Exception as e:
            store.log("sync: %s" % e)

    weekday = now.weekday() < 5
    orders = active_orders(st["strategy"])
    # Approved close orders, including both sides of a gold rebalance.
    for o in orders:
        if o["status"] in ("scheduled", "approved") and o["info"].get("gold_rebalance"):
            session = batch(o["batch_id"])["session"]
            if today > session or (today == session and hm >= (15, 30)):
                _set_order(o["id"], status="expired", error="Missed the approved gold close.")
    if weekday and (15, 15) <= hm < (15, 29) and any(
            o["status"] == "scheduled" or o["status"] == "approved" and o["info"].get("gold_rebalance")
            for o in orders):
        try:
            place(None, st, now=now, buys=False)
        except Exception as e:
            store.event("order", "scheduled close orders failed: %s" % e)

    # cash nudges for buys waiting on funds
    waiting = [o for o in orders if o["status"] == "awaiting_funds"]
    if waiting and _every("funds", 300):
        try:
            avail = broker(st).funds()["available"]
            need = sum(o["qty"] * o["limit_price"] * (1 + planner.BUY_COST) for o in waiting)
            fit = planner.cash_check(waiting, avail)["fits_now"]
            if avail >= need:
                notify.send("ready:%s" % ",".join(str(o["id"]) for o in waiting),
                            "Kagger: cash is in - %d buy%s ready to place" % (len(waiting), "s" if len(waiting) > 1 else ""),
                            ["Dhan now shows %s available, enough for the %d waiting buy%s (about %s)." % (
                                rs(avail), len(waiting), "s" if len(waiting) > 1 else "", rs(need)),
                             "Press 'Place ready orders' in the admin page to send them."])
            elif fit:
                notify.send("partial:%s" % ",".join(str(x) for x in fit),
                            "Kagger: %d of %d waiting buys can go in now" % (len(fit), len(waiting)),
                            ["Dhan shows %s available: enough for %d of the %d waiting buys. Add %s for the rest, or "
                             "press 'Place ready orders' to send the ones that fit." % (
                                 rs(avail), len(fit), len(waiting), rs(max(0, need - avail)))])
        except Exception as e:
            store.log("funds check: %s" % e)

    # morning reminder for anything still waiting on you
    if weekday and (8, 30) <= hm < (8, 40):
        pend = store.q("SELECT b.id, b.session, COUNT(*) n FROM orders o JOIN batches b ON b.id = o.batch_id "
                       "WHERE b.strategy = ? AND b.kind = 'daily' AND o.status = 'proposed' AND b.session <= ? GROUP BY b.id",
                       (st["strategy"], today))
        for p in pend:
            notify.send("remind:%d" % p["id"], "Kagger: %d orders for today still need approval" % p["n"],
                        ["Approve before 8:55 AM to catch the open; after that they go in as day orders at the "
                         "price then (the limit still caps it)."])
        if waiting:
            c = planner.cash_check(waiting, (broker(st).funds() or {}).get("available", 0))
            notify.send("remind-cash:%s" % today, "Kagger: %d buys still waiting for cash" % len(waiting),
                        ["Add %s to Dhan before the open to place them, then press 'Place ready orders'." % rs(c["add_now"])])

    # buys meant for an open that never got the cash are dropped at 15:20 (catch-up proposes them again if still worth it)
    if weekday and hm >= (15, 20):
        for o in waiting:
            bt = store.q("SELECT session FROM batches WHERE id = ?", (o["batch_id"],), one=True)
            if bt and bt["session"] <= today:
                _set_order(o["id"], status="expired", error="no cash by the end of the session")
                store.event("order", "BUY %d %s expired waiting for cash" % (o["qty"], o["etf"]))


def _watch_loop():
    store.log("watcher online (every 60 s)")
    while True:
        try:
            watcher_tick()
        except Exception as e:
            store.log("watcher: %s: %s" % (type(e).__name__, e))
        time.sleep(60)


def start_watcher():
    if _WATCH["started"] or os.getenv("TRADING_WATCHER", "1") == "0":
        return
    _WATCH["started"] = True
    threading.Thread(target=_watch_loop, daemon=True, name="trading-watcher").start()


def on_refresh(log=store.log):
    """Called by dip_live after each refresh: build the next session's batch (once per close)."""
    try:
        bid = build_daily()
        if bid:
            log("trading batch %s" % bid)
    except Exception as e:
        log("trading batch failed: %s: %s" % (type(e).__name__, e))


# ---------------------------------------------------------------------------
# state for the admin page
# ---------------------------------------------------------------------------

def server_ip():
    import requests
    try:
        return requests.get("https://api.ipify.org?format=json", timeout=8).json().get("ip")
    except Exception:
        return None


def state():
    st = store.get_settings()
    t = token_info()
    out = {"settings": st, "strategies": account_strategies(),
           "token": {"connected": bool(t.get("token")), "expiry": t.get("expiry"), "client_id": t.get("client_id"),
                     "poa": t.get("poa"), "how": t.get("how"), "expired": bool(t.get("expiry") and t["expiry"] < time.time()),
                     "disconnected": bool(t.get("disconnected"))},
           "totp": totp_info(),
           "has_app_secret": bool(store.get_secret("dhan_app_secret")), "now_ist": ist().isoformat()}
    s = load_report(st["strategy"])
    out["report"] = None if not s else {"as_of": s["signal"]["as_of"], "next_session": s["signal"]["next_session"],
                                        "label": s["label"], "open_lots": len(s.get("open_positions") or []),
                                        "gold": s["signal"].get("gold")}
    ctx = Ctx(st, st["strategy"]) if st["mode"] != "off" else None
    out["broker_error"] = ctx.err if ctx else None
    out["funds"] = ctx.funds if ctx else None
    out["holdings"] = ctx.holdings if ctx else []
    for h in out["holdings"]:
        h["index"] = etfs.index_of(h["symbol"])
        h["etf_kind"] = etfs.kind_of(h["symbol"]) if str(h.get("isin", "")).startswith("INF") or h["index"] else None
    lots = all_lots(st["strategy"])
    price = (lambda sym: ctx.ltp.get(sym.upper())) if ctx else (lambda sym: None)
    for l in lots:
        l["exit_rule"] = json.loads(l["exit_rule"]) if l.get("exit_rule") else {}
        l["price"] = price(l["etf"]) if l["status"] == "open" else None
    out["lots"] = lots
    out["notional"] = planner.notional(st, lots, lambda sym: price(sym)) if lots else float(st["capital"])
    bs = store.q("SELECT id FROM batches WHERE strategy = ? AND (status IN ('proposed', 'approved') OR created_at > ?) "
                 "ORDER BY id DESC LIMIT 8", (st["strategy"], time.time() - 5 * 86400))
    out["batches"] = [batch(x["id"]) for x in bs]
    out["cash"] = cash_summary(st) if st["mode"] != "off" else None
    out["events"] = store.recent_events()
    m = etfs.metrics()
    out["etf_metrics_at"] = m.get("at")
    return out
