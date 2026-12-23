"""
store.py - SQLite for the trading module: /home/trading.db on Azure (persists across restarts), ~/.kagger/trading.db locally.

Tables
  settings  key -> JSON value
  lots      your holdings per strategy lot (model_key = "<part>:<index>:<model fill day>")
  batches   one set of proposed orders: kind 'daily' (after a close) or 'realign' (start-up / catch-up)
  orders    each order, its approval, placement and fill
  declined  strategy lots you chose not to copy (never proposed again)
  events    audit log of everything that happened
  notes     notifications sent (key -> time), so each is sent once

Secrets (the Dhan token, API secret) are encrypted with Fernet. The key comes from TRADING_KEY (an env var /
app setting; generate one with `python -m agents.trading.store --new-key`) or, if unset, a key file next to the DB.
"""

import json
import os
import sqlite3
import sys
import threading
import time

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Never inside the repo: handler.py serves the repo folder as static files (static_folder='.'), so a DB or key file
# there could be downloaded. /home is outside the app folder (/app) on Azure; locally it goes to ~/.kagger.
if os.path.exists("/home") and os.name != "nt":
    DB_PATH = "/home/trading.db"
else:
    DB_PATH = os.path.join(os.path.expanduser("~"), ".kagger", "trading.db")

_LOCK = threading.RLock()
_INIT = {"done": False}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL, model_key TEXT NOT NULL, part INTEGER,
    idx TEXT NOT NULL, etf TEXT NOT NULL, security_id TEXT, isin TEXT, qty INTEGER NOT NULL, avg_price REAL NOT NULL,
    opened_on TEXT, source TEXT, exit_rule TEXT, status TEXT NOT NULL DEFAULT 'open', closed_on TEXT,
    exit_price REAL, realized REAL DEFAULT 0, updated_at REAL);
CREATE INDEX IF NOT EXISTS lots_open ON lots (strategy, status);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL, kind TEXT NOT NULL, as_of TEXT, session TEXT,
    status TEXT NOT NULL, created_at REAL, updated_at REAL, info TEXT);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL, side TEXT NOT NULL, idx TEXT, etf TEXT NOT NULL,
    security_id TEXT, isin TEXT, qty INTEGER NOT NULL, ref_price REAL, limit_price REAL, value REAL,
    timing TEXT NOT NULL, status TEXT NOT NULL, priority INTEGER DEFAULT 0, reason TEXT, allocs TEXT,
    selected INTEGER DEFAULT 1, correlation_id TEXT, broker_order_id TEXT, filled_qty INTEGER DEFAULT 0,
    avg_price REAL, applied_qty INTEGER DEFAULT 0, error TEXT, info TEXT, created_at REAL, updated_at REAL,
    placed_at REAL);
