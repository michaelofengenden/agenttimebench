"""What the supervisor accepts as Claude Code's valid end (supervisor.terminal_ok), on the event shapes the CLI really
writes.
"""
import json

import pytest

from agenttime100.supervisor import terminal_ok

S, M = "run-session", "deepseek/deepseek-v4.1-flash-1214"
INIT = {"type": "system", "subtype": "init", "session_id": S, "model": M}
TURN = {"type": "assistant", "session_id": S, "message": {"content": []}}
WAKE = {"type": "system", "subtype": "task_notification", "session_id": S, "status": "completed"}
DONE = {"type": "result", "subtype": "success", "is_error": False, "session_id": S, "result": "ok"}
WOKE = {"type": "command_lifecycle", "session_id": S, "state": "started", "wakeup_source": "loop_wakeup"}
SLEPT = {"type": "command_lifecycle", "session_id": S, "state": "completed"}
FAILED = {**DONE, "subtype": "error_during_execution", "is_error": True}
NOTICE = '[claude-code:unrecognized_model] {"model":"deepseek/deepseek-v4.1-flash-1214","query_source":"sdk"}'


def ends_well(tmp_path, *lines):
    log = tmp_path / "claude-code.txt"
    log.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines))
    return terminal_ok({"log_path": str(log), "terminal_protocol": "claude-code",
                        "expected_session_id": S, "expected_model": M})


def test_one_turn(tmp_path):
    assert ends_well(tmp_path, INIT, TURN, DONE)


def test_claude_codes_own_bracketed_notice_is_not_a_broken_event(tmp_path):
    assert ends_well(tmp_path, INIT, NOTICE, TURN, DONE)


def test_a_background_job_wakes_the_agent_for_another_turn(tmp_path):
    assert ends_well(tmp_path, INIT, TURN, DONE, WAKE, INIT, TURN, DONE)      # a shell command
    assert ends_well(tmp_path, INIT, TURN, WAKE, INIT, TURN, DONE, DONE)      # a subagent: both results at the end


def test_the_closing_line_of_a_wake_up_the_agent_set_comes_after_its_answer(tmp_path):
    assert ends_well(tmp_path, INIT, TURN, DONE, WOKE, INIT, TURN, DONE, SLEPT)
    assert not ends_well(tmp_path, INIT, TURN, DONE, WOKE, INIT, TURN, SLEPT)                # no answer before it
    assert not ends_well(tmp_path, INIT, TURN, DONE, WOKE, INIT, FAILED, SLEPT)


@pytest.mark.parametrize("lines", [
    (), (TURN, DONE), (INIT, TURN), (INIT, TURN, DONE, WAKE, INIT, TURN),     # nothing, no start, no end, cut while awake
    (INIT, FAILED), (INIT, TURN, DONE, WAKE, INIT, FAILED),                   # the last turn failed
    (INIT, '{"type": "assist', DONE), (INIT, '["x"', DONE),                   # a broken event
    ({**INIT, "model": "claude-haiku-5-5"}, DONE),                            # another model, at the start or on waking
    (INIT, DONE, WAKE, {**INIT, "model": "claude-haiku-5-5"}, DONE),
    ({**INIT, "session_id": "other"}, DONE), (INIT, {**DONE, "session_id": "other"})])
def test_other_ends_are_still_refused(tmp_path, lines):
    assert not ends_well(tmp_path, *lines)
