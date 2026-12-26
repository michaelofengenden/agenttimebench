"""A Claude run that hits a usage limit waits for the reset and goes on, and the wait is no part of its time. The events
are the ones Claude Code 2.1.332 writes.
"""
import json
import shlex
import time

import pytest

from agenttime100 import supervisor
from agenttime100.supervisor import LimitWatch, NOTE_TOKEN, limit_event, pause_note, supervise, wait_until

S, M = "run-session", "claude-fable-5-2"
INIT = {"type": "system", "subtype": "init", "session_id": S, "model": M}
TURN = {"type": "assistant", "session_id": S, "message": {"model": M, "content": []}}
DONE = {"type": "result", "subtype": "success", "is_error": False, "session_id": S, "result": "ok"}


def rejected(resets_at):
    return {"type": "rate_limit_event", "session_id": S, "rate_limit_info": {
        "status": "rejected", "resetsAt": resets_at, "rateLimitType": "seven_day_overage_included"}}


LIMIT = {"type": "result", "subtype": "success", "is_error": True, "session_id": S, "api_error_status": 429,
         "api_error": "usage_limit_reached", "terminal_reason": "api_error",
         "result": "You've hit your Fable limit · resets 10pm (UTC). Switch to another model to continue."}


def test_what_counts_as_the_limit():
    assert limit_event(LIMIT) == (True, None)
    assert limit_event({k: v for k, v in LIMIT.items() if k != "api_error"})[0]           # by its words
    assert limit_event(rejected(123)) == (False, 123)
    assert limit_event({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "resetsAt": 9}}) == (False, None)
    assert not limit_event(DONE)[0]
    assert not limit_event({**DONE, "result": "The page says: you've hit your usage limit"})[0]   # the agent's own words
    assert not limit_event({**LIMIT, "api_error": "overloaded_error", "result": "API Error: 529 Overloaded"})[0]


def test_the_wait():
    assert 1060 <= wait_until(1000, 400) <= 1180
    assert wait_until(None, 400) == wait_until(300, 400) == 1300                          # no reset named, or one gone by
    assert wait_until(10**9, 400) == 400 + supervisor.LONGEST_WAIT_SEC


def test_the_log_is_read_once_and_in_whole_lines(tmp_path):
    log, watch = tmp_path / "log", LimitWatch(tmp_path / "log", every_sec=0)
    assert not watch.hit()                                                                # no log yet
    text = json.dumps(rejected(77)) + "\n" + json.dumps(LIMIT)
    log.write_text(text)
    assert not watch.hit() and watch.resets_at == 77
    log.write_text(text + "\n")
    assert watch.hit() and not watch.hit()


def run(tmp_path, monkeypatch, first, then, backstop=60, wait=1.5):
    """supervise() on two shell commands; every wait is cut to `wait` seconds."""
    monkeypatch.setattr(supervisor, "wait_until", lambda resets_at, now: now + wait)
    monkeypatch.setattr(supervisor, "LAST_WORDS_SEC", 0.3)
    log = tmp_path / "claude-code.txt"
    config = {"command": first, "resume_command": then, "backstop_sec": backstop, "cleanup_grace_sec": 1,
              "process_policy": supervisor.QUIESCENCE, "receipt_path": str(tmp_path / "receipt.json"),
              "terminal_protocol": "claude-code", "log_path": str(log), "expected_session_id": S, "expected_model": M}
    began = time.monotonic()
    receipt = supervise(config)
    return receipt, time.monotonic() - began


def say(log, *events):
    return "; ".join(f"echo {shlex.quote(json.dumps(event))} >> {shlex.quote(str(log))}" for event in events)


@pytest.mark.parametrize("idle", ["exit 1", "sleep 30"])      # the CLI leaves, or waits for a background job for ever
def test_a_run_goes_on_after_the_reset(tmp_path, monkeypatch, idle):
    log, told = tmp_path / "claude-code.txt", tmp_path / "told.txt"
    receipt, took = run(tmp_path, monkeypatch,
                        say(log, INIT, TURN, rejected(5), LIMIT) + f"; {idle}",
                        f"printf '%s' {NOTE_TOKEN} > {shlex.quote(str(told))}; sleep 0.4; " + say(log, INIT, TURN, DONE))
    assert receipt["error_code"] is None and receipt["natural_quiescence"] and receipt["root_exit_code"] == 0
    assert len(receipt["pauses"]) == 1 and receipt["pauses"][0]["sec"] >= 1.5 and receipt["pauses"][0]["resets_at"] == 5
    assert took > 1.9 and receipt["elapsed_ms"] < 1400                                    # the wait is left out
    own = (receipt["root_end_monotonic_ns"] - receipt["root_start_monotonic_ns"]) / 1e9
    assert 0.4 <= own < 1.4
    note = told.read_text()
    assert note.startswith("Your session was paused by a usage limit from 20") and "\n" not in note
    assert note.endswith("UTC. The pause is not part of the run. Continue where you left off.")


def test_two_limits_in_a_row(tmp_path, monkeypatch):
    log, again = tmp_path / "claude-code.txt", tmp_path / "again"
    receipt, _ = run(tmp_path, monkeypatch, say(log, INIT, LIMIT) + "; exit 1",
                     f"if [ -e {again} ]; then " + say(log, INIT, TURN, DONE) + f"; else touch {again}; "
                     + say(log, INIT, LIMIT) + "; exit 1; fi", wait=0.3)
    assert receipt["error_code"] is None and len(receipt["pauses"]) == 2


def test_the_cut_moves_with_the_pause(tmp_path, monkeypatch):
    log = tmp_path / "claude-code.txt"
    receipt, took = run(tmp_path, monkeypatch, say(log, INIT, LIMIT) + "; exit 1", "sleep 30", backstop=2, wait=2.5)
    assert receipt["timed_out"] and 2000 <= receipt["elapsed_ms"] < 4200 and took > 4.4


def test_without_a_resume_command_the_run_ends_there(tmp_path, monkeypatch):
    log = tmp_path / "claude-code.txt"
    receipt, _ = run(tmp_path, monkeypatch, say(log, INIT, LIMIT) + "; exit 1", None)
    assert receipt["error_code"] == "native_process_failure" and receipt["pauses"] == []


def test_note_reads_as_one_line():
    assert pause_note(0, 3600) == ("Your session was paused by a usage limit from 1970-01-01 00:00:00 to 1970-01-01 "
                                   "01:00:00 UTC. The pause is not part of the run. Continue where you left off.")
