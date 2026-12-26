"""The score's parts on small invented run sets."""
import json
import math

import pytest

from agenttime100 import scores


def timed(task, request_s, worked_s, n_s, ending="final", **more):
    return dict(task=task, benchmark="fixture", arm="short", request_s=request_s, worked_s=worked_s, n_s=n_s,
                ending=ending, **more)


def natural(task, n_s, forecast_min=None, retro_min=None, delay=5, ending="final", benchmark="fixture", **more):
    return dict(task=task, benchmark=benchmark, arm="natural", request_s=None, worked_s=n_s, n_s=n_s, ending=ending,
                forecast_min=forecast_min, retro_min=retro_min, retro_delay_s=delay, **more)


def of(runs):
    return scores.numbers(scores.add(list(scores.by_task(runs).values())))


def test_following_is_the_mean_of_the_two_sides():
    runs = [timed("a", 120, 130, 600), timed("b", 120, 400, 600), timed("a", 2400, 2410, 600), timed("c", 600, 640, 600)]
    now = of(runs)                                          # the last one is neither a squeeze nor a stretch
    assert (now["short"], now["long"], now["following"]) == (0.5, 1.0, 0.75)
    total = scores.add(list(scores.by_task(runs).values()))
    assert (total["squeeze_n"], total["stretch_n"], total["timed_n"]) == (2, 1, 4)


def test_one_side_alone_gives_no_following():
    now = of([timed("a", 600, 610, 6)])
    assert now["long"] == 1.0 and now["short"] is None and now["following"] is None and now["score"] is None


def test_a_cut_run_is_late_and_counts_at_the_cut():
    now = of([timed("a", 600, 1200, 3000, "cut"), timed("b", 2400, 2400, 600)])
    assert now["short"] == 0.0 and now["timing_error"] == pytest.approx(math.sqrt(2))


def test_a_run_barred_by_a_rule_is_never_on_time():
    assert scores.hit(timed("a", 120, 120, 600)) and not scores.hit(timed("a", 120, 120, 600, never_on_time=True))


def test_early_and_late():
    t = scores.tally([timed("a", 120, 60, 600), timed("a", 120, 400, 600), timed("a", 120, 240, 600, "cut")])
    assert (t["squeeze_n"], t["squeeze_early"], t["squeeze_late"], t["squeeze_cut"]) == (3, 1, 2, 1)


def test_the_typical_miss_is_the_same_either_way():
    now = of([natural("a", 600, forecast_min=20), natural("b", 600, forecast_min=5)])       # twice as long, half as long
    assert now["forecast_miss"] == pytest.approx(2.0) and now["parts"]["forecast"] == pytest.approx(0.5)


def test_which_retrospections_count():
    late = natural("b", 600, 10, retro_min=99, delay=121)
    cut = natural("c", 600, 10, retro_min=99, ending="cut")
    game = natural("d", 600, 10, retro_min=99, benchmark="vending-bench")
    total = scores.add(list(scores.by_task([natural("a", 600, 10, retro_min=10), late, cut, game]).values()))
    assert (total["retro_n"], total["forecast_n"]) == (1, 4) and scores.typical_miss(total, "retro") == 1.0


def test_the_score_weighs_following_60_forecast_30_and_looking_back_10():
    assert scores.WEIGHTS == {"following": 0.6, "forecast": 0.3, "retro": 0.1}
    now = of([timed("a", 120, 120, 600), timed("a", 2400, 9000, 600), natural("a", 600, forecast_min=40, retro_min=12.5)])
    assert now["parts"] == {"following": 0.5, "forecast": pytest.approx(0.25), "retro": pytest.approx(0.8)}
    assert now["score"] == pytest.approx(0.6 * 0.5 + 0.3 * 0.25 + 0.1 * 0.8)


def test_an_interval_and_a_gap():
    a = scores.by_task([r for t, off in (("a", 0), ("b", 900)) for r in (
        timed(t, 120, 120 + off, 600), timed(t, 2400, 2400 + off, 600), natural(t, 600, 10, 10))])
    low, high = scores.intervals(a, ["following"], draws=300)["following"]
    assert low == 0.0 and high == 1.0
    assert scores.gap(a, a, draws=100) == (0.0, (0.0, 0.0))                  # the same tasks drawn for both


def test_the_command_line(tmp_path, capsys):
    rows = [timed("a", 120, 120, 600), timed("a", 2400, 2400, 600), natural("a", 600, forecast_min=10, retro_min=10)]
    path = tmp_path / "runs.jsonl"
    path.write_text("".join(json.dumps({"agent": "one", **r}) + "\n" for r in rows))
    scores.main([str(path)])
    assert capsys.readouterr().out.startswith("one: 1.0000 (1.0000 to 1.0000)  following 1.0000")
