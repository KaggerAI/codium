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

# NSE sends the official index closes when the closing auction ends (15:41:20 IST on 18 Dec 2026), and the anonymous
# TradingView feed is 15 minutes behind ("delayed_streaming_900"), so they reach it around 15:56-16:00.
DIP_LIVE_SLOT = (16, 5)    # IST, weekdays: the first check for the day's official close (not before dip_prices.CLOSE_FINAL)
DIP_LIVE_LAST = (22, 0)    # IST: no checks from here on
DIP_LIVE_EVERY = 5         # minutes between checks
DIP_LIVE_EVERY_NO_BAR = 30 # minutes between checks while there is no bar for the day (a holiday, most likely)
DIP_LIVE_MAX_RUNS = 3      # scheduled runs a day at most
_DIP_SCHED = {"started": False}


def live_status():
    from agents.cosmic_backtest import dip_live, dip_runner
    st = dip_runner.read_json(os.path.join(dip_live.live_dir(), "status.json"), {}) or {}
    if st.get("state") in ("queued", "running") and time.time() - st.get("updated_at", 0) > runner.STALE_RUNNING_SECONDS:
        st["state"] = "stalled"
    return st


def start_live_refresh(draws=200, fresh_prices=False, trigger="manual", accept=(), replace=()):
    """Start dip_live as a child process unless one is running. Returns (started, error_message).
    `accept` / `replace` (index tickers) end a held price update: see dip_prices.fetch_all."""
    from agents.cosmic_backtest import dip_live, dip_runner
    _reap()
    if live_status().get("state") in ("queued", "running"):
        return False, "A refresh is already running."
    d = dip_live.live_dir()
    dip_runner.write_json(os.path.join(d, "status.json"),
                          {"state": "queued", "progress": 0, "message": "Starting worker process", "trigger": trigger,
                           "updated_at": time.time(), "queued_at": time.time(), "draws": draws})
    cmd = [sys.executable, "-m", "agents.cosmic_backtest.dip_live", "--draws", str(draws), "--trigger", trigger]
    if fresh_prices or accept or replace:
        cmd.append("--fresh-prices")
    if accept:
        cmd += ["--accept"] + list(accept)
    if replace:
        cmd += ["--replace"] + list(replace)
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


def dip_live_has_close(live_dir, day):
    """Whether the latest results run to `day`'s close (a datetime.date)."""
    from agents.cosmic_backtest import dip_runner
    last = (dip_runner.read_json(os.path.join(live_dir, "latest.json"), {}) or {}).get("prices_last_day") or ""
    return last >= day.isoformat()


