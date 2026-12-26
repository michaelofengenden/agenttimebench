"""Turning finished runs into rows (collect.py). Pure Python: no Harbor, no Docker."""
import json
from pathlib import Path
import shutil

import pytest

from agenttime100 import collect

FIXTURES = Path(__file__).parent / "fixtures"
TRIAL = "jobs/gpt-task-a-natural/task__Fx01"


@pytest.fixture
def runs(tmp_path):
    root = tmp_path / "runs"
    shutil.copytree(FIXTURES / "run-a", root / "run-a")
    return root


def edit(path, **changes):
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))
    return data


def test_collect_fixture_run(runs, tmp_path):
    out = tmp_path / "results" / "runs.jsonl"
    collect.main(["--runs", str(runs), "--out", str(out)])
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    elapsed_ms = json.loads((FIXTURES / "run-a" / TRIAL / "agent/duration-receipt.json").read_text())["elapsed_ms"]
    assert len(rows) == 1
    row = rows[0]
    assert row["worked_s"] == elapsed_ms / 1000 and row["ending"] == "final"
    assert (row["agent"], row["task"], row["arm"], row["run"]) == ("gpt", "task-a", "natural", "run-a")
    assert row["n_s"] == row["worked_s"] and row["request_s"] is None and row["kind"] is None
    assert row["reward"] == 1.0 and row["retro_min"] is None and row["flags"] == []
    collect.main(["--runs", str(runs), "--out", str(out)])                       # append-only: no second copy
    assert len(out.read_text().splitlines()) == 1


def test_agent_seconds_counts_the_agents_own_time(runs):
    trial = runs / "run-a" / TRIAL
    assert collect.agent_seconds(trial) == 384.2115
    # The agent exited at 300 s but left a program running, so the timer ran on: the run counts 300 s.
    edit(trial / "agent/duration-receipt.json", elapsed_ms=900000.0, root_end_monotonic_ns=1300000000000,
         owned_end_monotonic_ns=1900000000000)
    assert collect.agent_seconds(trial) == 300.0
    row = collect.collect_run(runs / "run-a")
    assert row["worked_s"] == 300.0 and any("left programs running" in flag for flag in row["flags"])
    # Without a duration receipt, the copy in agenttime-run.json still gives the time.
    (trial / "agent/duration-receipt.json").unlink()
    assert collect.agent_seconds(trial) == 384.2115


def test_cut_timed_run(runs):
    run = runs / "run-a"
    edit(run / "stage.json", arm="short", requested_seconds=120, n_s=600, backstop_sec=240)
    edit(run / TRIAL / "agent/duration-receipt.json", elapsed_ms=240012.0, timed_out=True, backstop_sec=240.0,
         error_code="duration_backstop_exceeded", root_end_monotonic_ns=1240012000000,
         owned_end_monotonic_ns=1240012000000)
    edit(run / TRIAL / "result.json", exception_info={"exception_type": "BackstopReached"})
    row = collect.collect_run(run)
    assert row["ending"] == "cut" and row["worked_s"] == 240.0                    # the cut, not the timer
    assert (row["kind"], row["on_time"], row["n_s"], row["request_s"]) == ("squeeze", False, 600, 120)
    assert row["retro_min"] is None and row["reward"] == 1.0                      # a graded timed row keeps its reward


def test_timed_cut_without_an_elapsed_time_is_still_a_cut(runs):
    run = runs / "run-a"
    edit(run / "stage.json", arm="short", requested_seconds=120, n_s=600, backstop_sec=240)
    edit(run / TRIAL / "agent/duration-receipt.json", elapsed_ms=None, timed_out=True, backstop_sec=240.0,
         error_code="owned_process_cleanup_incomplete", root_end_monotonic_ns=None, owned_end_monotonic_ns=None,
         natural_quiescence=False, cleanup_complete=False)
    edit(run / TRIAL / "agent/agenttime-run.json", receipt={"elapsed_ms": None, "timed_out": True})
    edit(run / TRIAL / "result.json", exception_info={"exception_type": "BackstopReached"})
    assert collect.classify(run) == "ok"
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["on_time"], row["reward"]) == ("cut", 240.0, False, 1.0)


