"""
Rule lab CLI.

    venv\\Scripts\\python.exe -m agents.cosmic_backtest.lab.run                     # every rule, development period
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.lab.run --rules F2,F9.mercury
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.lab.run --split validation --rules <dev passers>
    venv\\Scripts\\python.exe -m agents.cosmic_backtest.lab.run --split holdout --rules <finalists> --confirm-holdout

--rules takes rule ids or prefixes (F2 matches F2.phase7 and F2.phase3). Every evaluation is appended
to data/cosmic_backtest/lab/registry.jsonl; results also go to data/cosmic_backtest/lab/results/.
Output is ASCII-only (the Windows console cannot print everything else).
"""

import argparse
import datetime
import json
import os
import sys
import time

import pandas as pd

from agents.cosmic_backtest.lab import evaluate, rules, sky as skymod
from agents.cosmic_backtest.lab.prices import load_series


def select(spec):
    if not spec:
        return list(rules.RULES)
    wanted = [s.strip() for s in spec.split(",") if s.strip()]
    return [r for r in rules.RULES if any(r["id"] == w or r["id"].startswith(w + ".")
                                           or r["id"].startswith(w) for w in wanted)]


def run(split="dev", spec=None, note="", log=print, series=None):
    t0 = time.time()
    chosen = select(spec)
    if not chosen:
        raise SystemExit("no rules match %r" % spec)
    log("rule lab: %d rules, period=%s" % (len(chosen), split))
    sky = skymod.daily_sky()
    series = series or load_series(log=log)
    ctx = rules.Ctx(sky)

    results, scored_all = [], []
    for r in chosen:
        calls = r["fn"](ctx)
        if calls.empty:
            results.append({"rule": r["id"], "n": 0})
            continue
        calls = calls.copy()
        calls["start"] = pd.to_datetime(calls["start"])
        calls["end"] = pd.to_datetime(calls["end"])
        scored = evaluate.score_calls(calls, series, split)
        res = evaluate.summarize(scored, r["id"])
        res.update(family=r["family"], tradition=r["tradition"], source=r["source"], claim=r["claim"])
        if not scored.empty:
            by_inst = scored.groupby("instrument").agg(n=("hit", "size"), hit=("hit", "mean"),
                                                       base=("base", "mean"), z=("z", "mean"))
            res["by_instrument"] = {k: {kk: float(vv) for kk, vv in v.items()}
                                    for k, v in by_inst.to_dict("index").items()}
            scored_all.append(scored)
        results.append(res)

    q = evaluate.bh_qvalues([r.get("p", float("nan")) for r in results])
    for r, qq in zip(results, q):
        r["q"] = float(qq)
        r["verdict"] = evaluate.verdict(r, split)

    hashes = {r["id"]: evaluate.code_hash(r["fn"]) for r in chosen}
    evaluate.registry_append(results, split, hashes, note=note)

    out_dir = os.path.join(skymod.lab_dir(), "results")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, "%s_%s.json" % (split, stamp))
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"split": split, "period": evaluate.SPLITS[split], "rules": results,
                   "registry_counts": evaluate.registry_counts()}, f, indent=1, default=float)
    if scored_all:
        pd.concat(scored_all).to_csv(path.replace(".json", "_calls.csv.gz"), index=False)

    log("")
    log("%-22s %6s %5s %6s %6s %6s %5s %7s %7s %7s  %s" % (
        "rule", "n", "mon", "hit", "base", "edge", "mde", "mean_z", "p", "q", "verdict"))
    for r in sorted(results, key=lambda x: x.get("p", 9)):
        if not r.get("n"):
            log("%-22s %6d  (no scorable calls)" % (r["rule"], 0))
            continue
        log("%-22s %6d %5d %5.1f%% %5.1f%% %+5.1f %5.1f %+7.3f %7.4f %7.4f  %s" % (
            r["rule"], r["n"], r["months"], 100 * r["hit"], 100 * r["base"], 100 * r["edge"],
            100 * r["mde"], r["mean_z"], r["p"], r["q"], r["verdict"]))
    log("")
    log("evaluations on record: %s" % evaluate.registry_counts())
    log("results: %s  (%.0fs)" % (path, time.time() - t0))
    return results, path


def main(argv=None):
    p = argparse.ArgumentParser(description="Cosmic rule lab")
    p.add_argument("--split", default="dev", choices=sorted(evaluate.SPLITS))
    p.add_argument("--rules", default=None, help="comma-separated rule ids or prefixes")
    p.add_argument("--note", default="", help="free text stored in the registry")
    p.add_argument("--confirm-holdout", action="store_true",
                   help="required for --split holdout: the holdout is looked at once, for finalists")
    a = p.parse_args(argv)
    if a.split == "holdout" and not a.confirm_holdout:
        sys.exit("holdout is for finalists only; pass --confirm-holdout to look")
    run(a.split, a.rules, a.note)


if __name__ == "__main__":
    main()
