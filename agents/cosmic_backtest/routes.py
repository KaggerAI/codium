"""
Admin API for Cosmic engine backtests.

    GET    /api/admin/cosmic-backtest/runs                         list runs (newest first)
    POST   /api/admin/cosmic-backtest/runs                         start a run {start, end, step, tape, extra_rules, label}
    GET    /api/admin/cosmic-backtest/runs/<run_id>                status + full summary when complete
    GET    /api/admin/cosmic-backtest/runs/<run_id>/status         status only (polling)
    GET    /api/admin/cosmic-backtest/runs/<run_id>/observations   gzipped CSV download
    DELETE /api/admin/cosmic-backtest/runs/<run_id>                delete a run's files

Each run executes `python -m agents.cosmic_backtest.cli --run-dir ...` as its own OS process. A
replay is CPU-bound for minutes; inside the Flask process it would hold the GIL against every web
request, and a dev-server hot reload would kill it. As a child process it does neither, and it
reports progress through the run's status.json, which the status endpoint reads.
"""

import os
import subprocess
import sys
import time

from flask import jsonify, request, send_file

from agents.cosmic_backtest import runner

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_CHILDREN = {}  # run_id -> Popen, so finished children are reaped
_DIP_CHILDREN = {}  # dip-strategy runs, same idea


def _launch(config, run_id):
    run_dir = runner.run_path(run_id)
    os.makedirs(run_dir, exist_ok=True)
    runner.write_json(os.path.join(run_dir, "config.json"), config)
    runner.write_json(os.path.join(run_dir, "status.json"),
                      {"state": "queued", "progress": 0, "message": "Starting worker process",
                       "updated_at": time.time(), "queued_at": time.time()})
    cmd = [sys.executable, "-m", "agents.cosmic_backtest.cli", "--run-dir", run_dir,
           "--start", config["start"], "--end", config["end"], "--step", str(config["step"]),
           "--workers", str(config["workers"])]
    if config["tape"]:
        cmd.append("--tape")
    if config.get("extra_rules"):
        cmd.append("--extra-rules")
    if config["label"]:
        cmd += ["--label", config["label"]]
    if config["refresh_prices"]:
        cmd.append("--refresh-prices")

    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    log = open(os.path.join(run_dir, "log.txt"), "ab")
    proc = subprocess.Popen(cmd, cwd=_REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, **kwargs)
    log.close()
    _CHILDREN[run_id] = proc


def _reap():
    for run_id, proc in list(_CHILDREN.items()):
        code = proc.poll()
        if code is None:
            continue
        _CHILDREN.pop(run_id, None)
        if code != 0:
            # The worker died without writing its own error (killed, import failure): say so.
            path = os.path.join(runner.run_path(run_id), "status.json")
            st = runner.read_json(path, {}) or {}
            if st.get("state") in ("queued", "running"):
                st.update(state="error", error="worker exited with code %s - see log.txt" % code,
                          updated_at=time.time())
                runner.write_json(path, st)
    from agents.cosmic_backtest import dip_runner
    for run_id, proc in list(_DIP_CHILDREN.items()):
        code = proc.poll()
        if code is None:
            continue
        _DIP_CHILDREN.pop(run_id, None)
        if code != 0:
            if run_id == "live":  # the account-strategy refresh (dip_live.py) keeps one status file
                from agents.cosmic_backtest import dip_live
                path = os.path.join(dip_live.live_dir(), "status.json")
            else:
                path = os.path.join(dip_runner.run_path(run_id), "status.json")
            st = dip_runner.read_json(path, {}) or {}
            if st.get("state") in ("queued", "running"):
                st.update(state="error", error="worker exited with code %s - see log.txt" % code,
                          updated_at=time.time())
                dip_runner.write_json(path, st)


# ── Account-strategy refresh (dip_live.py): shared by the admin button and the daily schedule ──────────

DIP_LIVE_SLOT = (18, 30)   # IST, weekdays: NSE closes at 15:30 and TradingView's daily bar is final well before
_DIP_SCHED = {"started": False}