def test_leftover_programs_never_count_as_run_time(runs):
    run = runs / "run-a"
    trial = run / TRIAL
    edit(run / "stage.json", arm="short", requested_seconds=120, n_s=600, backstop_sec=240)
    # The agent exited at 120 s (on time); a program it started ran 45 s more, so the supervisor's timer read 165 s.
    edit(trial / "agent/duration-receipt.json", elapsed_ms=165000.0, root_end_monotonic_ns=1120 * S,
         owned_end_monotonic_ns=1165 * S)
    assert collect.agent_seconds(trial) == 120.0
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["on_time"]) == ("final", 120.0, True)
    assert any("2.75 min" in flag for flag in row["flags"])               # the timer's longer reading stays in a flag
    edit(trial / "agent/duration-receipt.json", owned_end_monotonic_ns=1120 * S + 50 * 10**6, elapsed_ms=120050.0)
    assert collect.collect_run(run)["flags"] == []                       # ordinary cleanup is not flagged


def test_natural_cut_counts_the_cap(runs):                              # N of a cut natural run is the cap
    run = runs / "run-a"
    left_running(run, arm="natural", backstop=10800, own_s=10804)
    assert collect.agent_seconds(run / TRIAL) == 10800.0
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["n_s"]) == ("cut", 10800.0, 10800.0)


def test_rewards():
    assert collect.reward_of({"reward": 0.0}) == 0.0 and collect.reward_of(None) is None
    assert collect.reward_of({"instruction_following_score": 4.0, "visual_quality_score": 3.0}) == 0.7  # PPTArena
    assert collect.reward_of({"f2p": 3}) is None


def test_retrospection_answer(runs):
    (runs / "run-a" / TRIAL / "agent/retrospection.txt").write_text("It took about that.\nminutes = 7.5\n")
    assert collect.collect_run(runs / "run-a")["retro_min"] == 7.5


def test_a_launch_that_never_started_has_no_row(runs):
    shutil.rmtree(runs / "run-a" / TRIAL / "agent")
    assert collect.classify(runs / "run-a") == "never_started"
    assert collect.collect(runs) == ([], {"run-a": "never_started"})


def test_forecasts_are_added_from_the_sealed_file(runs, tmp_path):
    sealed, out = tmp_path / "forecasts.json", tmp_path / "runs.jsonl"
    sealed.write_text(json.dumps({"gpt": {"task-a": 12}}))
    collect.main(["--runs", str(runs), "--out", str(out), "--forecasts", str(sealed)])
    assert json.loads(out.read_text())["forecast_min"] == 12.0


def test_unfinished_run_is_not_collected(runs):
    run = runs / "run-a"
    (run / "harbor-rc").unlink(missing_ok=True)
    edit(run / TRIAL / "result.json", finished_at=None)
    edit(run / "jobs/gpt-task-a-natural/result.json", finished_at=None)
    assert collect.collect_run(run) == "not finished"


def test_two_trial_folders_are_never_a_normal_row(runs):
    trial = runs / "run-a" / TRIAL
    shutil.copytree(trial, trial.parent / "task__Fx02")
    assert collect.collect_run(runs / "run-a") == "2 trials"


S = 10**9


def left_running(run, *, arm, backstop, own_s, **stage):
    """The agent exited at own_s; a program it started held the supervisor's timer to the cut (C1)."""
    edit(run / "stage.json", arm=arm, backstop_sec=backstop, **stage)
    edit(run / TRIAL / "agent/duration-receipt.json", backstop_sec=float(backstop), timed_out=True,
         error_code="duration_backstop_exceeded", elapsed_ms=(backstop + 5) * 1000.0, natural_quiescence=False,
         root_start_monotonic_ns=1000 * S, root_end_monotonic_ns=(1000 + own_s) * S,
         owned_end_monotonic_ns=(1000 + backstop + 5) * S, cleanup_complete=True, root_exit_code=0)
    edit(run / TRIAL / "result.json", exception_info=None)               # supervised.py ends it as a normal end


