"""
planner.py - the strategy's paper account -> orders for your account (pure functions; service.py does the I/O).

Your account mirrors the paper account, scaled to a notional account: Rs `capital` (default Rs 1 crore) plus your
strategy P&L. Sizes never depend on the cash in Dhan; the cash only decides when orders can go in.

Lots. Each paper-account lot has a key "<part>:<index>:<fill day>". Your lots carry the key of the lot they copy,
so you sell when the paper account sells (window end, end of the holding period, or the 25% stop), whatever you paid.

Daily batch (after each close, for the next session):
  1. sells: your lots whose paper lot is due (at the close on its last day, or at the open after a stop), and lots
     the paper account has already sold (caught up at the next open);
  2. new buys: tonight's buy signals, size % x your notional account;
  3. catch-up buys: paper lots you don't hold, haven't declined, that are still worth entering (call-start lots
     with at most half the holding period gone and 40+ sessions left; dip lots with 60+ sessions left), at the paper
     lot's current weight. Buys that missed for lack of cash come back this way while they still qualify.
Realign (start-up, or any time): the same targets, but against what Dhan says you hold: index by index, buy the
gap or sell the excess; ETFs the strategy doesn't hold are recommended for sale (equity ones ticked; gold, silver,
liquid, debt and global ones listed unticked).
"""

import math

import numpy as np
import pandas as pd

from agents.cosmic_backtest import dip_gold

BUY_COST = 0.0010     # brokerage, STT and charges allowance on a buy (the backtest uses about 0.07%)
SELL_COST = 0.0010
GOLD_KEY = "2:GOLD:trend"  # one position, including partial buys and reductions


def _d(x):
    return pd.Timestamp(x).date().isoformat()


def next_weekday(day):
    n = pd.Timestamp(day) + pd.Timedelta(days=1)
    while n.weekday() >= 5:
        n += pd.Timedelta(days=1)
    return n


def sessions(a, b):
    """Weekday sessions from a (exclusive) to b (inclusive)."""
    return int(np.busday_count(_d(next_weekday(a)), _d(next_weekday(b))))


def part_of(s):
    """{rule-set name: part number} for a combo strategy report; {} otherwise."""
    return {p.get("rules"): p.get("part", k) for k, p in enumerate(s.get("signal", {}).get("parts") or [])}


def model_lots(s):
    """The paper account's open lots with key, exit day and how much of the hold is left."""
    as_of = s["signal"]["as_of"]
    out = []
    for p in s.get("open_positions") or []:
        part = int(p.get("part", 0) or 0)
        start = bool(p.get("sell_by")) and (p.get("call_start", True) if "call_start" in p else True)
        exit_day = p["sell_by"] if start else p["window_end"]
        left = sessions(as_of, exit_day)
        total = max(1, sessions(p["fill_day"], exit_day) + 1)
        out.append({"key": "%d:%s:%s" % (part, p["index"], p["fill_day"]), "part": part, "index": p["index"],
                    "etf": p.get("etf"), "fill_day": p["fill_day"], "weight": float(p.get("weight") or 0),
                    "kind": "hold" if start else "window", "exit_day": exit_day, "stop_level": p.get("stop_level"),
                    "close": float(p["entry"]) * (1 + float(p.get("ret") or 0)), "entry": float(p["entry"]),
                    "left": left, "elapsed": 1 - left / total, "rules": p.get("rules"),
                    "driver": p.get("driver"), "window_end": p.get("window_end")})
    return out


def due_exits(mlots, next_session):
    """{key: (timing, why)} for paper lots sold at the next session (the same rules as dip_live's signal)."""
    after = next_weekday(next_session)
    due = {}
    for m in mlots:
        if m["kind"] == "window" and m["stop_level"] is not None and m["close"] <= m["stop_level"]:
            due[m["key"]] = ("open", "stop: closed 25% or more below the paper lot's entry")
        elif pd.Timestamp(m["exit_day"]) < after:
            due[m["key"]] = ("close", ("the holding period ends" if m["kind"] == "hold" else "the call's window ends")
                             + ": sell at the close on %s" % _d(next_session))
    return due