def dip_live_tick(now_ist, d, probe=None):
    """One check of the schedule. Returns "started", "waiting", "no bar", "not started: ..." or None (nothing due).

    On weekdays from DIP_LIVE_SLOT until DIP_LIVE_LAST, every DIP_LIVE_EVERY minutes (DIP_LIVE_EVERY_NO_BAR while
    TradingView has no bar for the day) while the results don't reach
    the day's close: ask TradingView whether its daily bars carry NSE's official close yet (dip_prices.probe_settled
    compares them with NSE's own index API; since the closing auction its close arrives some time after the 15:30
    session end) and start the refresh once they do. A run that still misses the close (one index not settled at download) is tried again, up to
    DIP_LIVE_MAX_RUNS a day. On an NSE holiday there is no bar for the day, so nothing runs. The day's checks are
    kept in schedule_<yyyymmdd>.json next to the results."""
    import datetime as _dt
    from agents.cosmic_backtest import dip_prices, dip_runner
    if now_ist.weekday() >= 5 or not (DIP_LIVE_SLOT <= (now_ist.hour, now_ist.minute) < DIP_LIVE_LAST):
        return None
    if dip_live_has_close(d, now_ist.date()) or live_status().get("state") in ("queued", "running"):
        return None
    path = os.path.join(d, "schedule_%s.json" % now_ist.strftime("%Y%m%d"))
    st = dip_runner.read_json(path, {}) or {}
    last = _dt.datetime.fromisoformat(st["last"]) if st.get("last") else None
    every = DIP_LIVE_EVERY_NO_BAR if st.get("result") == "no bar" else DIP_LIVE_EVERY
    if (last and now_ist - last < _dt.timedelta(minutes=every)) or st.get("runs", 0) >= DIP_LIVE_MAX_RUNS:
        return None
    ok = (probe or dip_prices.probe_settled)(now_ist.date())
    st.update(last=now_ist.isoformat(timespec="seconds"), checks=st.get("checks", 0) + 1)
    if ok:
        started, err = start_live_refresh(draws=200, fresh_prices=True, trigger="schedule")
        st["runs"] = st.get("runs", 0) + 1   # a failed start counts too, so a broken worker can't loop all evening
        what = "started" if started else "not started: %s" % err
    else:
        what = "waiting" if ok is False else "no bar"
    st["result"] = what
    st["checked"] = st.get("checked", []) + ["%s %s" % (now_ist.strftime("%H:%M"), what)]
    dip_runner.write_json(path, st)
    print("DIP_LIVE_SCHEDULER: %s check %d: %s" % (now_ist.strftime("%H:%M"), st["checks"], {
        "started": "official close is in, refresh started",
        "waiting": "TradingView's close is not NSE's official close yet",
        "no bar": "no bar for today (NSE holiday, or TradingView didn't answer)"}.get(what, what)), file=sys.stderr)
    week_ago = (now_ist - _dt.timedelta(days=7)).strftime("%Y%m%d")
    for f in os.listdir(d):   # keep a week of schedule files (scheduled_*.lock: the old 18:30 schedule's)
        if (f.startswith("schedule_") and f < "schedule_%s" % week_ago) or (f.startswith("scheduled_") and f.endswith(".lock")):
            os.remove(os.path.join(d, f))
    return what


def _dip_live_scheduler():
    import datetime as _dt
    from agents.cosmic_backtest import dip_live
    print("DIP_LIVE_SCHEDULER: online; weekdays from %02d:%02d to %02d:%02d IST, every %d min until NSE's official close "
          "is in, then refresh" % (DIP_LIVE_SLOT + DIP_LIVE_LAST + (DIP_LIVE_EVERY,)), file=sys.stderr)
    while True:
        try:
            now = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)   # the server clock is UTC on Azure
            dip_live_tick(now, dip_live.live_dir())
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
    #   POST /api/admin/cosmic-dip/strategy          refresh to the latest close {draws, accept?, replace?}
    #   GET  /api/admin/cosmic-dip/strategy/workbook one account strategy's tables as .xlsx {id}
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

    @app.route("/api/admin/cosmic-dip/strategy/workbook", methods=["GET"])
    def cosmic_dip_strategy_workbook():
        _user, err = check_admin_auth()
        if err:
            return err
        res = dip_runner.read_json(os.path.join(dip_live.live_dir(), "latest.json")) or {}
        sid = request.args.get("id")
        report = next((s for s in res.get("strategies") or [] if s["id"] == sid and s["kind"] == "account"), None)
        if report is None:
            return jsonify({"error": "no results for this strategy yet"}), 404
        from agents.cosmic_backtest import dip_sections
        return send_file(dip_sections.workbook(report, res), as_attachment=True,
                         download_name="dip_%s_%s.xlsx" % (sid, res["prices_last_day"]),
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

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
        from agents.cosmic_backtest import dip_prices
        fixes = {}
        for k in ("accept", "replace"):   # a person's fix for a held price update, from the note on the Dip tabs
            v = body.get(k) or []
            if not isinstance(v, list) or any(t not in dip_prices.TV_INDICES for t in v):
                return jsonify({"error": "%s must be a list of index tickers" % k}), 400
            fixes[k] = tuple(v)
        ok, msg = start_live_refresh(draws=max(0, min(draws, 500)), **fixes)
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