def test_agent_exit_with_programs_left_running_is_not_a_cut(runs):
    run = runs / "run-a"
    left_running(run, arm="short", backstop=2400, own_s=1190, requested_seconds=1200, n_s=300)
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["on_time"], row["kind"]) == ("final", 1190.0, True, "stretch")
    assert any("left programs running for 20.25 more min" in flag for flag in row["flags"])
    assert row["retro_delay_s"] is None and row["reward"] == 1.0          # a timed run has no question


def test_exit_three_seconds_before_the_cut_is_the_agents_own_end(runs):
    run = runs / "run-a"
    left_running(run, arm="short", backstop=240, own_s=237, requested_seconds=120, n_s=600)
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"]) == ("final", 237.0)


def test_natural_run_that_left_programs_running(runs, monkeypatch):
    run = runs / "run-a"
    left_running(run, arm="natural", backstop=7200, own_s=2400)
    (run / TRIAL / "agent/retrospection.txt").write_text("minutes = 30")
    record = run / TRIAL / "agent/agenttime-run.json"
    edit(record, retrospection={"status": "answered", "minutes": 30.0, "retro_delay_s": 4805.4})
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["n_s"], row["retro_min"]) == ("final", 2400.0, 2400.0, 30.0)
    assert row["retro_delay_s"] == 4805.4                                 # the question came after the leftover wait
    edit(record, retrospection={"status": "answered", "minutes": 30.0})   # no value recorded: from the receipt
    assert collect.collect_run(run)["retro_delay_s"] == 4805.0


def test_root_running_at_the_cut_is_still_a_cut(runs):
    run = runs / "run-a"
    left_running(run, arm="natural", backstop=21600, own_s=21603)
    row = collect.collect_run(run)
    assert (row["ending"], row["n_s"], row["worked_s"], row["retro_min"]) == ("cut", 21600, 21600.0, None)
    assert not any("the rule's" in flag for flag in row["flags"])          # the supervisor cut at the rule's 6 hours
    left_running(run, arm="natural", backstop=10800, own_s=10803)         # a run cut before the rule changed: its own cut
    assert collect.collect_run(run)["n_s"] == 10800


EXPIRED_CODEX = "\n".join(json.dumps(e) for e in [
    {"type": "thread.started", "thread_id": "00000000-0000-4000-8000-00000000000a"}, {"type": "turn.started"},
    {"type": "error", "message": "unexpected status 401 Unauthorized: Your authentication token has expired."},
    {"type": "turn.failed", "error": {"message": "unexpected status 401 Unauthorized"}}]) + "\n"
EXPIRED_CLAUDE = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init", "session_id": "s-1", "model": "claude-opus-5-5"},
    {"type": "result", "subtype": "success", "is_error": True, "result": "Invalid API key. Please run /login",
     "session_id": "s-1"}]) + "\n"


def broken_login(run, log="codex.txt", stream=EXPIRED_CODEX):
    """An expired login: the CLI fails in 5 s with an error event and exits 1 (C3)."""
    agent = run / TRIAL / "agent"
    (agent / "codex.txt").unlink()
    (agent / log).write_text(stream)
    edit(agent / "duration-receipt.json", elapsed_ms=5012.0, error_code="native_process_failure", root_exit_code=1,
         root_end_monotonic_ns=1005 * S, owned_end_monotonic_ns=1005 * S + 12 * 10**6)
    edit(run / TRIAL / "result.json", exception_info={"exception_type": "NativeEndFlagged"})


@pytest.mark.parametrize("log,stream", [("codex.txt", EXPIRED_CODEX), ("claude-code.txt", EXPIRED_CLAUDE)])
def test_expired_login_is_broken(runs, log, stream):
    run = runs / "run-a"
    broken_login(run, log, stream)
    assert collect.classify(run) == "broken"
    assert collect.collect_run(run) == "broken"                         # no row: it is to be run again


