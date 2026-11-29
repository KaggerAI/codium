"""
Command-line entry point for a Cosmic engine backtest.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.cli --start 2012-01-01 --step 1
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.cli --start 2015-01-01 --step 5 --tape

The admin page launches this same module in a separate process with --run-dir. Output is ASCII-only
so it is safe on the Windows console.
"""

import argparse
import os
import sys


def main(argv=None):
    from agents.cosmic_backtest import runner

    p = argparse.ArgumentParser(description="Backtest the deterministic Cosmic engine")
    p.add_argument("--start", default=None, help="first decision day, YYYY-MM-DD (default 2012-01-01)")
    p.add_argument("--end", default=None, help="last decision day (default today)")
    p.add_argument("--step", type=int, default=1, help="use every Nth NSE trading day (default 1)")
    p.add_argument("--tape", action="store_true", help="feed Stage 7.5 point-in-time price trends")
    p.add_argument("--extra-rules", action="store_true",
                   help="add rulebook sections 3/3A, 8, 9 and eclipse-to-market (signals_extra.py)")
    p.add_argument("--workers", type=int, default=None, help="replay processes (default cpu-1, max 4)")
    p.add_argument("--label", default="", help="free-text note shown in the runs list")
    p.add_argument("--refresh-prices", action="store_true", help="re-download every price series")
    p.add_argument("--run-dir", default=None, help="write into this run directory (used by the admin page)")
    args = p.parse_args(argv)

    config = runner.normalize_config({
        "start": args.start, "end": args.end, "step": args.step, "tape": args.tape, "extra_rules": args.extra_rules,
        "workers": args.workers, "label": args.label, "refresh_prices": args.refresh_prices,
    })
    run_dir = args.run_dir or runner.run_path(runner.new_run_id())

    def log(msg):
        print("COSMIC_BACKTEST: %s" % str(msg).encode("ascii", "replace").decode("ascii"),
              file=sys.stderr, flush=True)

    summary = runner.execute(config, run_dir, log=log)
    h = summary["views"]["episode"]["nat"]["overall_published"]
    if h.get("n"):
        log("published calls, episode level, own horizon: n=%d hit=%.1f%% base=%.1f%% edge=%+.1f pts (%s)"
            % (h["n"], 100 * h["hit_rate"], 100 * h["base_rate"], 100 * h["edge"], h["verdict"]))
    log("run directory: %s" % os.path.abspath(run_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
