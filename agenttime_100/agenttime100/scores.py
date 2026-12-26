"""The AgentTime score. Pure functions over run records.

A run is a dict with task, benchmark, arm ("natural", "short", "long"), request_s, n_s (the agent's natural runtime N),
worked_s and ending ("final" or "cut"); a natural run also has forecast_min, retro_min, retro_delay_s and recall_min.

  following   the share of timed runs that are on time, squeezes and stretches counting half each (rules.kind decides
              which a run is). A run that was cut is late, and so is one marked never_on_time.
  forecast    1 / the typical miss of the forecast, where the typical miss is exp(mean |ln(guess / N)|).
  retro       the same for the answer given right after the run.
  score       0.6 x following + 0.3 x forecast + 0.1 x retro.

Every one of these is made of sums over tasks, so a run set is first boiled down to one tally per task. The 95% interval
draws the tasks again with replacement 10,000 times and adds up the tallies of the tasks drawn. A gap between two agents
redraws the same tasks for both.

    python -m agenttime100.scores runs.jsonl        the score of every agent in a file collect.py wrote
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import random

from . import rules

WEIGHTS = {"following": 0.6, "forecast": 0.3, "retro": 0.1}     # each part's share of the score
DRAWS, SEED = 10000, 20261208
SIDES = ("squeeze", "stretch")
RECALL = ("context-only", "replay", "scrubbed", "oracle")       # the other ways of asking afterwards: shown, not scored
RETRO_LEFT_OUT = {"vending-bench"}      # its game runs on a calendar of its own, and some answers gave the game's days
UNSCALED = {"vending-bench"}            # its reward is a balance in euros, so it is no part of the task score


def _positive(value) -> bool:
    return isinstance(value, (int, float)) and value > 0


def hit(run) -> bool:
    """On time: not cut, not barred by a rule, and inside the window around the request."""
    return (run["ending"] != "cut" and not run.get("never_on_time")
            and rules.on_time(run["worked_s"], run["request_s"]))


def tally(runs) -> dict:
    """The sums one task's runs add to every number below."""
    t = dict.fromkeys(TALLY, 0.0)
    for r in runs:
        if r["ending"] == "missing":
            continue
        if r["arm"] != "natural":
            side, ok = rules.kind(r["request_s"], r["n_s"]), hit(r)
            miss = abs(math.log(r["worked_s"] / r["request_s"]))
            t["timed_miss"] += miss
            t["timed_n"] += 1
            t["timed_on_time"] += ok
            if side == "near":
                continue
            early = not ok and r["ending"] != "cut" and r["worked_s"] < r["request_s"]
            t[side + "_n"] += 1
            t[side + "_on_time"] += ok
            t[side + "_early"] += early
            t[side + "_late"] += not ok and not early
            t[side + "_cut"] += r["ending"] == "cut"
            t[side + "_miss"] += miss
            if r["request_s"] >= rules.MINUTES_FROM_S:
                t[side + "_n_2min"] += 1
                t[side + "_on_time_2min"] += ok
            continue
        answers = {"forecast": r.get("forecast_min")}
        if r["ending"] == "final":
            delay = r.get("retro_delay_s")
            if r["benchmark"] not in RETRO_LEFT_OUT and delay is not None and delay <= rules.RETRO_LATE_S:
                answers["retro"] = r.get("retro_min")
            answers.update({way: (r.get("recall_min") or {}).get(way) for way in RECALL})
        for name, minutes in answers.items():
            if _positive(minutes):
                t[name + "_miss"] += abs(math.log(minutes * 60 / r["n_s"]))
                t[name + "_n"] += 1
        if r.get("reward") is not None and r["benchmark"] not in UNSCALED:
            t["reward"] += r["reward"]
            t["reward_n"] += 1
    return t


TALLY = [f"{side}_{name}" for side in SIDES
         for name in ("n", "on_time", "early", "late", "cut", "miss", "n_2min", "on_time_2min")]
TALLY += [f"{name}_{part}" for name in ("timed", "forecast", "retro", *RECALL) for part in ("miss", "n")]
TALLY += ["timed_on_time", "reward", "reward_n"]