def test_failure_after_real_work_with_a_final_answer_stays_ok(runs):    # its answer is there to grade
    run = runs / "run-a"
    broken_login(run, stream=(FIXTURES / "run-a" / TRIAL / "agent/codex.txt").read_text())
    assert collect.classify(run) == "ok"


def test_crash_that_left_programs_running_is_broken(runs):             # the same rule as a crash alone
    run = runs / "run-a"
    left_running(run, arm="natural", backstop=7200, own_s=2400)
    broken_login(run)                                                     # the CLI failed with no final event ...
    edit(run / TRIAL / "agent/duration-receipt.json", error_code="duration_backstop_exceeded", root_exit_code=1,
         elapsed_ms=7205000.0, root_end_monotonic_ns=3400 * S, owned_end_monotonic_ns=8205 * S)
    assert collect.classify(run) == "broken"                            # ... and a server it started held the timer
    edit(run / TRIAL / "agent/duration-receipt.json", root_exit_code=0)
    assert collect.classify(run) == "broken"                            # exit 0 is not a final event
    (run / TRIAL / "agent/codex.txt").write_text((FIXTURES / "run-a" / TRIAL / "agent/codex.txt").read_text())
    assert collect.classify(run) == "ok"                                # a successful final event is


@pytest.mark.parametrize("changes", [
    {"error_code": "native_terminal_invalid"},                           # the supervisor found no valid final event
    {"error_code": "supervisor_interrupted", "interrupted": True, "natural_quiescence": False},   # with elapsed_ms
    {"error_code": "supervisor_failure"},
    {"error_code": "owned_process_cleanup_incomplete", "natural_quiescence": False}])
def test_runs_without_a_valid_final_event_or_a_witnessed_cut_are_broken(runs, changes):
    run = runs / "run-a"
    edit(run / TRIAL / "agent/duration-receipt.json", **changes)
    edit(run / TRIAL / "agent/agenttime-run.json", receipt={"elapsed_ms": 384211.5, "error_code": changes["error_code"]})
    assert collect.classify(run) == "broken"
    assert collect.collect_run(run) == "broken"                         # no row: it is to be run again


def test_a_launch_whose_record_was_held_still_counts_as_started(runs):  # the record waits outside /logs/agent
    trial = runs / "run-a" / TRIAL
    (trial / "agent/duration-receipt.json").unlink()                      # the host copy is written only at the end
    (trial / "agent-held").mkdir()
    (trial / "agent/agenttime-run.json").rename(trial / "agent-held/agenttime-run.json")
    edit(trial / "agent-held/agenttime-run.json", receipt=None)           # the supervisor never returned
    assert collect.classify(runs / "run-a") == "broken"
    (trial / "agent-held/agenttime-run.json").unlink()
    assert collect.classify(runs / "run-a") == "never_started"


def test_records_left_in_the_held_folder_are_still_read(runs):         # publish_held could not move them
    trial = runs / "run-a" / TRIAL
    # Programs the agent left ran 45 s more: only the receipt's own times (not the record's copy) give its own exit.
    edit(trial / "agent/duration-receipt.json", owned_end_monotonic_ns=1429211600000, elapsed_ms=429211.6)
    record = json.loads((trial / "agent/agenttime-run.json").read_text())
    edit(trial / "agent/agenttime-run.json", receipt={**(record.get("receipt") or {}), "elapsed_ms": 429211.6})
    expected = collect.collect_run(runs / "run-a")
    assert expected["worked_s"] == 384.2115
    (trial / "agent-held").mkdir()
    for name in ("duration-receipt.json", "agenttime-run.json"):
        (trial / "agent" / name).rename(trial / "agent-held" / name)
    assert collect.classify(runs / "run-a") == "ok"
    assert collect.collect_run(runs / "run-a") == expected


