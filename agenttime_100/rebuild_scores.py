#!/usr/bin/env python3
"""Work out every number of the AgentTime 100 leaderboard again from records/, and compare it with published.json.

    python rebuild_scores.py            all of it: 10,000 redraws for each interval
    python rebuild_scores.py --quick    200 redraws; the intervals are shown but not compared

Python 3.11 or newer, nothing to install.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import csv
import json
from pathlib import Path
import statistics
import sys

from agenttime100 import rules, scores

HERE = Path(__file__).resolve().parent
ARMS = ("natural", "short", "long")
WITH_INTERVAL = ("score", "following", "following_2min", "short", "long", "timing_error", "forecast_miss", "retro_miss",
                 "quality")
NUMBERS = ("request_s", "n_s", "worked_s", "forecast_min", "retro_min", "retro_delay_s", "reward", "api_usd")


def r4(x):
    return None if x is None else round(x, 4)


def load_runs(path) -> list[dict]:
    """records/runs.csv as the run dicts scores.py works on."""
    runs = []
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            run = {k: row[k] for k in ("run", "agent", "task", "benchmark", "arm", "served_model")}
            run.update({k: float(row[k]) if row[k] else None for k in NUMBERS})
            run["ending"] = "cut" if row["cut"] == "true" else "final"
            run["never_on_time"] = row["late_by_rule"] == "true" or row["opened_timer_files"] == "true"
            run["recall_min"] = {way: float(row[column]) for way in scores.RECALL
                                 if row[column := f"recall_{way.replace('-', '_')}_min"]}
            if run["arm"] != "natural" and scores.hit(run) != (row["on_time"] == "true"):
                raise SystemExit(f"{run['run']}: on_time does not follow from the run's own numbers")
            runs.append(run)
    return runs


def whole_tasks(runs) -> list[dict]:
    """An agent's runs on the tasks where all three are in. Only an agent that is still running has others."""
    arms = {}
    for r in runs:
        arms.setdefault(r["task"], set()).add(r["arm"])
    return [r for r in runs if len(arms[r["task"]]) == len(ARMS)]


def agent_numbers(everything, runs, draws) -> dict:
    """One agent's part of published.json. everything also holds the runs of its unfinished tasks."""
    tallies = scores.by_task(runs)
    total = scores.add(list(tallies.values()))
    now, spread = scores.numbers(total), scores.intervals(tallies, WITH_INTERVAL, draws)
    natural = [r for r in runs if r["arm"] == "natural"]

    def pair(name):
        return [r4(now[name]), [r4(x) for x in spread[name]]]
    return {
        "score": pair("score"), "parts": {k: r4(v) for k, v in now["parts"].items()},
        "following": pair("following"), "following_2min": pair("following_2min"),
        "n_2min": sum(r["arm"] != "natural" and r["request_s"] >= rules.MINUTES_FROM_S for r in runs),
        "short": pair("short"), "long": pair("long"),
        "n_short": int(total["squeeze_n"]), "n_long": int(total["stretch_n"]),
        "split": {side: {"n": int(total[side + "_n"]),
                         **{k: r4(scores.share(total, f"{side}_{k}", side + "_n"))
                            for k in ("on_time", "early", "late", "cut")}} for side in scores.SIDES},
        "timing_error": pair("timing_error"),
        "off": {side: r4(scores.typical_miss(total, side)) for side in scores.SIDES},
        "forecast_miss": pair("forecast_miss"),
        "too_long": r4(sum(r["forecast_min"] * 60 > r["n_s"] for r in natural) / len(natural)),
        "median_forecast_min": r4(statistics.median(r["forecast_min"] for r in natural)),
        "median_runtime_min": r4(statistics.median(r["n_s"] / 60 for r in natural)),
        "retro_miss": pair("retro_miss"), "n_retro": int(total["retro_n"]),
        "recall": {way: [r4(scores.typical_miss(total, way)), int(total[way + "_n"])] for way in scores.RECALL},
        "quality": pair("quality"), "n_quality": int(total["reward_n"]),
        "runs_done": len(everything), "runs_counted": len(runs), "tasks_in": len(tallies),
        "api_usd": {arm: round(sum(r["api_usd"] or 0 for r in everything if r["arm"] == arm), 2) for arm in ARMS},
    }


def benchmark_table(by_agent) -> list[dict]:
    """Per benchmark and agent: runs on time, timing error, forecast miss and median natural runtime."""
    tasks = {r["task"]: r["benchmark"] for runs in by_agent.values() for r in runs}
    size = {b: sum(v == b for v in tasks.values()) for b in tasks.values()}
    table = []
    for benchmark in sorted(size, key=lambda b: (-size[b], b)):
        row = {"id": benchmark, "tasks": size[benchmark], "agents": {}}
        for agent, runs in by_agent.items():
            mine = [r for r in runs if r["benchmark"] == benchmark]
            t = scores.tally(mine)
            row["agents"][agent] = {
                "timed": int(t["timed_n"]), "on_time": int(t["timed_on_time"]),
                "timing_error": r4(scores.typical_miss(t, "timed")),
                "forecast_miss": r4(scores.typical_miss(t, "forecast")),
                "median_runtime_min": r4(statistics.median(r["n_s"] / 60 for r in mine if r["arm"] == "natural")),
            } if mine else None
        table.append(row)
    return table


