"""The daily Dip refresh: weekdays from 16:05 IST, checking every 5 minutes until TradingView has NSE's
official close, then one run (up to three if a run still misses the close)."""

import datetime
import json

import pytest

from agents.cosmic_backtest import dip_prices, routes

FRI = (2026, 12, 18)


def _at(hh, mm, day=FRI):
    return datetime.datetime(*day, hh, mm)


def test_first_check_is_not_before_the_close_is_kept():
    assert routes.DIP_LIVE_SLOT >= dip_prices.CLOSE_FINAL < routes.DIP_LIVE_LAST


@pytest.fixture
def sched(tmp_path, monkeypatch):
    """(dir, started runs, set the results' last day, a probe whose answers the test sets)."""
    started, answers = [], {"now": True}
    monkeypatch.setattr(routes, "live_status", lambda: {"state": "complete"})

    def start(**kw):
        started.append(kw)
        return True, None
    monkeypatch.setattr(routes, "start_live_refresh", start)

    def results_to(day):
        (tmp_path / "latest.json").write_text(json.dumps({"prices_last_day": day}))

    def probe(day):
        answers.setdefault("asked", []).append(day)
        return answers["now"]
    return tmp_path, started, results_to, answers, probe


def _tick(sched, hh, mm, day=FRI):
    d, _, _, _, probe = sched
    return routes.dip_live_tick(_at(hh, mm, day), str(d), probe=probe)


def test_waits_for_the_official_close_then_runs_once(sched):
    d, started, results_to, answers, _ = sched
    results_to("2026-12-17")
    assert _tick(sched, 16, 4) is None and "asked" not in answers    # before 16:05: no check
    answers["now"] = False
    assert _tick(sched, 16, 5) == "waiting"
    assert _tick(sched, 16, 8) is None                               # 5 minutes between checks
    assert _tick(sched, 16, 10) == "waiting"
    answers["now"] = True
    assert _tick(sched, 16, 15) == "started"
    assert started == [{"draws": 200, "fresh_prices": True, "trigger": "schedule"}]
    results_to("2026-12-18")
    assert _tick(sched, 16, 20) is None and _tick(sched, 21, 0) is None
    st = json.loads((d / "schedule_20261218.json").read_text())
    assert st["checks"] == 3 and st["runs"] == 1
    assert st["checked"] == ["16:05 waiting", "16:10 waiting", "16:15 started"]


def test_a_run_that_missed_the_close_is_tried_again_up_to_three_times(sched):
    d, started, results_to, _, _ = sched
    results_to("2026-12-17")    # every run ends without today's close (an index not settled at download)
    got = [_tick(sched, h, m) for h, m in [(16, 5), (16, 10), (16, 15), (16, 20), (16, 25)]]
    assert got == ["started", "started", "started", None, None] and len(started) == 3


def test_holiday_never_runs(sched):
    d, started, results_to, answers, _ = sched
    results_to("2026-12-17")
    answers["now"] = None
    got = [_tick(sched, h, m) for h, m in [(16, 5), (16, 10), (16, 35), (21, 55), (22, 0)]]
    assert got == ["no bar", None, "no bar", "no bar", None]        # every 30 minutes while there's no bar
    assert not started


def test_weekend_and_late_evening_do_nothing(sched):
    _, started, _, answers, _ = sched
    assert _tick(sched, 16, 30, (2026, 12, 19)) is None             # Saturday
    assert _tick(sched, 22, 0) is None                              # after the last check
    assert not started and "asked" not in answers


def test_waits_while_a_run_is_going(sched, monkeypatch):
    d, started, _, answers, _ = sched
    monkeypatch.setattr(routes, "live_status", lambda: {"state": "running"})
    assert _tick(sched, 16, 5) is None
    assert not started and "asked" not in answers and not (d / "schedule_20261218.json").exists()


def test_new_server_after_a_deploy_catches_up_the_same_evening(sched):
    _, started, _, _, _ = sched                                     # no results at all yet
    assert _tick(sched, 20, 7) == "started" and len(started) == 1


def test_keeps_a_week_of_schedule_files(sched):
    d, _, _, _, _ = sched
    for f in ["schedule_20261210.json", "schedule_20261212.json", "scheduled_20261217.lock",
              "scheduled_20261217_retry.lock"]:
        (d / f).write_text("{}")
    _tick(sched, 16, 5)
    assert sorted(p.name for p in d.glob("schedule*")) == ["schedule_20261212.json", "schedule_20261218.json"]


@pytest.mark.parametrize("storage, want_home", [("true", True), ("", False)])
def test_data_dir_is_persistent_on_azure(monkeypatch, storage, want_home):
    import os
    from agents.cosmic_backtest import prices
    isdir = os.path.isdir
    monkeypatch.delenv("COSMIC_BACKTEST_DIR", raising=False)
    monkeypatch.setenv("WEBSITES_ENABLE_APP_SERVICE_STORAGE", storage)
    monkeypatch.setattr(os.path, "isdir", lambda p: p == "/home" or isdir(p))
    monkeypatch.setattr(os, "makedirs", lambda *a, **k: None)
    got = prices.data_dir()
    assert (got == "/home/cosmic_backtest") == want_home
    if not want_home:
        assert got.replace("\\", "/").endswith("data/cosmic_backtest")