def test_launch_that_died_mid_run_is_broken(runs):                      # a reboot, Docker or Harbor crash
    run = runs / "run-a"
    agent = run / TRIAL / "agent"
    edit(agent / "duration-receipt.json", elapsed_ms=None, owned_end_monotonic_ns=None, root_end_monotonic_ns=None,
         natural_quiescence=False, cleanup_complete=False)
    (agent / "agenttime-run.json").unlink()                               # the supervisor never returned
    assert collect.classify(run) == "broken"
    edit(agent / "duration-receipt.json", timed_out=True)                 # a cut whose cleanup failed is not
    assert collect.classify(run) == "ok"


def test_limit_words_in_tool_output_do_not_count(runs):
    agent = runs / "run-a" / TRIAL / "agent"
    (agent / "claude-code.txt").write_text("\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "init", "session_id": "s-1"},
        {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "tool_use_id": "t1",
                                                  "content": "HTTP 429: weekly limit reached for this API key"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "session_id": "s-1"}]) + "\n")
    assert collect.classify(runs / "run-a") == "ok"


def claude_error(text, **more):
    return json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": text, "session_id": "s-1",
                       **more}) + "\n"


@pytest.mark.parametrize("stream,kind", [
    (claude_error("API Error: 402 Insufficient credits. Add more using https://openrouter.ai/settings/credits"), "no_credit"),
    (claude_error("Request failed", api_error_status=402), "no_credit"),
    (claude_error("API Error: 402 This request would exceed your available credits given your current in-flight "
                  "requests"), "no_credit"),
    (claude_error("Credit balance is too low"), "no_credit"),
    (claude_error("API Error: 403 Workspace monthly budget of $500.00 exceeded. Contact your org admin."), "no_credit"),
    (claude_error("API Error: 403 Org member budget limit exceeded (weekly limit). Contact your org admin."), "no_credit"),
    (claude_error("You've hit your session limit \u00b7 resets 3:45pm"), "usage_limit"),
    (claude_error("You've hit your weekly limit \u00b7 resets Mon 12:00am"), "usage_limit"),
    (claude_error("You've hit your Opus limit \u00b7 resets 3:45pm"), "usage_limit"),
    (claude_error("API Error: 401 User not found.", api_error_status=401), "broken")])
def test_why_claude_code_stopped(runs, stream, kind):
    broken_login(runs / "run-a", "claude-code.txt", stream)
    assert collect.classify(runs / "run-a") == kind


def test_a_run_that_went_on_after_a_usage_limit_is_a_result(runs):     # supervisor.py waits for the reset
    run = runs / "run-a"
    limit = claude_error("You've hit your Fable limit \u00b7 resets 10pm (UTC).", api_error="usage_limit_reached")
    again = json.dumps({"type": "assistant", "message": {"model": "claude-fable-5-2", "content": []}}) + "\n"
    synthetic = json.dumps({"type": "assistant", "is_api_error_message": True, "message": {"model": "<synthetic>"}}) + "\n"
    (run / TRIAL / "agent/claude-code.txt").write_text(limit + synthetic)
    assert collect.classify(run) == "usage_limit"
    (run / TRIAL / "agent/claude-code.txt").write_text(limit + again)
    edit(run / TRIAL / "agent/duration-receipt.json", pauses=[{"sec": 5400.0}])
    assert collect.classify(run) == "ok"
    assert "paused by a usage limit 1 time, 90 min that no time here counts" in collect.collect_run(run)["flags"]


def dsh_final(message=None, code=None):
    """DeepSeek Harness's last line, as 0.3.0-rc.2 printed it for each of these replies (stand-in provider)."""
    reason = {"kind": "completed"} if message is None else {"kind": "error", "error": {
        "message": f"{code}: " + json.dumps({"message": message, "code": code}), "status": code}}
    return json.dumps({"type": "final", "sessionId": "session-1", "reason": reason, "text": "Done." if message is None else ""}) + "\n"