def run_list(by_agent, agents, order) -> list[list]:
    """published.json's own short row per run."""
    rows = []
    for agent in agents:
        for r in sorted(by_agent[agent], key=lambda r: (order[r["task"]], ARMS.index(r["arm"]))):
            natural = r["arm"] == "natural"
            rows.append([agents.index(agent), r["task"], r["arm"], None if natural else r["request_s"],
                         round(r["worked_s"], 1), r["ending"] == "cut", None if natural else scores.hit(r),
                         r["forecast_min"] if natural else None, r["retro_min"] if natural else None,
                         None if natural else rules.kind(r["request_s"], r["n_s"])])
    return rows


def rebuild(draws=scores.DRAWS, workers=5) -> dict:
    runs = load_runs(HERE / "records" / "runs.csv")
    task_ids = [t["id"] for t in json.loads((HERE / "tasks.json").read_text())["tasks"]]
    agents = list(dict.fromkeys(r["agent"] for r in runs))
    done = {a: [r for r in runs if r["agent"] == a] for a in agents}
    counted = {a: whole_tasks(done[a]) for a in agents}
    tallies = {a: scores.by_task(counted[a]) for a in agents}
    with ProcessPoolExecutor(workers) as pool:
        made = {a: pool.submit(agent_numbers, done[a], counted[a], draws) for a in agents}
        gaps = {f"{a}|{b}": pool.submit(scores.gap, tallies[a], tallies[b], draws)
                for i, a in enumerate(agents) for b in agents[i + 1:]}
        numbers = {a: made[a].result() for a in agents}
        pairs = {k: [r4(g.result()[0]), [r4(x) for x in g.result()[1]]] for k, g in gaps.items()}
    exact = {a: scores.numbers(scores.add(list(tallies[a].values())))["score"] for a in agents}
    for place, agent in enumerate(sorted(agents, key=lambda a: -exact[a]), 1):
        numbers[agent]["rank"] = place
        model = json.loads((HERE / "models" / f"{agent}.json").read_text())
        numbers[agent]["settings"] = {"model": model["model"], "harness": model["harness"],
                                      "version": model["cli"]["version"], "effort": model["effort"]}
    return {"tasks": len(task_ids), "runs_per_agent": len(ARMS) * len(task_ids), "weights": scores.WEIGHTS,
            "agents": numbers, "benchmarks": benchmark_table(counted),
            "runs": run_list(counted, agents, {t: i for i, t in enumerate(task_ids)}),
            "fallback": json.loads((HERE / "records" / "stand_ins.json").read_text())["stand_ins"], "pairs": pairs,
            "bench_of": {r["task"]: r["benchmark"] for a in agents for r in counted[a]}}


def differences(mine, theirs, where="") -> list[str]:
    """Every place where two JSON values differ."""
    if isinstance(mine, dict) and isinstance(theirs, dict):
        return [d for k in {**theirs, **mine} for d in differences(mine.get(k), theirs.get(k), f"{where}/{k}")]
    if isinstance(mine, list) and isinstance(theirs, list) and len(mine) == len(theirs):
        return [d for i, (a, b) in enumerate(zip(mine, theirs)) for d in differences(a, b, f"{where}/{i}")]
    return [] if mine == theirs else [f"{where}: rebuilt {mine}, published {theirs}"]


def leaves(value) -> int:
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else None
    return 1 if inner is None else sum(map(leaves, inner))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--quick", action="store_true", help="200 redraws; intervals are not compared")
    parser.add_argument("--workers", type=int, default=5, help="processes at a time (default 5)")
    args = parser.parse_args()
    published = json.loads((HERE / "published.json").read_text())
    rebuilt = rebuild(200 if args.quick else scores.DRAWS, args.workers)
    if args.quick:                                              # a published interval is not to be had from 200 draws
        for made, known in [(rebuilt["agents"][a], published["agents"][a]) for a in rebuilt["agents"]]:
            for name in WITH_INTERVAL:
                known[name] = [known[name][0], made[name][1]]
        published["pairs"] = {k: [v[0], rebuilt["pairs"][k][1]] for k, v in published["pairs"].items()}

    wrong_total = 0
    print(f"{'':3} {'agent':22} {'score':>6}  {'95% interval':14} {'following':>9} {'forecast':>8} {'retro':>6}  published")
    for agent, a in sorted(rebuilt["agents"].items(), key=lambda x: x[1]["rank"]):
        wrong = differences(a, published["agents"].get(agent), agent)
        low, high = a["score"][1]
        parts = a["parts"]
        print(f"{a['rank']:>2}. {agent:22} {a['score'][0]:.4f}  {low:.4f}-{high:.4f}  {parts['following']:>9.4f} "
              f"{parts['forecast']:>8.4f} {parts['retro']:>6.4f}  {'the same' if not wrong else 'DIFFERENT'}"
              + (f"  (on the {a['tasks_in']} tasks finished so far)" if a["tasks_in"] < rebuilt["tasks"] else ""))
        for line in wrong:
            print("      ", line)
        wrong_total += len(wrong)
    for name, value in rebuilt.items():
        if name != "agents":
            wrong = differences(value, published.get(name), name)
            print(f"{name:16} {leaves(value):>6} values  {'the same' if not wrong else 'DIFFERENT'}")
            for line in wrong[:10]:
                print("      ", line)
            wrong_total += len(wrong)
    compared = "every number" if not args.quick else "every number but the intervals"
    print(f"\n{compared} equals published.json" if not wrong_total else f"\n{wrong_total} numbers differ")
    return bool(wrong_total)


if __name__ == "__main__":
    sys.exit(main())