CREATE INDEX IF NOT EXISTS orders_batch ON orders (batch_id);
CREATE TABLE IF NOT EXISTS declined (strategy TEXT NOT NULL, model_key TEXT NOT NULL, at REAL,
    PRIMARY KEY (strategy, model_key));
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, msg TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS notes (k TEXT PRIMARY KEY, ts REAL, subject TEXT);
"""

DEFAULTS = {
    "mode": "off",                 # off | sim | dhan
    "strategy": "wide_other",      # the one strategy your account follows
    "capital": 10_000_000,         # sizes are % of this notional account (+ your strategy P&L), not of your cash
    "buy_band": 0.015,             # buy limit = reference price x (1 + band)
    "sell_band": 0.015,            # sell limit at the open = reference price x (1 - band)
    "close_sell_band": 0.005,      # sells due at a close: limit = last price x (1 - band), placed at 15:15 IST
    "catch_up": True,              # propose strategy lots you don't hold while they are still worth entering
    "callstart_max_elapsed": 0.5,  # call-start lots: at most this share of the 182-day hold gone
    "callstart_min_left": 40,      # ... and at least this many sessions left
    "dip_min_left": 60,            # dip-buy lots: at least this many sessions left before the window ends
    "min_order": 2000,             # skip orders under Rs 2,000
    "tolerance": 0.005,            # realign: ignore index gaps under 0.5% of the account
    "notify_email": "",
    "telegram_chat_id": "",
    "auto_renew": True,            # renew the 24-hour Dhan token before it lapses (Dhan's RenewToken)
    "dhan_client_id": "",
    "dhan_app_id": "",
}


def _ascii(s):
    return str(s).encode("ascii", "replace").decode("ascii")


def log(msg):
    print("TRADING: %s" % _ascii(msg), file=sys.stderr, flush=True)


def connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    if not _INIT["done"]:
        with _LOCK:
            conn.executescript(SCHEMA)
            conn.commit()
            _INIT["done"] = True
    return conn


def q(sql, args=(), one=False):
    with _LOCK:
        conn = connect()
        try:
            cur = conn.execute(sql, args)
            rows = [dict(r) for r in cur.fetchall()]
            conn.commit()
            return (rows[0] if rows else None) if one else rows
        finally:
            conn.close()


def claim_close_order(oid, qty, value):
    """Only one of the watcher and a concurrent manual placement can send this order."""
    with _LOCK:
        conn = connect()
        try:
            cur = conn.execute(
                "UPDATE orders SET status='placing', qty=?, value=?, updated_at=? "
                "WHERE id=? AND status IN ('approved','scheduled') AND timing='close' AND qty>=?",
                (qty, value, time.time(), oid, qty))
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()


def run(sql, args=()):
    with _LOCK:
        conn = connect()
        try:
            cur = conn.execute(sql, args)
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# settings and secrets
# ---------------------------------------------------------------------------

def get_settings():
    out = dict(DEFAULTS)
    for r in q("SELECT k, v FROM settings WHERE k NOT LIKE 'secret:%'"):
        try:
            out[r["k"]] = json.loads(r["v"])
        except Exception:
            pass
    return out


def set_settings(values):
    for k, v in values.items():
        if k not in DEFAULTS:
            continue
        run("INSERT INTO settings (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (k, json.dumps(v)))
    return get_settings()


def _fernet():
    from cryptography.fernet import Fernet
    key = os.getenv("TRADING_KEY")
    if not key:
        path = os.path.join(os.path.dirname(DB_PATH), "trading.key")
        if not os.path.exists(path):
            with open(path, "wb") as f:
                f.write(Fernet.generate_key())
            try:
                os.chmod(path, 0o600)
            except Exception:
                pass
        with open(path, "rb") as f:
            key = f.read().strip()
    return Fernet(key if isinstance(key, bytes) else key.encode())


def set_secret(name, value):
    if value is None:
        run("DELETE FROM settings WHERE k = ?", ("secret:" + name,))
        return
    tok = _fernet().encrypt(json.dumps(value).encode()).decode()
    run("INSERT INTO settings (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", ("secret:" + name, tok))


def get_secret(name):
    r = q("SELECT v FROM settings WHERE k = ?", ("secret:" + name,), one=True)
    if not r:
        return None
    try:
        return json.loads(_fernet().decrypt(r["v"].encode()).decode())
    except Exception as e:
        log("could not decrypt %s (%s): was TRADING_KEY changed?" % (name, type(e).__name__))
        return None


# ---------------------------------------------------------------------------
# events and notes
# ---------------------------------------------------------------------------

def event(kind, msg, data=None):
    log("%s: %s" % (kind, msg))
    run("INSERT INTO events (ts, kind, msg, data) VALUES (?, ?, ?, ?)",
        (time.time(), kind, msg, json.dumps(data, default=str) if data is not None else None))


def recent_events(limit=80):
    return q("SELECT id, ts, kind, msg FROM events ORDER BY id DESC LIMIT ?", (limit,))


def note_sent(key):
    return q("SELECT k FROM notes WHERE k = ?", (key,), one=True) is not None


def mark_note(key, subject):
    run("INSERT OR REPLACE INTO notes (k, ts, subject) VALUES (?, ?, ?)", (key, time.time(), subject))


if __name__ == "__main__":
    if "--new-key" in sys.argv:
        from cryptography.fernet import Fernet
        print(Fernet.generate_key().decode())
