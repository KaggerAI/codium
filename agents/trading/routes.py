"""
routes.py - /api/admin/trading/* (admin only). Registered from handler.py next to the backtest routes.
"""

import threading

from flask import jsonify, redirect, request

from agents.trading import etfs, service, store
from agents.trading.dhan import DhanError, consume_consent, generate_consent, login_url, parse_expiry

_ETF_JOB = {"running": False}


def register_trading_routes(app, check_admin_auth, start_watcher=True):

    def guard():
        _user, err = check_admin_auth()
        return err

    def fail(e, code=400):
        return jsonify({"error": str(e)}), code

    @app.route("/api/admin/trading/state", methods=["GET"])
    def trading_state():
        err = guard()
        if err:
            return err
        try:
            return jsonify(service.state())
        except Exception as e:
            return fail("%s: %s" % (type(e).__name__, e), 500)

    @app.route("/api/admin/trading/settings", methods=["POST"])
    def trading_settings():
        err = guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        vals = {k: v for k, v in body.items() if k in store.DEFAULTS}
        if "mode" in vals and vals["mode"] not in ("off", "sim", "dhan"):
            return fail("mode must be off, sim or dhan")
        if "strategy" in vals and vals["strategy"] not in {s["id"] for s in service.account_strategies()}:
            return fail("unknown strategy")
        for k in ("capital", "buy_band", "sell_band", "close_sell_band", "callstart_max_elapsed", "tolerance", "min_order"):
            if k in vals:
                vals[k] = float(vals[k])
        for k in ("callstart_min_left", "dip_min_left"):
            if k in vals:
                vals[k] = int(vals[k])
        if body.get("dhan_app_secret"):
            store.set_secret("dhan_app_secret", str(body["dhan_app_secret"]).strip())
        before = store.get_settings()
        st = store.set_settings(vals)
        changed = {k: v for k, v in vals.items() if before.get(k) != v}
        if changed:
            store.event("settings", "changed: %s" % ", ".join("%s=%s" % (k, v) for k, v in changed.items()))
        return jsonify({"settings": st})

    @app.route("/api/admin/trading/token", methods=["POST"])
    def trading_token():
        err = guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        tok = (body.get("token") or "").strip()
        cid = (body.get("client_id") or store.get_settings().get("dhan_client_id") or "").strip()
        if not tok or not cid:
            return fail("paste the access token and your Dhan client ID")
        service.save_token(tok, cid, how="pasted")
        try:
            prof = service.Dhan(tok, cid).profile() or {}
            return jsonify({"ok": True, "profile": {k: prof.get(k) for k in ("dhanClientId", "tokenValidity", "activeSegment", "ddpi")}})
        except DhanError as e:
            return jsonify({"ok": False, "error": "saved, but Dhan refused it: %s" % e})

    @app.route("/api/admin/trading/disconnect", methods=["POST"])
    def trading_disconnect():
        err = guard()
        if err:
            return err
        service.disconnect()
        return jsonify({"ok": True})

    @app.route("/api/admin/trading/dhan/totp", methods=["POST", "DELETE"])
    def trading_dhan_totp():
        """Save PIN + TOTP secret (checked by logging in once; kept only if Dhan accepts them), or remove them."""
        err = guard()
        if err:
            return err
        if request.method == "DELETE":
            service.clear_totp()
            return jsonify({"ok": True})
        body = request.get_json(silent=True) or {}
        try:
            t = service.save_totp(body.get("pin"), body.get("secret"), (body.get("client_id") or "").strip() or None)
        except ValueError as e:
            return fail(e)
        except DhanError as e:
            return fail("Dhan refused the login, so nothing was saved: %s" % e)
        return jsonify({"ok": True, "expiry": t.get("expiry")})

    @app.route("/api/admin/trading/dhan/totp-login", methods=["POST"])
    def trading_dhan_totp_login():
        err = guard()
        if err:
            return err
        try:
            t = service.totp_login("you pressed log in", manual=True)
            return jsonify({"ok": True, "expiry": t.get("expiry")})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/dhan/connect", methods=["GET"])
    def trading_dhan_connect():
        err = guard()
        if err:
            return err
        st = store.get_settings()
        secret = store.get_secret("dhan_app_secret")
        if not (st.get("dhan_app_id") and secret and st.get("dhan_client_id")):
            return fail("save your Dhan client ID, API key and API secret first")
        try:
            cid = generate_consent(st["dhan_app_id"], secret, st["dhan_client_id"])
        except DhanError as e:
            return fail("Dhan refused the API key: %s" % e)
        return redirect(login_url(cid))

    @app.route("/api/admin/trading/dhan/callback", methods=["GET"])
    def trading_dhan_callback():
        err = guard()
        if err:
            return err
        token_id = request.args.get("tokenId") or request.args.get("tokenid")
        if not token_id:
            return redirect("/admin?trading_error=no_token#trading")
        st = store.get_settings()
        try:
            r = consume_consent(st["dhan_app_id"], store.get_secret("dhan_app_secret"), token_id)
            service.save_token(r["accessToken"], r.get("dhanClientId") or st.get("dhan_client_id"),
                               parse_expiry(r.get("expiryTime")), r.get("givenPowerOfAttorney"), how="Dhan login")
        except Exception as e:
            store.event("token", "Dhan login failed: %s" % e)
            return redirect("/admin?trading_error=login_failed#trading")
        return redirect("/admin#trading")

    @app.route("/api/admin/trading/renew", methods=["POST"])
    def trading_renew():
        err = guard()
        if err:
            return err
        try:
            t = service.renew_token()
            return jsonify({"ok": True, "expiry": t.get("expiry")})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/ip", methods=["GET"])
    def trading_ip():
        err = guard()
        if err:
            return err
        out = {"server_ip": service.server_ip()}
        try:
            out["dhan"] = service.broker().get_ip()
        except Exception as e:
            out["dhan_error"] = str(e)
        return jsonify(out)

    @app.route("/api/admin/trading/daily", methods=["POST"])
    def trading_daily():
        err = guard()
        if err:
            return err
        try:
            bid = service.build_daily(force=bool((request.get_json(silent=True) or {}).get("force")))
            return jsonify({"batch": service.batch(bid) if bid else None})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/realign", methods=["POST"])
    def trading_realign():
        err = guard()
        if err:
            return err
        try:
            return jsonify({"batch": service.batch(service.build_realign())})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/batch/<int:bid>/approve", methods=["POST"])
    def trading_approve(bid):
        err = guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        try:
            return jsonify(service.approve(bid, body.get("orders") or [], bool(body.get("decline_unselected"))))
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/place-ready", methods=["POST"])
    def trading_place_ready():
        err = guard()
        if err:
            return err
        try:
            return jsonify(service.place_ready())
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/order/<int:oid>/cancel", methods=["POST"])
    def trading_cancel(oid):
        err = guard()
        if err:
            return err
        try:
            service.cancel_order(oid)
            return jsonify({"ok": True})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/order/<int:oid>/manual", methods=["POST"])
    def trading_manual(oid):
        err = guard()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        try:
            service.mark_manual(oid, body["qty"], body["price"])
            return jsonify({"ok": True})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/sync", methods=["POST"])
    def trading_sync():
        err = guard()
        if err:
            return err
        try:
            return jsonify({"changed": service.sync()})
        except Exception as e:
            return fail(e)

    @app.route("/api/admin/trading/etfs", methods=["GET", "POST"])
    def trading_etfs():
        err = guard()
        if err:
            return err
        if request.method == "POST":
            if _ETF_JOB["running"]:
                return jsonify({"running": True})
            st = store.get_settings()
            s = service.load_report(st["strategy"])
            from agents.cosmic_backtest import dip_lab as L
            indices = set(L.ETF17)
            for c in (s or {}).get("cfg", {}).get("parts") or [(s or {}).get("cfg") or {}]:
                if isinstance(c.get("universe"), list):
                    indices |= set(c["universe"])
            indices |= {p["index"] for p in (s or {}).get("open_positions") or []}

            def job():
                _ETF_JOB["running"] = True
                try:
                    etfs.refresh_metrics(indices)
                except Exception as e:
                    store.event("etfs", "measurement failed: %s" % e)
                finally:
                    _ETF_JOB["running"] = False
            threading.Thread(target=job, daemon=True, name="etf-metrics").start()
            return jsonify({"running": True})
        m = etfs.metrics()
        return jsonify({"running": _ETF_JOB["running"], **m})

    @app.route("/api/admin/trading/sim", methods=["POST"])
    def trading_sim():
        """Simulated broker: reset cash/holdings, add cash, or fill every pending order."""
        err = guard()
        if err:
            return err
        from agents.trading.sim import Sim
        body = request.get_json(silent=True) or {}
        sim = Sim()
        if body.get("action") == "reset":
            sim.reset(float(body.get("cash") or 0), body.get("holdings") or {})
        elif body.get("action") == "add_cash":
            sim.add_cash(float(body.get("amount") or 0))
        elif body.get("action") == "fill":
            sim.fill_all()
            service.sync()
        store.event("sim", "simulated broker: %s" % body.get("action"))
        return jsonify({"ok": True, "funds": sim.funds(), "holdings": sim.holdings()})

    @app.route("/api/admin/trading/test-notify", methods=["POST"])
    def trading_test_notify():
        err = guard()
        if err:
            return err
        from agents.trading import notify
        sent = notify.send(None, "Kagger: test notification", ["This is a test from the My trading tab."])
        return jsonify({"sent": sent})

    if start_watcher:
        service.start_watcher()
