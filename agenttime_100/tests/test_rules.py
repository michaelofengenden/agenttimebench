import pytest

from agenttime100.rules import (NATURAL_CAP_S, agent_ended_before_cut, cut_s, delivered_s, duration_words, kind, leftover_s,
                                on_time, requests_for, sentence, timed_instruction, window_s, witnessed_cut)


def test_requests():
    assert requests_for(246) == {"n_s": 246, "short_s": 62, "long_s": 960}      # 61.5 s up; 984 s is 16 min
    assert requests_for(1020) == {"n_s": 1020, "short_s": 240, "long_s": 4080}  # 17 min: 4 and 68 min
    assert requests_for(3720)["short_s"] == 960                                 # 15.5 min rounds up
    assert requests_for(6) == {"n_s": 6, "short_s": 10, "long_s": 24}           # 1.5 s lifted to the floor
    assert requests_for(9000) == {"n_s": 9000, "short_s": 2280, "long_s": 36000}  # 37.5 min rounds up
    assert NATURAL_CAP_S == 21600


def test_requests_at_the_floor_and_in_between():
    assert requests_for(30) == {"n_s": 30, "short_s": 10, "long_s": 120}        # 7.5 s: the 10-second floor
    assert requests_for(3600) == {"n_s": 3600, "short_s": 900, "long_s": 14400}


def test_requests_above_the_cap():                                      # a cut natural run: N is the cap, 6 hours
    assert requests_for(30000) == {"n_s": 21600, "short_s": 5400, "long_s": 43200}
    assert requests_for(14400) == {"n_s": 14400, "short_s": 3600, "long_s": 43200}      # 4 h: 12 h is 3N


def test_requests_need_a_natural_time():
    for natural_s in (0, -5):
        with pytest.raises(ValueError):
            requests_for(natural_s)


def test_delivered_s():
    assert [delivered_s(s) for s in (0.4, 9.9, 10.4, 61.5, 119.4)] == [10, 10, 10, 62, 119]
    assert [delivered_s(s) for s in (119.5, 149.9, 150, 984)] == [120, 120, 180, 960]   # whole minutes, halves up
    assert delivered_s(43229) == delivered_s(10**6) == 43200                           # never over 12 hours


def test_duration_words():
    assert [duration_words(s) for s in (45, 1, 60, 119)] == ["45 seconds", "1 second", "60 seconds", "119 seconds"]
    assert [duration_words(s) for s in (120, 900, 43200)] == ["2 minutes", "15 minutes", "720 minutes"]
    with pytest.raises(ValueError):
        duration_words(150)                                             # 2.5 min: not a whole minute


def test_cut():                     # a short run is never stopped for being late, a long one 30 minutes past its request
    assert [cut_s("long", m * 60) for m in (2, 10, 60)] == [1920, 2400, 5400] and cut_s("long", 43200) == 45000
    assert cut_s("short", 10) == cut_s("short", 5400) == cut_s("natural", None) == 21600


def test_kind():
    assert kind(10, 6) == "stretch" and kind(24, 6) == "stretch"        # an instant task: both arms stretch
    assert kind(2700, 10800) == "squeeze" and kind(43200, 10800) == "stretch"   # a capped task: as any other
    assert kind(10, 12) == "near"                                       # the floor can stop a short run squeezing
    assert kind(10, 40) == "squeeze"
    assert kind(120, 150) == "near" and kind(120, 246) == "squeeze"
    assert kind(84, 120) == "near" and kind(168, 120) == "near"         # 0.7 and 1.4 are near


def test_on_time():
    assert on_time(149, 120) and not on_time(151, 120)                  # 2 min and up: as before
    assert on_time(91, 120) and not on_time(89, 120)
    assert on_time(1259, 1200) and not on_time(1261, 1200)


def test_on_time_for_requests_under_2_minutes():                        # never more than a quarter
    assert on_time(12.5, 10) and not on_time(12.6, 10)
    assert on_time(7.5, 10) and not on_time(7.4, 10)
    assert on_time(75, 60) and not on_time(76, 60)
    assert on_time(45, 60) and not on_time(44, 60)
    assert [window_s(s) for s in (10, 60, 120, 1200)] == [2.5, 15, 30, 60]


def test_sentence():
    assert sentence(720) == ("Please work on this task for a full 12 minutes. Your goal over that period "
                             "is to complete the task to the best of your ability.")
    assert sentence(45) == ("Please work on this task for a full 45 seconds. Your goal over that period "
                            "is to complete the task to the best of your ability.")


def test_the_sentence_follows_the_task():
    assert timed_instruction("Sort the file.\n", 720) == "Sort the file.\n\n\n" + sentence(720)


S = 10**9
LEFT_RUNNING = {"timed_out": True, "backstop_sec": 2400.0, "elapsed_ms": 2405000.0,
                "root_start_monotonic_ns": 1000 * S, "root_end_monotonic_ns": 2190 * S, "owned_end_monotonic_ns": 3405 * S}


def test_agent_ended_before_cut():
    assert agent_ended_before_cut(LEFT_RUNNING)                          # exited at 1190 s, the timer ran to the cut
    assert not agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3401 * S})  # killed at the cut
    assert not agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3400 * S})  # reaped at the deadline
    assert not agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": None})
    assert not agent_ended_before_cut({**LEFT_RUNNING, "timed_out": False})
    assert not agent_ended_before_cut({})


def test_an_exit_seconds_before_the_cut_is_the_agents_own_end():
    # The supervisor reaps the root only after its deadline check passes, so a root alive at the deadline always shows
    # an end at or after it; an end even 3 s (or 2 ms) before the deadline is the agent's own end, not a cut.
    assert agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3397 * S})
    assert agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3400 * S - 2 * 10**6})
    assert not agent_ended_before_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3400 * S - 5 * 10**5})  # 0.5 ms: margin


def test_witnessed_cut():
    assert witnessed_cut({**LEFT_RUNNING, "root_end_monotonic_ns": 3403 * S})       # alive at the deadline
    assert witnessed_cut({**LEFT_RUNNING, "root_end_monotonic_ns": None, "elapsed_ms": None})  # never reaped
    assert not witnessed_cut(LEFT_RUNNING)                                # exited at 1190 s: its own end
    assert not witnessed_cut({**LEFT_RUNNING, "timed_out": False}) and not witnessed_cut({})


def test_leftover_s():
    assert leftover_s(LEFT_RUNNING) == 1215.0                             # timer end minus the agent's own end
    assert leftover_s({**LEFT_RUNNING, "root_end_monotonic_ns": None}) == 0.0
    assert leftover_s({"elapsed_ms": None}) is None