def worth_entering(m, settings):
    """Is a paper lot you don't hold still worth buying now? (from the 20 Dec study of late entries)"""
    if m["kind"] == "hold":
        ok = m["elapsed"] <= settings["callstart_max_elapsed"] and m["left"] >= settings["callstart_min_left"]
        why = "%.0f%% of the hold gone, %d sessions left" % (m["elapsed"] * 100, m["left"])
    else:
        ok = m["left"] >= settings["dip_min_left"]
        why = "%d sessions left in the call's window" % m["left"]
    return ok, why


def resolve_keys(my_lots, mlots, as_of):
    """Match each of your open lots to a paper lot. A lot bought on a signal is keyed by the expected fill day; a
    market holiday moves the paper fill a day or two later, so a missing key is matched to the same part and index
    filled within 7 days after it. Returns {lot id: key or None} (None = the paper account has sold it)."""
    keys = {m["key"]: m for m in mlots}
    taken, out = set(), {}
    for l in sorted(my_lots, key=lambda l: l["opened_on"] or ""):
        if l["model_key"] in keys and l["model_key"] not in taken:
            out[l["id"]] = l["model_key"]
            taken.add(l["model_key"])
            continue
        part, idx, day = l["model_key"].split(":")
        if day >= as_of:      # bought for a session the paper account hasn't reached yet
            out[l["id"]] = l["model_key"]
            continue
        near = [m for m in mlots if m["part"] == int(part) and m["index"] == idx and m["key"] not in taken
                and day <= m["fill_day"] <= _d(pd.Timestamp(day) + pd.Timedelta(days=7))]
        if near:
            out[l["id"]] = near[0]["key"]
            taken.add(near[0]["key"])
        else:
            out[l["id"]] = None
    return out


def notional(settings, lots, price):
    """Rs capital + realised P&L of every lot + open P&L at today's prices."""
    v = float(settings["capital"])
    for l in lots:
        v += float(l.get("realized") or 0)
        if l["status"] == "open" and l["qty"] > 0:
            px = price(l["etf"])
            if px:
                v += l["qty"] * (px - l["avg_price"])
    return v


def round_tick(x, tick=0.01, up=True):
    n = x / tick
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * tick, 2)