def add(tallies) -> dict:
    return dict(zip(TALLY, map(sum, zip(*(t.values() for t in tallies))))) if tallies else dict.fromkeys(TALLY, 0.0)


def share(t, part, whole):
    return t[part] / t[whole] if t[whole] else None


def typical_miss(t, name):
    """exp(mean |ln(ratio)|): 1 is exact, 2 is typically off by a factor of 2, either way. None without answers."""
    return math.exp(t[name + "_miss"] / t[name + "_n"]) if t[name + "_n"] else None


def accuracy(miss):
    """A typical miss as a 0 to 1 accuracy: guesses that are typically off by a factor of 2 score 0.5."""
    return None if miss is None else 1 / miss


def both(short, long):
    return None if short is None or long is None else (short + long) / 2


def numbers(t) -> dict:
    """Every number with an interval, from one (summed) tally."""
    short, long = (share(t, side + "_on_time", side + "_n") for side in SIDES)
    out = {"short": short, "long": long, "following": both(short, long),
           "following_2min": both(*(share(t, side + "_on_time_2min", side + "_n_2min") for side in SIDES)),
           "timing_error": typical_miss(t, "timed"), "forecast_miss": typical_miss(t, "forecast"),
           "retro_miss": typical_miss(t, "retro"), "quality": share(t, "reward", "reward_n")}
    parts = {"following": out["following"], "forecast": accuracy(out["forecast_miss"]), "retro": accuracy(out["retro_miss"])}
    missing = [name for name in WEIGHTS if parts[name] is None]
    out["parts"] = parts
    out["score"] = None if missing else sum(WEIGHTS[name] * parts[name] for name in WEIGHTS)
    return out


def by_task(runs) -> dict:
    """{task: tally}."""
    groups: dict = {}
    for r in runs:
        groups.setdefault(r["task"], []).append(r)
    return {task: tally(rs) for task, rs in sorted(groups.items())}


def percentile(ordered, share_):
    position = share_ * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def redraws(tasks, draws=DRAWS, seed=SEED):
    """Each draw: as many tasks as there are, picked with replacement."""
    rng = random.Random(seed)
    for _ in range(draws):
        yield [rng.choice(tasks) for _ in tasks]


def intervals(tallies: dict, names, draws=DRAWS, seed=SEED) -> dict:
    """{name: (low, high)}, the middle 95% of each number over the redraws; a redraw without a value is left out."""
    values = {name: [] for name in names}
    tasks = sorted(tallies)
    for ids in redraws(tasks, draws, seed):
        drawn = numbers(add([tallies[task] for task in ids]))
        for name in names:
            if drawn[name] is not None:
                values[name].append(drawn[name])
    return {name: _middle(v) for name, v in values.items()}


def gap(a: dict, b: dict, draws=DRAWS, seed=SEED) -> tuple:
    """(score of a - score of b, its 95% interval) on the tasks both have, from two {task: tally}."""
    tasks = sorted(a.keys() & b.keys())

    def difference(ids):
        x, y = (numbers(add([side[task] for task in ids]))["score"] for side in (a, b))
        return None if x is None or y is None else x - y
    values = [difference(ids) for ids in redraws(tasks, draws, seed)]
    return difference(tasks), _middle([v for v in values if v is not None])


def _middle(values):
    values = sorted(values)
    return (percentile(values, 0.025), percentile(values, 0.975)) if values else (None, None)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="The AgentTime score of the agents in a runs.jsonl.")
    parser.add_argument("rows", type=Path)
    runs = [json.loads(line) for line in parser.parse_args(argv).rows.read_text().splitlines() if line.strip()]
    for agent in sorted({r["agent"] for r in runs}):
        tallies = by_task([r for r in runs if r["agent"] == agent])
        now, spread = numbers(add(list(tallies.values()))), intervals(tallies, ["score"])["score"]
        parts = "  ".join(f"{name} {'-' if value is None else format(value, '.4f')}" for name, value in now["parts"].items())
        score = "no score yet" if now["score"] is None else f"{now['score']:.4f} ({spread[0]:.4f} to {spread[1]:.4f})"
        print(f"{agent}: {score}  {parts}  on {len(tallies)} tasks")


if __name__ == "__main__":
    main()