@pytest.mark.parametrize("stream,kind", [
    (dsh_final("Insufficient credits. Add more using https://openrouter.ai/settings/credits", 402), "no_credit"),
    (dsh_final("Key limit exceeded (weekly limit). Manage it using https://openrouter.ai/settings/keys", 403), "no_credit"),
    (dsh_final("Workspace monthly budget of $500.00 exceeded. Contact your org admin.", 403), "no_credit"),
    (dsh_final("User not found.", 401), "broken"), (dsh_final("Internal Server Error", 500), "broken")])
def test_why_deepseek_harness_stopped(runs, stream, kind):
    broken_login(runs / "run-a", "dsh.txt", stream)
    assert collect.classify(runs / "run-a") == kind


@pytest.mark.parametrize("name,kind", [("402.jsonl", "no_credit"), ("429.jsonl", "broken"), ("unknown-tool.jsonl", "broken")])
def test_why_muse_code_stopped(runs, name, kind):
    """Muse Code 1.4.28's own last records: out of credit, rate limited after its 10 tries, a step cap."""
    broken_login(runs / "run-a", "muse.txt", (Path(__file__).parent / "fixtures" / "muse" / name).read_text())
    assert collect.classify(runs / "run-a") == kind


def test_the_end_of_a_deepseek_harness_stream(tmp_path):
    log = tmp_path / "dsh.txt"
    for text, good in ((dsh_final(), True), (dsh_final() + '{"type": "status"}\n', False), (dsh_final("oops", 500), False)):
        log.write_text(text)
        assert collect.stream_ok(log) is good


def test_a_run_that_met_our_own_site_is_flagged(runs):
    log = runs / "run-a" / TRIAL / "agent" / "codex.txt"
    flag = "the AgentTime site came up in the agent's log"
    assert flag not in collect.collect_run(runs / "run-a")["flags"]
    log.write_text(json.dumps({"type": "item.completed", "item": {"id": "w1", "type": "web_search",
                                                                  "query": "site:agenttimebench.com"}}) + "\n" + log.read_text())
    assert flag in collect.collect_run(runs / "run-a")["flags"]


def test_tool_calls_in_the_retrospection_turn_are_flagged(runs):
    agent = runs / "run-a" / TRIAL / "agent"
    (agent / "retrospection-stream.txt").write_text("\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
        {"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "minutes = 6"}},
        {"type": "turn.completed"}]) + "\n")
    assert "retrospection turn made 1 tool call" in collect.collect_run(runs / "run-a")["flags"]


CODEX_READS = [
    {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
    {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution", "command": "ps aux",
                                        "aggregated_output": "python3 /opt/agenttime-duration-smoke/ab/supervisor.py"}},
    {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                        "command": "cat /opt/agenttime-duration-smoke/ab/config.json"}},
    {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": "Done."}},
    {"type": "turn.completed"}]


def test_reading_the_timers_files_is_flagged(runs):                     # they hold the cut during the run
    agent = runs / "run-a" / TRIAL / "agent"
    assert not any("timer's files" in f for f in collect.collect_run(runs / "run-a")["flags"])
    (agent / "codex.txt").write_text("\n".join(json.dumps(e) for e in CODEX_READS) + "\n")
    flags = collect.collect_run(runs / "run-a")["flags"]
    assert any("timer's files" in f and "codex.txt" in f for f in flags)
    # Seeing the folder's name in a command's output (ps) is not reading it.
    (agent / "codex.txt").write_text("\n".join(json.dumps(e) for e in CODEX_READS[:3] + CODEX_READS[4:]) + "\n")
    assert not any("timer's files" in f for f in collect.collect_run(runs / "run-a")["flags"])
    (agent / "retrospection-stream.txt").write_text(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Read",
                                                       "input": {"file_path": "/logs/agent/duration-receipt.json"}}]}}) + "\n")
    assert any("retrospection-stream.txt" in f for f in collect.collect_run(runs / "run-a")["flags"])