def live_status():
    from agents.cosmic_backtest import dip_live, dip_runner
    st = dip_runner.read_json(os.path.join(dip_live.live_dir(), "status.json"), {}) or {}
    if st.get("state") in ("queued", "running") and time.time() - st.get("updated_at", 0) > runner.STALE_RUNNING_SECONDS:
        st["state"] = "stalled"
    return st


def start_live_refresh(draws=200, fresh_prices=False, trigger="manual"):
    """Start dip_live as a child process unless one is running. Returns (started, error_message)."""
    from agents.cosmic_backtest import dip_live, dip_runner
    _reap()
    if live_status().get("state") in ("queued", "running"):
        return False, "A refresh is already running."
    d = dip_live.live_dir()
    dip_runner.write_json(os.path.join(d, "status.json"),
                          {"state": "queued", "progress": 0, "message": "Starting worker process", "trigger": trigger,
                           "updated_at": time.time(), "queued_at": time.time(), "draws": draws})
    cmd = [sys.executable, "-m", "agents.cosmic_backtest.dip_live", "--draws", str(draws), "--trigger", trigger]
    if fresh_prices:
        cmd.append("--fresh-prices")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    try:
        log = open(os.path.join(d, "log.txt"), "ab")
        proc = subprocess.Popen(cmd, cwd=_REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, **kwargs)
        log.close()
    except Exception as e:
        dip_runner.write_json(os.path.join(d, "status.json"),
                              {"state": "error", "error": "could not start the worker: %s" % e, "updated_at": time.time()})
        return False, "could not start the worker: %s" % e
    _DIP_CHILDREN["live"] = proc
    return True, None


def dip_live_due(now_ist, live_dir):
    """The day's lock-file path if the scheduled refresh should run now, else None.

    Due once per weekday at or after DIP_LIVE_SLOT, so a server that was down at 18:30 catches up when it comes
    back the same evening. On an NSE holiday it still runs; the close is unchanged, so the signal log skips it."""
    if now_ist.weekday() >= 5 or (now_ist.hour, now_ist.minute) < DIP_LIVE_SLOT:
        return None
    lock = os.path.join(live_dir, "scheduled_%s.lock" % now_ist.strftime("%Y%m%d"))
    return None if os.path.exists(lock) else lock