def _buy(idx, etf_pick, value, price, settings, allocs, reason, priority, timing="open"):
    if not etf_pick or not price:
        return {"skip": True, "idx": idx, "value": value,
                "reason": reason + ("; no ETF on this index" if not etf_pick else "; no price for %s" % etf_pick["etf"])}
    limit = round_tick(price * (1 + settings["buy_band"]), up=True)
    qty = int(value // limit)
    if qty <= 0 or qty * limit < settings["min_order"]:
        return {"skip": True, "idx": idx, "value": value, "reason": reason + "; under the Rs %s minimum order" % f"{settings['min_order']:,}"}
    return {"side": "BUY", "idx": idx, "etf": etf_pick["etf"], "qty": qty, "ref_price": price, "limit_price": limit,
            "value": qty * limit, "timing": timing, "priority": priority, "reason": reason, "allocs": allocs,
            "info": {"pick": etf_pick, "target_value": value}}


def _sell(etf, idx, qty, price, settings, allocs, reason, priority, timing="open", selected=True, info=None):
    band = settings["close_sell_band"] if timing == "close" else settings["sell_band"]
    limit = round_tick(price * (1 - band), up=False) if price else None
    return {"side": "SELL", "idx": idx, "etf": etf, "qty": int(qty), "ref_price": price, "limit_price": limit,
            "value": qty * (price or 0), "timing": timing, "priority": priority, "reason": reason, "allocs": allocs,
            "selected": selected, "info": info or {}}


def _alloc_frac(items):
    """[(key, value, extra)] -> allocs with each key's share of the order."""
    tot = sum(v for _k, v, _e in items) or 1.0
    return [dict(e, key=k, frac=v / tot) for k, v, e in items]


def _gold_order(plan, sig, settings, lots, price, busy, declined, pending, external_qty=0):
    """Resize the tracked gold position. Never sell unassigned broker holdings."""
    gold = sig.get("gold")
    if not gold or busy:
        return
    value = plan["notional"]
    px = gold["close"]
    owned = [l for l in lots if l["etf"] == dip_gold.SYMBOL and l["qty"] > 0]
    qty = sum(l["qty"] for l in owned)
    held = (qty + external_qty) * px
    equity = 0.
    for lot in lots if gold["target"] > 0 else ():
        if lot["etf"] != dip_gold.SYMBOL:
            mark = price(lot["etf"])
            if not mark:
                plan.setdefault("skipped", []).append(dict(idx="GOLD", reason="Missing equity price for gold sizing"))
                return
            equity += lot["qty"] * mark
    # No credit for prospective sales. Reserve capacity for the paper equity book,
    # additional catch-ups and any previously approved buys that are still pending.
    purchases = sum(o["value"] for o in plan["orders"] if o["side"] == "BUY")
    paper_room = 1 - sig["invested_after"] + gold["projected"]
    room = min(value - equity - (purchases + pending) * (1 + BUY_COST), value * paper_room)
    delta = dip_gold.order_value(gold["target"], value, held, room - held, gold["max_units"] * px)
    why = ("GOLDBEES at the close · %.2f%% trend target before cash limits · 25%% cash reserve · "
           "10%% volume limit" % (gold["target"] * 100))
    # All fills share one position, but declining this order must not turn
    # off every future purchase on that position.
    decline_key = GOLD_KEY + ":" + sig["next_session"]
    if delta > 0 and decline_key not in declined:
        alloc = dict(key=GOLD_KEY, decline_key=decline_key, frac=1., part=2, idx="GOLD", kind="gold", rules="gold")
        order = _buy("GOLD", {"etf": dip_gold.SYMBOL}, delta / (1 + BUY_COST), px, settings,
                     [alloc], why, 100, timing="close")
        if order.get("skip"):
            plan.setdefault("skipped", []).append(order)
            return
        order["info"]["reserve"] = value * dip_gold.RESERVE
    elif delta < 0 and qty:
        units = min(qty, gold["max_units"], int(math.floor(-delta / px + 1e-8)))
        if not units:
            return
        left, allocs = units, []
        for lot in owned:
            n = min(lot["qty"], left)
            allocs.append(dict(lot_id=lot["id"], key=lot["model_key"], qty=n))
            left -= n
            if not left:
                break
        order = _sell(dip_gold.SYMBOL, "GOLD", units, px, settings, allocs, why, 100, timing="close")
    else:
        return
    order["info"].update(gold_rebalance=True, mode=settings["mode"])
    plan["orders"].append(order)


def daily_plan(s, settings, lots, declined, busy_keys, busy_lots, pick, price, value=None,
               pending_value=0., external_gold=0):
    """Orders for the next session. lots: your open lots of this strategy; declined: keys you chose not to copy;
    busy_keys / busy_lots: keys and lot ids already in an order that is approved, placed or waiting for cash.
    pick(idx, value) -> ETF pick; price(symbol) -> price."""
    sig = s["signal"]
    as_of, nxt = sig["as_of"], sig["next_session"]
    mlots = model_lots(s)
    by_key = {m["key"]: m for m in mlots}
    due = due_exits(mlots, nxt)
    equity_lots = [l for l in lots if l["model_key"] != GOLD_KEY]
    match = resolve_keys(equity_lots, mlots, as_of)
    value = value if value is not None else notional(settings, lots, price)
    orders, skipped = [], []

    # 1. sells
    sells = {}
    for l in equity_lots:
        if l["id"] in busy_lots or l["qty"] <= 0:
            continue
        key = match.get(l["id"])
        if key is None:
            timing, why = "open", "the paper account has already sold this lot; catching up at the next open"
        elif key in due:
            timing, why = due[key]
        else:
            continue
        g = sells.setdefault((l["etf"], timing), {"idx": l["idx"], "qty": 0, "allocs": [], "why": set()})
        g["qty"] += l["qty"]
        g["allocs"].append({"lot_id": l["id"], "key": l["model_key"], "qty": l["qty"]})
        g["why"].add(why)
    for (etf, timing), g in sells.items():
        orders.append(_sell(etf, g["idx"], g["qty"], price(etf), settings, g["allocs"], "; ".join(sorted(g["why"])),
                            priority=0 if timing == "open" else 1, timing=timing))

    held_keys = {match.get(l["id"]) for l in lots if l["qty"] > 0}

    # 2. new buys from tonight's signal
    parts = sig.get("parts") or [dict(sig, part=0)]
    new = {}
    for p in parts:
        for a in p.get("actions") or []:
            if a.get("type") != "BUY":
                continue
            k = int(p.get("part", 0) or 0)
            key = "%d:%s:%s" % (k, a["index"], nxt)
            if key in busy_keys:
                continue
            v = float(a["size_pct"]) * value
            hold = bool(a.get("sell_by"))
            extra = {"part": k, "idx": a["index"], "kind": "hold" if hold else "window",
                     "exit_day": a.get("sell_by") or (a.get("window") or {}).get("end") or a.get("window_end"),
                     "rules": a.get("rules"), "size_pct": a["size_pct"]}
            new.setdefault(a["index"], []).append((key, v, extra))
    pri = 10
    for idx, items in new.items():
        v = sum(x[1] for x in items)
        why = "new signal: %s" % ", ".join("%s %.2f%% of the account" % (x[2].get("rules") or "buy", x[2]["size_pct"] * 100)
                                            for x in items)
        o = _buy(idx, pick(idx, v), v, price((pick(idx, v) or {}).get("etf")), settings, _alloc_frac(items), why, pri)
        (skipped if o.get("skip") else orders).append(o)
        pri += 1

    # 3. catch-up buys
    if settings.get("catch_up"):
        cu = {}
        for m in mlots:
            if m["key"] in held_keys or m["key"] in declined or m["key"] in busy_keys or m["key"] in due:
                continue
            ok, why = worth_entering(m, settings)
            if not ok:
                continue
            extra = {"part": m["part"], "idx": m["index"], "kind": m["kind"], "exit_day": m["exit_day"],
                     "rules": m["rules"], "stop_level": m["stop_level"], "why": why}
            cu.setdefault(m["index"], []).append((m["key"], m["weight"] * value, extra))
        pri = 50
        for idx, items in cu.items():
            v = sum(x[1] for x in items)
            why = "catch-up: %d paper lot%s you don't hold (%s)" % (len(items), "s" if len(items) > 1 else "",
                                                                   "; ".join(sorted({x[2]["why"] for x in items}))[:160])
            pk = pick(idx, v)
            o = _buy(idx, pk, v, price((pk or {}).get("etf")), settings, _alloc_frac(items), why, pri)
            (skipped if o.get("skip") else orders).append(o)
            pri += 1
    plan = {"as_of": as_of, "session": nxt, "notional": value, "orders": orders, "skipped": skipped,
            "model_open": len(mlots)}
    busy = GOLD_KEY in busy_keys or any(l["id"] in busy_lots for l in lots if l["model_key"] == GOLD_KEY)
    _gold_order(plan, sig, settings, lots, price, busy, declined, pending_value, external_gold)
    return plan


def realign_plan(s, settings, lots, declined, holdings, pick, price, index_of, kind_of, value=None, busy_keys=(), pending=None):
    """Start-up / realign: targets index by index against what you actually hold (holdings from Dhan).
    busy_keys: lots with a buy already approved (placed or waiting for cash); pending: {index: value of those buys},
    counted as held so nothing is bought twice."""
    pending = pending or {}
    sig = s["signal"]
    as_of, nxt = sig["as_of"], sig["next_session"]
    mlots = model_lots(s)
    due = due_exits(mlots, nxt)
    match = resolve_keys([l for l in lots if l["model_key"] != GOLD_KEY], mlots, as_of)
    held_keys = {match.get(l["id"]) for l in lots if l["qty"] > 0}
    value = value if value is not None else notional(settings, lots, price)
    tol = settings["tolerance"] * value
    ledger_qty = {}
    for l in lots:
        if l["status"] == "open":
            ledger_qty[l["etf"].upper()] = ledger_qty.get(l["etf"].upper(), 0) + l["qty"]

    targets, lines = {}, []
    for m in mlots:
        if m["key"] in due:
            lines.append({"key": m["key"], "index": m["index"], "weight": m["weight"], "use": False, "why": "sold at the next session"})
            continue
        if m["key"] in held_keys:
            ok, why = True, "you hold it"
        elif m["key"] in busy_keys:
            ok, why = True, "a buy for it is already approved"
        elif m["key"] in declined:
            ok, why = False, "you declined it"
        else:
            ok, why = worth_entering(m, settings)
            why = ("worth entering: " if ok else "too late to enter: ") + why
        lines.append({"key": m["key"], "index": m["index"], "weight": m["weight"], "use": ok, "why": why,
                      "exit_day": m["exit_day"], "fill_day": m["fill_day"], "rules": m["rules"]})
        if ok:
            targets.setdefault(m["index"], []).append(m)

    # what you hold, by index (any ETF on that index counts)
    held = {}
    others = []
    external_gold = 0
    for h in holdings:
        if sig.get("gold") and h["symbol"].upper() == dip_gold.SYMBOL:
            external_gold = max(0, h["qty"] - ledger_qty.get(dip_gold.SYMBOL, 0))
            continue
        if not str(h.get("isin") or "").startswith("INF") and not index_of(h["symbol"]) and not h["symbol"].upper().startswith("SIM"):
            continue    # a stock, not an ETF: left alone
        idx = index_of(h["symbol"])
        px = h.get("ltp") or price(h["symbol"]) or h["avg_price"]
        if idx and idx in targets:
            held.setdefault(idx, []).append(dict(h, price=px))
        else:
            free = h["qty"] - ledger_qty.get(h["symbol"].upper(), 0)   # strategy lots leave through the daily batch
            if free > 0:
                others.append(dict(h, qty=free, price=px, idx=idx))

    orders, adopt = [], []
    pri = 0
    for h in others:     # ETFs the strategy doesn't hold now: recommend selling to free cash
        k = kind_of(h["symbol"])
        eq = k == "equity"
        gain = (h["price"] - h["avg_price"]) * h["qty"]
        why = ("not in the strategy's open positions: selling frees about Rs %s" % f"{h['price'] * h['qty']:,.0f}"
               if eq else "%s ETF, kept by default: tick to sell and free about Rs %s" % (k, f"{h['price'] * h['qty']:,.0f}"))
        orders.append(_sell(h["symbol"], h.get("idx"), h["qty"], h["price"], settings, [], why, pri, selected=eq,
                            info={"unrealised": gain, "avg_price": h["avg_price"], "kind": k, "existing": True,
                                  "available_qty": h.get("available_qty"), "t1_qty": h.get("t1_qty")}))
        pri += 1

    pri = 20
    for idx, ms in targets.items():
        target = sum(m["weight"] for m in ms) * value
        hs = held.get(idx, [])
        have = sum(h["qty"] * h["price"] for h in hs) + pending.get(idx, 0.0)
        gap = target - have
        hsyms = [h["symbol"] for h in hs]
        if gap > max(tol, settings["min_order"]):
            # the buy goes to the lots you don't hold, in proportion to their weight
            missing = [m for m in ms if m["key"] not in held_keys and m["key"] not in busy_keys]
            items = [(m["key"], m["weight"], {"part": m["part"], "idx": idx, "kind": m["kind"], "exit_day": m["exit_day"],
                                             "rules": m["rules"], "stop_level": m["stop_level"]}) for m in (missing or ms)]
            pk = pick(idx, gap, hsyms)
            o = _buy(idx, pk, gap, price((pk or {}).get("etf")), settings, _alloc_frac(items),
                     "target Rs %s (%d lots, %.1f%% of the account), you hold Rs %s" % (
                         f"{target:,.0f}", len(ms), 100 * target / value, f"{have:,.0f}"), pri)
            if not o.get("skip"):
                orders.append(o)
            pri += 1
        elif gap < -max(tol, settings["min_order"]) and hs:
            excess = -gap
            for h in sorted(hs, key=lambda h: h["qty"] * h["price"]):
                if excess <= 0:
                    break
                n = min(h["qty"], int(math.ceil(excess / h["price"])))
                orders.append(_sell(h["symbol"], idx, n, h["price"], settings, [],
                                    "more than the strategy holds on this index (target Rs %s, you hold Rs %s)" % (
                                        f"{target:,.0f}", f"{have:,.0f}"), pri,
                                    info={"unrealised": (h["price"] - h["avg_price"]) * n, "avg_price": h["avg_price"],
                                          "existing": True}))
                excess -= n * h["price"]
                pri += 1
        # holdings on this index that are not in your ledger yet get adopted as strategy lots (after any sell above)
        for h in hs:
            ledger = sum(l["qty"] for l in lots if l["etf"].upper() == h["symbol"].upper() and l["status"] == "open")
            extra = h["qty"] - ledger
            if extra > 0:
                adopt.append({"symbol": h["symbol"], "idx": idx, "qty": extra, "avg_price": h["avg_price"],
                              "security_id": h.get("security_id"), "isin": h.get("isin"),
                              "lots": [{"key": m["key"], "part": m["part"], "weight": m["weight"], "kind": m["kind"],
                                        "exit_day": m["exit_day"], "stop_level": m["stop_level"]} for m in ms]})
    plan = {"as_of": as_of, "session": nxt, "notional": value, "orders": orders, "lines": lines, "adopt": adopt,
            "targets": {k: sum(m["weight"] for m in v) * value for k, v in targets.items()}}
    _gold_order(plan, sig, settings, lots, price, GOLD_KEY in busy_keys, declined,
                sum(pending.values()), external_gold)
    return plan


def cash_check(orders, available):
    """What the selected, not yet placed buys need against the cash in Dhan, and how sells help.
    Returns need / available / shortfall now / shortfall if you wait for the sells / which buys fit now."""
    open_states = {"proposed", "approved", "awaiting_funds", "scheduled"}
    # Only the opening buys can need a top-up. Gold buys shrink to fit at the
    # close, and proceeds from a closing sale cannot pay for opening orders.
    buys = sorted([o for o in orders if o["side"] == "BUY" and o.get("timing") != "close"
                   and o.get("selected", 1) and o["status"] in open_states],
                  key=lambda o: o.get("priority", 0))
    sells = [o for o in orders if o["side"] == "SELL" and o.get("timing") != "close" and o.get("selected", 1)
             and o["status"] in open_states | {"placing", "placed"}]
    need = sum(o["qty"] * o["limit_price"] * (1 + BUY_COST) for o in buys)
    freed = sum(o["qty"] * (o["ref_price"] or 0) * (1 - SELL_COST) for o in sells)
    fit, left = [], available
    for o in buys:
        c = o["qty"] * o["limit_price"] * (1 + BUY_COST)
        if c <= left:
            fit.append(o["id"])
            left -= c
    up = lambda x: float(math.ceil(max(0.0, x) / 1000.0) * 1000)
    return {"need": need, "available": available, "sells_free": freed,
            "add_now": up(need - available), "add_if_wait": up(need - available - freed),
            "fits_now": fit, "all_fit": len(fit) == len(buys), "buys": len(buys)}