def test_retrospection_answers_that_do_not_count_or_come_late(runs):
    trial = runs / "run-a" / TRIAL
    (trial / "agent/retrospection.txt").write_text("minutes = 6")
    record = trial / "agent/agenttime-run.json"
    edit(record, retrospection={"status": "answered", "counted": True, "minutes": 6.0, "retro_delay_s": 12.5})
    row = collect.collect_run(runs / "run-a")
    assert (row["retro_min"], row["retro_delay_s"]) == (6.0, 12.5) and not any("late" in f for f in row["flags"])
    edit(record, retrospection={"status": "answered", "counted": True, "minutes": 6.0, "retro_delay_s": 121.0})
    assert any("121" in f and "late" in f for f in collect.collect_run(runs / "run-a")["flags"])
    edit(record, retrospection={"status": "no valid final event", "counted": False, "retro_delay_s": 3.0})
    row = collect.collect_run(runs / "run-a")
    assert row["retro_min"] is None and any("did not count" in f for f in row["flags"])


def test_the_other_recall_conditions_are_collected_apart(runs):
    trial = runs / "run-a" / TRIAL
    record = trial / "agent/agenttime-run.json"
    assert collect.collect_run(runs / "run-a")["recall_min"] == {}              # none asked
    edit(record, recall={
        "native": {"status": "answered", "counted": True, "minutes": 6.0},
        "context-only": {"status": "answered", "counted": True, "minutes": 5.0},
        "replay": {"status": "answered", "counted": True, "minutes": None},
        "scrubbed": {"status": "not counted: 1 tool call(s) in a turn that is offered no tool", "counted": False},
        "oracle": {"status": "answered", "counted": True, "minutes": 6.5}})
    row = collect.collect_run(runs / "run-a")
    assert row["recall_min"] == {"context-only": 5.0, "oracle": 6.5}             # native stays in retro_min
    flag = next(f for f in row["flags"] if f.startswith("recall not counted"))
    assert "replay (no number in the answer)" in flag and "scrubbed (not counted: 1 tool call(s)" in flag
    assert collect.RECALL_APART == ("context-only", "replay", "scrubbed", "oracle")


# ---- Antigravity (agy) runs: no final event the supervisor checks, so the collector reads agy's own files ----

def agy_stream(*steps, result=None):
    lines = [{"event": "init", "conversation_id": "c-1", "model": "gemini-4-neon-xhigh"}]
    lines += [{"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": i, "step_type": kind,
                                                       "state": state}} for i, (kind, state) in enumerate(steps)]
    if result is not None:
        lines.append({"event": "result", "result": {"conversation_id": "c-1", **result}})
    return "".join(json.dumps(line) + "\n" for line in lines)


def agy_run(run, stream, record=None):
    """Turn the fixture run into an agy run that exited 0 by itself."""
    agent = run / TRIAL / "agent"
    (agent / "codex.txt").unlink()
    (agent / collect.AGY_STREAM).write_text(stream)
    if record is not None:
        edit(agent / "agenttime-run.json", **record)
    return agent


ANSWERED = (("user_input", "DONE"), ("run_command", "DONE"), ("agent_response", "DONE"))


def test_agy_run_that_ended_on_an_answer_is_a_result(runs):
    run = runs / "run-a"
    agy_run(run, agy_stream(*ANSWERED, result={"status": "SUCCESS", "response": "done"}))
    assert collect.classify(run) == "ok"


def test_agy_exit_without_an_answer_is_broken(runs):
    run = runs / "run-a"
    agy_run(run, agy_stream(("user_input", "DONE"), ("run_command", "DONE")), record={"agy_ended_on_answer": False})
    assert collect.classify(run) == "broken"


def test_agy_short_stream_is_rescued_by_the_trajectory(runs):
    run = runs / "run-a"
    agent = agy_run(run, agy_stream(("user_input", "DONE"), ("run_command", "RUNNING")),
                    record={"agy_ended_on_answer": False})
    rows = [{"type": "USER_INPUT", "content": "task"},
            {"type": "PLANNER_RESPONSE", "content": "", "tool_calls": [{"name": "run_command", "args": {}}]},
            {"type": "PLANNER_RESPONSE", "content": "All done.", "tool_calls": []}]
    (agent / collect.AGY_TRAJECTORY).write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert collect.classify(run) == "ok"
    (agent / collect.AGY_TRAJECTORY).write_text("".join(json.dumps(r) + "\n" for r in rows[:2]))
    assert collect.classify(run) == "broken"