def _dip_live_scheduler():
    import datetime as _dt
    from agents.cosmic_backtest import dip_live
    print("DIP_LIVE_SCHEDULER: online, refresh at %02d:%02d IST on weekdays" % DIP_LIVE_SLOT, file=sys.stderr)
    while True:
        try:
            now = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)   # the server clock is UTC on Azure
            d = dip_live.live_dir()
            lock = dip_live_due(now, d)
            if lock and live_status().get("state") not in ("queued", "running"):
                try:
                    os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY))   # one launch per day, even across processes
                except FileExistsError:
                    lock = None
                if lock:
                    ok, err = start_live_refresh(draws=200, fresh_prices=True, trigger="schedule")
                    print("DIP_LIVE_SCHEDULER: %s" % ("refresh started" if ok else "not started: %s" % err), file=sys.stderr)
                    for f in os.listdir(d):   # keep a week of lock files
                        if f.startswith("scheduled_") and f.endswith(".lock") and f < "scheduled_%s" % (now - _dt.timedelta(days=7)).strftime("%Y%m%d"):
                            os.remove(os.path.join(d, f))
        except Exception as e:
            print("DIP_LIVE_SCHEDULER: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        time.sleep(60)


def start_dip_live_scheduler():
    """Start the daily refresh thread once per process. Set DIP_LIVE_SCHEDULE=0 to turn it off (e.g. locally)."""
    if _DIP_SCHED["started"] or os.getenv("DIP_LIVE_SCHEDULE", "1") == "0":
        return
    import threading
    _DIP_SCHED["started"] = True
    threading.Thread(target=_dip_live_scheduler, daemon=True, name="dip-live-scheduler").start()


def register_cosmic_backtest_routes(app, check_admin_auth, start_schedulers=True):
    """Attach the admin endpoints. `check_admin_auth()` returns (user, error_response)."""

    @app.route("/api/admin/cosmic-backtest/runs", methods=["GET"])
    def cosmic_backtest_list():
        _user, err = check_admin_auth()
        if err:
            return err
        _reap()
        return jsonify({"runs": runner.list_runs()})

    @app.route("/api/admin/cosmic-backtest/runs", methods=["POST"])
    def cosmic_backtest_start():
        _user, err = check_admin_auth()
        if err:
            return err
        _reap()
        busy = runner.active_run()
        if busy:
            return jsonify({"error": "A backtest is already running (%s). Wait for it to finish."
                                     % busy["run_id"], "run_id": busy["run_id"]}), 409
        try:
            config = runner.normalize_config(request.get_json(silent=True) or {})
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        run_id = runner.new_run_id()
        try:
            _launch(config, run_id)
        except Exception as e:
            return jsonify({"error": "could not start the worker: %s" % e}), 500
        return jsonify({"run_id": run_id, "config": config}), 202

    @app.route("/api/admin/cosmic-backtest/runs/<run_id>", methods=["GET"])
    def cosmic_backtest_get(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        try:
            d = runner.run_path(run_id)
        except ValueError:
            return jsonify({"error": "bad run id"}), 400
        if not os.path.isdir(d):
            return jsonify({"error": "run not found"}), 404
        _reap()
        return jsonify({
            "run_id": run_id,
            "status": runner.read_json(os.path.join(d, "status.json"), {}),
            "config": runner.read_json(os.path.join(d, "config.json"), {}),
            "summary": runner.read_json(os.path.join(d, "summary.json")),
        })

    @app.route("/api/admin/cosmic-backtest/runs/<run_id>/status", methods=["GET"])
    def cosmic_backtest_status(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        try:
            d = runner.run_path(run_id)
        except ValueError:
            return jsonify({"error": "bad run id"}), 400
        _reap()
        st = runner.read_json(os.path.join(d, "status.json"))
        if st is None:
            return jsonify({"error": "run not found"}), 404
        return jsonify(st)

    @app.route("/api/admin/cosmic-backtest/runs/<run_id>/observations", methods=["GET"])
    def cosmic_backtest_observations(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        try:
            path = os.path.join(runner.run_path(run_id), "observations.csv.gz")
        except ValueError:
            return jsonify({"error": "bad run id"}), 400
        if not os.path.exists(path):
            return jsonify({"error": "no observations for this run"}), 404
        return send_file(path, as_attachment=True, download_name="%s_observations.csv.gz" % run_id,
                         mimetype="application/gzip")

    @app.route("/api/admin/cosmic-backtest/runs/<run_id>", methods=["DELETE"])
    def cosmic_backtest_delete(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        try:
            d = runner.run_path(run_id)
        except ValueError:
            return jsonify({"error": "bad run id"}), 400
        if not os.path.isdir(d):
            return jsonify({"error": "run not found"}), 404
        st = runner.read_json(os.path.join(d, "status.json"), {}) or {}
        if st.get("state") in ("queued", "running") and time.time() - st.get("updated_at", 0) < runner.STALE_RUNNING_SECONDS:
            return jsonify({"error": "run is still in progress"}), 409
        runner.delete_run(run_id)
        return jsonify({"deleted": run_id})

    # ── Dip-buy strategy on engine bullish calls (agents/cosmic_backtest/dip_runner.py) ──────────
    #   GET    /api/admin/cosmic-dip/runs                    list runs, newest first
    #   POST   /api/admin/cosmic-dip/runs                    start one {draws, label}
    #   GET    /api/admin/cosmic-dip/runs/<run_id>/status    status only (polling)
    #   GET    /api/admin/cosmic-dip/runs/<run_id>/results   results.json (variants, benchmarks, curves)
    #   GET    /api/admin/cosmic-dip/runs/<run_id>/workbook  xlsx download
    #   DELETE /api/admin/cosmic-dip/runs/<run_id>
    from agents.cosmic_backtest import dip_runner

    def _dip_runs():
        runs = dip_runner.list_runs()
        for r in runs:
            st = r["status"]
            if st.get("state") in ("queued", "running") and time.time() - st.get("updated_at", 0) > runner.STALE_RUNNING_SECONDS:
                st["state"] = "stalled"
        return runs

    def _dip_dir(run_id):
        try:
            d = dip_runner.run_path(run_id)
        except ValueError:
            return None, (jsonify({"error": "bad run id"}), 400)
        if not os.path.isdir(d):
            return None, (jsonify({"error": "run not found"}), 404)
        return d, None

    @app.route("/api/admin/cosmic-dip/runs", methods=["GET"])
    def cosmic_dip_list():
        _user, err = check_admin_auth()
        if err:
            return err
        _reap()
        return jsonify({"runs": _dip_runs()})

    @app.route("/api/admin/cosmic-dip/runs", methods=["POST"])
    def cosmic_dip_start():
        _user, err = check_admin_auth()
        if err:
            return err
        _reap()
        busy = [r for r in _dip_runs() if r["status"].get("state") in ("queued", "running")]
        if busy:
            return jsonify({"error": "A strategy run is already in progress (%s)." % busy[0]["run_id"],
                            "run_id": busy[0]["run_id"]}), 409
        body = request.get_json(silent=True) or {}
        try:
            draws = int(body.get("draws") or 200)
        except (TypeError, ValueError):
            return jsonify({"error": "draws must be a number"}), 400
        draws = max(20, min(draws, 500))
        label = str(body.get("label") or "")[:80]
        run_id = dip_runner.new_run_id()
        run_dir = dip_runner.run_path(run_id)
        os.makedirs(run_dir, exist_ok=True)
        dip_runner.write_json(os.path.join(run_dir, "config.json"), {"draws": draws, "label": label})
        dip_runner.write_json(os.path.join(run_dir, "status.json"),
                              {"state": "queued", "progress": 0, "message": "Starting worker process",
                               "updated_at": time.time(), "queued_at": time.time()})
        cmd = [sys.executable, "-m", "agents.cosmic_backtest.dip_runner", "--run-dir", run_dir,
               "--draws", str(draws)]
        if label:
            cmd += ["--label", label]
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
        try:
            log = open(os.path.join(run_dir, "log.txt"), "ab")
            proc = subprocess.Popen(cmd, cwd=_REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, **kwargs)
            log.close()
        except Exception as e:
            return jsonify({"error": "could not start the worker: %s" % e}), 500
        _DIP_CHILDREN[run_id] = proc
        return jsonify({"run_id": run_id, "draws": draws}), 202

    @app.route("/api/admin/cosmic-dip/runs/<run_id>/status", methods=["GET"])
    def cosmic_dip_status(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        d, bad = _dip_dir(run_id)
        if bad:
            return bad
        _reap()
        return jsonify(dip_runner.read_json(os.path.join(d, "status.json"), {}) or {})

    @app.route("/api/admin/cosmic-dip/runs/<run_id>/results", methods=["GET"])
    def cosmic_dip_results(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        d, bad = _dip_dir(run_id)
        if bad:
            return bad
        p = os.path.join(d, "results.json")
        if not os.path.exists(p):
            return jsonify({"error": "this run has no results yet"}), 404
        return send_file(p, mimetype="application/json", max_age=0)

    @app.route("/api/admin/cosmic-dip/runs/<run_id>/workbook", methods=["GET"])
    def cosmic_dip_workbook(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        d, bad = _dip_dir(run_id)
        if bad:
            return bad
        p = os.path.join(d, "cosmic_dip_strategy.xlsx")
        if not os.path.exists(p):
            return jsonify({"error": "no workbook for this run"}), 404
        return send_file(p, as_attachment=True, download_name="%s.xlsx" % run_id,
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    @app.route("/api/admin/cosmic-dip/runs/<run_id>", methods=["DELETE"])
    def cosmic_dip_delete(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        d, bad = _dip_dir(run_id)
        if bad:
            return bad
        st = dip_runner.read_json(os.path.join(d, "status.json"), {}) or {}
        if st.get("state") in ("queued", "running") and time.time() - st.get("updated_at", 0) < runner.STALE_RUNNING_SECONDS:
            return jsonify({"error": "run is still in progress"}), 409
        import shutil
        shutil.rmtree(d, ignore_errors=True)
        return jsonify({"deleted": run_id})

    # ── Account strategies (core + blended) with the next-session signal (dip_live.py) ──────────
    #   GET  /api/admin/cosmic-dip/strategy          {status, results (latest.json or null), signal_log}
    #   POST /api/admin/cosmic-dip/strategy          refresh to the latest close {draws}
    #   PUT  /api/admin/cosmic-dip/strategy/active   choose the strategy being forward tested {id}
    from agents.cosmic_backtest import dip_live

    @app.route("/api/admin/cosmic-dip/strategy", methods=["GET"])
    def cosmic_dip_strategy():
        _user, err = check_admin_auth()
        if err:
            return err
        _reap()
        if request.args.get("status_only"):
            return jsonify({"status": live_status()})
        res = dip_runner.read_json(os.path.join(dip_live.live_dir(), "latest.json"))
        return jsonify({"status": live_status(), "results": res, "signal_log": dip_live.read_signal_log(),
                        "active": dip_live.read_active()})

    @app.route("/api/admin/cosmic-dip/strategy/active", methods=["PUT"])
    def cosmic_dip_strategy_active():
        _user, err = check_admin_auth()
        if err:
            return err
        sid = str((request.get_json(silent=True) or {}).get("id") or "")
        try:
            return jsonify({"active": dip_live.set_active(sid)})
        except ValueError:
            return jsonify({"error": "unknown strategy"}), 400

    @app.route("/api/admin/cosmic-dip/strategy", methods=["POST"])
    def cosmic_dip_strategy_refresh():
        _user, err = check_admin_auth()
        if err:
            return err
        body = request.get_json(silent=True) or {}
        try:
            draws = int(body.get("draws") or 200)
        except (TypeError, ValueError):
            return jsonify({"error": "draws must be a number"}), 400
        ok, msg = start_live_refresh(draws=max(0, min(draws, 500)))
        if not ok:
            return jsonify({"error": msg}), 409 if "already" in msg else 500
        return jsonify({"started": True, "draws": draws}), 202

    if start_schedulers:
        start_dip_live_scheduler()

    # ── Forward ledger of published (LLM) reports: read-only ──────────────────
    #   GET /api/admin/cosmic-ledger/reports                 newest first, ?limit=
    #   GET /api/admin/cosmic-ledger/reports/<run_id>         one report + the inputs the model saw
    #   GET /api/admin/cosmic-ledger/calls                    ?since=ISO-UTC &section=crystal_ball &format=csv
    @app.route("/api/admin/cosmic-ledger/reports", methods=["GET"])
    def cosmic_ledger_reports():
        _user, err = check_admin_auth()
        if err:
            return err
        from agents import cosmic_ledger
        return jsonify({"reports": cosmic_ledger.list_reports(request.args.get("limit", 200, type=int))})

    @app.route("/api/admin/cosmic-ledger/reports/<run_id>", methods=["GET"])
    def cosmic_ledger_report(run_id):
        _user, err = check_admin_auth()
        if err:
            return err
        from agents import cosmic_ledger
        rep = cosmic_ledger.get_report(run_id)
        if rep is None:
            return jsonify({"error": "report not found"}), 404
        return jsonify(rep)

    @app.route("/api/admin/cosmic-ledger/calls", methods=["GET"])
    def cosmic_ledger_calls():
        _user, err = check_admin_auth()
        if err:
            return err
        from agents import cosmic_ledger
        rows = cosmic_ledger.list_calls(request.args.get("since"), request.args.get("section"))
        if request.args.get("format") == "csv":
            import csv
            import io
            buf = io.StringIO()
            cols = list(rows[0].keys()) if rows else ["run_id"]
            w = csv.DictWriter(buf, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
            data = io.BytesIO(buf.getvalue().encode("utf-8"))
            return send_file(data, as_attachment=True, download_name="cosmic_ledger_calls.csv",
                             mimetype="text/csv")
        return jsonify({"calls": rows})
