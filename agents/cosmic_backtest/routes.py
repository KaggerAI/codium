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


def register_cosmic_backtest_routes(app, check_admin_auth):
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