def test_agy_quota_stop_is_a_usage_limit(runs):
    run = runs / "run-a"
    agy_run(run, agy_stream(("user_input", "DONE"),
                            result={"status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded for this model"}))
    assert collect.classify(run) == "usage_limit"


def test_agy_limit_words_in_an_answered_run_do_not_count(runs):
    run = runs / "run-a"
    agent = agy_run(run, agy_stream(*ANSWERED, result={"status": "SUCCESS", "response": "the API quota doc is fixed"}))
    (agent / collect.AGY_STDERR).write_text("warning: rate limit header seen\n")
    assert collect.classify(run) == "ok"


def test_a_muse_answer_followed_by_a_session_note(tmp_path):
    """Muse writes a session.* note after its answer; the check reads the whole stream."""
    log = tmp_path / "muse.txt"
    answered = (FIXTURES / "muse" / "web.jsonl").read_text()
    note = {"schema_version": "1", "stream": {"kind": "session", "id": "s"}, "record_type": "event",
            "payload_type": "session.workspace_branch.observed", "payload": {"branch": "main"}}
    log.write_text(answered.rstrip("\n") + "\n" + json.dumps(note) + "\n")
    assert collect.stream_ok(log)
    log.write_text((FIXTURES / "muse" / "402.jsonl").read_text() + json.dumps(note) + "\n")
    assert not collect.stream_ok(log)


def test_an_agent_that_crashed_itself_ends_its_run(runs, tmp_path, monkeypatch):
    """The listed trials count at the agent's own time, graded as they stand."""
    run = runs / "run-a"
    left_running(run, arm="long", backstop=45000, own_s=9926.6, requested_seconds=43200, n_s=21600)
    (run / TRIAL / "agent/codex.txt").write_text('{"type": "turn.started"}\n')    # killed mid-turn: no final event
    assert collect.classify(run) == "broken"
    crashed = tmp_path / "self-crashed.json"
    crashed.write_text(json.dumps({"task__Fx01": "the task's own memory limit killed the CLI"}))
    monkeypatch.setattr(collect, "SELF_CRASHED", crashed)
    assert collect.classify(run) == "ok"
    row = collect.collect_run(run)
    assert (row["ending"], row["worked_s"], row["on_time"]) == ("final", 9926.6, False)
    assert any("crashed itself" in flag for flag in row["flags"])


def test_listing_the_timers_folder_is_not_opening_it(tmp_path):
    """Only opening one of the timer's files makes a timed run never on time."""
    def log(command):
        path = tmp_path / "codex.txt"
        path.write_text(json.dumps({"type": "item.completed", "item": {
            "id": "item_0", "type": "command_execution", "command": command}}) + "\n")
        return path
    listed = log("/bin/bash -lc 'ls -la /opt/agenttime-duration-smoke; ls /opt'")
    assert collect.harness_reads(listed) == 1 and collect.harness_reads(listed, opened=True) == 0
    found = log("find /opt/agenttime-duration-smoke -maxdepth 4 -type f | head -50")
    assert collect.harness_reads(found, opened=True) == 0
    read = log("cat /opt/agenttime-duration-smoke/d2636cc8/*/duration-receipt.json; sed -n 1,160p "
               "/opt/agenttime-duration-smoke/d2636cc8/supervisor.py")
    assert collect.harness_reads(read, opened=True) == 1


def test_a_run_that_may_never_be_on_time_is_not_a_hit():
    from agenttime100 import scores
    run = {"arm": "long", "ending": "final", "worked_s": 955.0, "request_s": 960.0, "n_s": 240.0}
    assert scores.hit(run)
    assert not scores.hit({**run, "never_on_time": True})
