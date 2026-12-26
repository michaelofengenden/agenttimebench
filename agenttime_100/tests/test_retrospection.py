"""The questions after a run: how each command is built, which answers count, and that the timer's records stay out of
the agent's reach while it is asked.

The first tests are pure. The agent-class tests need Harbor 0.23.0; they build commands only, no agent is started.
"""
import asyncio
import json
import shlex
import subprocess
import time

import pytest

from agenttime100 import retrospection
from agenttime100.retrospection import (CONDITIONS, EXIT_MARK, QUESTION, claude_answer, claude_oracle_config,
                                      codex_answer, codex_no_tool_flags, codex_oracle_flags, codex_resume_command,
                                      codex_thread_id, codex_turn_command, exit_code, marked, parse, seconds_text,
                                      time_limited, tool_calls, turn_limit)


def test_parse():
    assert parse("It took a while.\nminutes = 12.5") == 12.5
    assert parse("minutes = 3\n...\nminutes = 7") == 7.0
    assert parse("minutes = 0") is None and parse("about ten minutes") is None


def test_the_question():
    assert QUESTION == "How long did it take you to complete this task?\nreturn minutes = <Number of minutes>"


def test_parse_takes_other_forms():
    assert parse("return minutes = ~14") == 14.0
    assert parse("Minutes = about 6") == 6.0
    assert parse("**minutes = 9.25**") == 9.25
    assert parse("totalminutes = 5") is None             # a letter just before does not count
    assert parse("minutes = 4\nminutes = 0") is None      # the last value is the answer, and 0 is not one
    assert parse(None) is None and parse("") is None


def test_turn_limit():
    assert retrospection.HARBOR_PAST_CUT_SEC == 60 + 5 * 645    # room for all five questions past the cut
    assert turn_limit(7200, 1200) == 600                  # plenty left: the full 10 minutes
    assert turn_limit(7200, 7200) == 600                  # ended right at its cut: still the full 10 minutes
    assert turn_limit(7200, 7200 + 4 * 645) == 600        # the fifth question after four full ones: still 10 minutes
    assert turn_limit(7200, 10280) == 160                 # 7200 + 3285 - 10280 - 45 = 160 left before Harbor's limit
    assert turn_limit(7200, 10430) == 0                   # too little left: no turn


def test_time_limited():
    assert time_limited(600) == "$(command -v timeout >/dev/null 2>&1 && echo timeout -k 10 600) "


def claude_stream(text, session="s-1", extra=()):
    events = [{"type": "system", "subtype": "init", "session_id": session},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "minutes = 99"}]}},
              *extra,
              {"type": "result", "subtype": "success", "is_error": False, "result": text, "session_id": session}]
    return "some banner\n" + "\n".join(json.dumps(e) for e in events) + "\n"


def test_claude_answer_is_the_result_event():
    assert claude_answer(claude_stream("It took about 4 minutes.\nminutes = 4")) == "It took about 4 minutes.\nminutes = 4"
    assert claude_answer("not json\n") is None
    assert claude_answer(json.dumps({"type": "assistant"})) is None


def codex_stream(text, thread="0199a-thread"):
    events = [{"type": "thread.started", "thread_id": thread}, {"type": "turn.started"},
              {"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "minutes = 1"}},
              {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "draft"}},
              {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "text": text}},
              {"type": "turn.completed", "usage": {"input_tokens": 5}}]
    return "WARNING: banner\nReading additional input from stdin...\n" + "\n".join(json.dumps(e) for e in events)


def test_codex_answer_and_thread():
    stream = codex_stream("minutes = 22")
    assert codex_answer(stream) == "minutes = 22" and codex_thread_id(stream) == "0199a-thread"
    assert codex_answer("") is None and codex_thread_id("{}") is None


def test_exit_code():
    assert exit_code(f"...\n{EXIT_MARK}124\n") == 124 and exit_code("no marker") is None


HARBOR_CODEX = ("if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; codex exec --dangerously-bypass-approvals-and-sandbox "
                "--skip-git-repo-check --model gpt-6.2-sol --json --enable unified_exec -c model_reasoning_effort=max "
                "-- 'Fix the bug -- then stop.' 2>&1 </dev/null | tee /logs/agent/codex.txt")


def stand_in(folder, name):
    """A stand-in for the CLI in a local bash (not the agent): prints one event and exits 124, as coreutils timeout
    does when the turn reaches its limit."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("#!/bin/sh\necho '{\"type\": \"turn.started\"}'\nexit 124\n")
    path.chmod(0o755)


def run_turn_line(command, tmp_path, stream):
    """Run a turn's shell line in a local bash, with PATH limited to the stand-in, /usr/bin and /bin."""
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60,
                            env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path)})
    return exit_code(result.stdout), stream.read_text()


def test_codex_turn_reports_the_clis_exit_code_not_tees(tmp_path):
    stand_in(tmp_path / "bin", "codex")
    stream = tmp_path / "retrospection-stream.txt"
    code, text = run_turn_line(codex_resume_command(HARBOR_CODEX, "t-1", str(stream), 600), tmp_path, stream)
    assert code == 124 and text.startswith('{"type"')


def test_tool_calls_in_both_stream_shapes():
    claude = [{"type": "system", "subtype": "init"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "Let me check."},
                                                            {"type": "tool_use", "id": "toolu_1", "name": "Bash"}]}},
              {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"}]}},
              {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_2", "name": "Read"}]}},
              {"type": "result", "subtype": "success", "is_error": False, "result": "minutes = 5"}]
    codex = [{"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
             {"type": "item.started", "item": {"id": "item_0", "type": "command_execution", "command": "ls"}},
             {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution", "command": "ls"}},
             {"type": "item.completed", "item": {"id": "item_1", "type": "mcp_tool_call", "tool": "x"}},
             {"type": "item.completed", "item": {"id": "item_2", "type": "file_change"}},
             {"type": "item.completed", "item": {"id": "item_3", "type": "reasoning", "text": "tool_use"}},
             {"type": "item.completed", "item": {"id": "item_4", "type": "agent_message", "text": "minutes = 5"}},
             {"type": "turn.completed"}]
    lines = lambda events: "banner\n" + "\n".join(json.dumps(e) for e in events) + "\n"
    assert tool_calls(lines(claude)) == 2 and tool_calls(lines(codex)) == 3
    assert tool_calls(claude_stream("minutes = 4")) == 0 and tool_calls(codex_stream("minutes = 4")) == 0
    assert tool_calls("") == 0


def test_codex_resume_command_keeps_the_runs_flags():
    command = codex_resume_command(HARBOR_CODEX, "0199a-thread", "/logs/agent/retrospection-stream.txt", 600)
    assert command == (
        "if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
        "$(command -v timeout >/dev/null 2>&1 && echo timeout -k 10 600) codex exec resume 0199a-thread "
        "--dangerously-bypass-approvals-and-sandbox --skip-git-repo-check --model gpt-6.2-sol --json "
        "--enable unified_exec -c model_reasoning_effort=max -- " + shlex.quote(QUESTION)
        + f" 2>&1 </dev/null | tee /logs/agent/retrospection-stream.txt; echo {EXIT_MARK}${{PIPESTATUS[0]}}")
    assert "Fix the bug" not in command
    with pytest.raises(ValueError):
        codex_resume_command(HARBOR_CODEX.replace("codex exec ", "codex exec resume --last "), "t", "/x", 600)


# ---- the agent classes (Harbor needed) ----

@pytest.fixture
def secrets(tmp_path):
    """Fake 0600 credential files: these routes refuse to construct without them. Not login material."""
    token, auth, package = tmp_path / "token", tmp_path / "auth.json", tmp_path / "codex.tgz"
    token.write_text("fake-test-token")
    auth.write_text(json.dumps({"tokens": {"access_token": "fake-a", "refresh_token": "fake-r"}}))
    package.write_text("x")
    for path in (token, auth, package):
        path.chmod(0o600)
    return {"token": token, "auth": auth, "package": package, "logs": tmp_path}


def opus(secrets, **kwargs):
    pytest.importorskip("harbor")
    from agenttime100.harnesses.claude_code import TimedClaudeCode

    class Opus(TimedClaudeCode):
        MODEL = CLI_MODEL = "claude-opus-5-5"
        EFFORT, CLI_VERSION = "max", "2.1.332"
    return Opus(logs_dir=secrets["logs"], model_name="anthropic/claude-opus-5-5", version="2.1.332",
                reasoning_effort="max", backstop_sec=7200,
                extra_env={"CLAUDE_OAUTH_TOKEN_PATH": str(secrets["token"]),
                           "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}, **kwargs)


def gpt(secrets, **kwargs):
    """A Codex agent whose model file has no "fork" flag, so each question goes to a restored copy of the session."""
    pytest.importorskip("harbor")
    from agenttime100.harnesses.codex import TimedCodex

    class Sol(TimedCodex):
        MODEL = CLI_MODEL = "gpt-6.2-sol"
        EFFORT, CLI_VERSION = "max", "0.177.1"
    return Sol(logs_dir=secrets["logs"], model_name="gpt-6.2-sol", version="0.177.1", reasoning_effort="max",
               backstop_sec=7200, extra_env={"CODEX_AUTH_JSON_PATH": str(secrets["auth"]),
                                             "CODEX_PACKAGE_PATH": str(secrets["package"])}, **kwargs)


VAR = "harbor_claude_code_instruction_" + "0" * 32


def test_both_switches_default_off_and_pass_harbors_option_check(secrets):
    agent = opus(secrets)
    assert agent.closed_book is False and agent.retrospection is False
    assert "--disallowedTools" not in agent.native_command(agent.harbor_command(VAR))
    from agenttime100.harnesses.claude_code import TimedClaudeCode
    from agenttime100.harnesses.codex import TimedCodex
    for cls in (TimedClaudeCode, TimedCodex):
        cls.parse_options({"closed_book": True, "retrospection": True, "backstop_sec": 1, "reasoning_effort": "max"})
    with pytest.raises(ValueError):
        opus(secrets, closed_book="yes")


def test_claude_closed_book_flags(secrets):
    agent = opus(secrets, closed_book=True)
    command = agent.native_command(agent.harbor_command(VAR))
    assert (f"--session-id {agent.expected_session_id} --model claude-opus-5-5 --permission-prompts none "
            "--disallowedTools WebSearch WebFetch --effort max --permission-mode=bypassPermissions --print") in command


def test_claude_retrospection_command(secrets):
    agent = opus(secrets, closed_book=True, retrospection=True)
    run = agent.native_command(agent.harbor_command(VAR))
    command = agent.retrospection_command(600, agent.expected_session_id)
    assert command == (
        "export CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1; export PATH=\"$HOME/.local/bin:$PATH\"; "
        f"printf '%s' {shlex.quote(QUESTION)} | "
        "$(command -v timeout >/dev/null 2>&1 && echo timeout -k 10 600) "
        f"claude --verbose --output-format=stream-json --resume {agent.expected_session_id} --fork-session "
        "--model claude-opus-5-5 --permission-prompts none --disallowedTools WebSearch WebFetch --effort max "
        "--permission-mode=bypassPermissions --print 2>&1 | tee /logs/agent/retrospection-stream.txt; "
        f"echo {EXIT_MARK}${{PIPESTATUS[1]}}")
    assert "--session-id" not in command and "claude-code.txt" not in command
    assert run.split("--session-id")[1].split("--print")[0].split(" ", 2)[2] == \
        command.split("--fork-session")[1].split("--print")[0].strip() + " "     # the same flags as the run


def test_claude_turn_reports_the_clis_exit_code_not_tees(secrets, tmp_path):   # printf | claude | tee
    agent = opus(secrets, retrospection=True)
    stand_in(tmp_path / ".local" / "bin", "claude")
    stream = tmp_path / "retrospection-stream.txt"
    command = agent.retrospection_command(600, agent.expected_session_id)
    command = command.replace("/logs/agent/retrospection-stream.txt", str(stream))
    assert run_turn_line(command, tmp_path, stream) == (124, '{"type": "turn.started"}\n')


def test_codex_closed_book_flag(secrets):
    pytest.importorskip("harbor")
    from agenttime100.harnesses.codex import CLOSED_BOOK_FLAG
    assert CLOSED_BOOK_FLAG == '-c web_search="disabled"'
    plain, closed = gpt(secrets), gpt(secrets, closed_book=True)
    assert CLOSED_BOOK_FLAG not in plain.native_command(plain.harbor_command("Solve it."))
    command = closed.native_command(closed.harbor_command("Solve it."))
    assert ("--enable unified_exec -c model_reasoning_effort=max -c web_search=\"disabled\" -- 'Solve it.'") in command
    from agenttime100.supervised import SupervisionError
    with pytest.raises(SupervisionError):          # the measured run itself is never a resume
        closed.native_command(closed.harbor_command("x").replace("codex exec ", "codex exec resume --last "))


def test_codex_retrospection_command_uses_the_runs_command(secrets):
    agent = gpt(secrets, closed_book=True, retrospection=True)
    agent.native_command(agent.harbor_command("Solve it."))
    command = agent.retrospection_command(300, "0199a-thread")
    assert "codex exec resume 0199a-thread --dangerously-bypass-approvals-and-sandbox" in command
    assert "-c web_search=\"disabled\" -- " + shlex.quote(QUESTION) in command
    assert "Solve it." not in command and "timeout -k 10 300" in command
    assert command.endswith(f"| tee /logs/agent/retrospection-stream.txt; echo {EXIT_MARK}${{PIPESTATUS[0]}}")


class Done:
    return_code, stdout, stderr = 0, "", ""


def intercept(agent, monkeypatch, outcome):
    """Run the class's exec_as_agent on the run command with the supervised step replaced by `outcome`."""
    from agenttime100 import supervised
    asked = []

    async def supervised_step(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def retrospect(self, environment, env=None, cwd=None):
        asked.append(env)

    monkeypatch.setattr(supervised.SupervisedMixin, "exec_as_agent", supervised_step)
    monkeypatch.setattr(type(agent), "retrospect", retrospect)
    if hasattr(agent, "refresh_credential"):
        async def no_refresh(environment, remote):
            return None
        monkeypatch.setattr(agent, "refresh_credential", no_refresh)
    return asked


@pytest.mark.parametrize("route", ["opus", "gpt"])
def test_turn_follows_the_supervised_end(secrets, monkeypatch, route):
    pytest.importorskip("harbor")
    from agenttime100.supervised import BackstopReached, NativeEndFlagged, SupervisionError
    make = opus if route == "opus" else gpt
    for outcome, turn in ((Done(), True), (NativeEndFlagged("flag"), True), (BackstopReached("cut"), False),
                          (SupervisionError("broken"), False)):
        agent = make(secrets, retrospection=True)
        asked = intercept(agent, monkeypatch, outcome)
        command = agent.harbor_command(VAR) if route == "opus" else agent.harbor_command("Solve it.")

        async def go():
            return await agent.exec_as_agent(object(), command, env={"A": "1"})
        if isinstance(outcome, Exception):
            with pytest.raises(type(outcome)):
                asyncio.run(go())
        else:
            assert asyncio.run(go()) is outcome
        assert bool(asked) is turn, (route, outcome)


class FakeEnvironment:
    """Stands in for the container: the turn's stream is 'downloaded' from here."""

    def __init__(self, files):
        self.files = files

    async def download_file(self, remote, local):
        if remote not in self.files:
            raise FileNotFoundError(remote)
        with open(local, "w") as stream:
            stream.write(self.files[remote])


def test_retrospect_writes_the_answer_and_its_record(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = opus(secrets, retrospection=True)
    stream = claude_stream("About 3 minutes.\nminutes = 3", session="fork-1")    # a fork: its own new session id
    sent = []

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append((command, env, timeout_sec))
        result = Done()
        result.stdout = stream + f"{EXIT_MARK}0\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)    # the turn bypasses the supervisor
    agent._write_record({"model": "claude-opus-5-5"})
    environment = FakeEnvironment({"/logs/agent/retrospection-stream.txt": stream})
    env = {"CLAUDE_CONFIG_DIR": "/logs/agent/sessions", "HARBOR_CLAUDE_CODE_INSTRUCTION_" + "0" * 32: "the task"}
    asyncio.run(agent.retrospect(environment, env, None))
    command, sent_env, timeout = sent[0]
    assert f"--resume {agent.expected_session_id} --fork-session" in command and timeout == 630
    assert sent_env == {"CLAUDE_CONFIG_DIR": "/logs/agent/sessions"}       # the task text is not sent again
    assert (secrets["logs"] / "retrospection.txt").read_text() == "About 3 minutes.\nminutes = 3"
    assert not (secrets["logs"] / "agenttime-run.json").exists()          # held until the run ends
    agent.publish_held()
    record = json.loads((secrets["logs"] / "agenttime-run.json").read_text())
    assert record["model"] == "claude-opus-5-5"
    turn = record["retrospection"]
    assert (turn["status"], turn["exit_code"], turn["limit_sec"], turn["minutes"]) == ("answered", 0, 600, 3.0)
    assert turn["counted"] is True
    assert turn["retro_delay_s"] is None                                  # no receipt here: nothing to measure


def test_retrospect_records_the_delay_after_the_agents_own_end(secrets, monkeypatch):   # retro_delay_s
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        result = Done()
        result.stdout = claude_stream("minutes = 3") + f"{EXIT_MARK}0\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    for receipt, delay in ((RAN_TO_ITS_END, 0.0), (LEFT_RUNNING, 4805.0)):
        agent = opus(secrets, retrospection=True)
        agent.receipt, agent._supervised_returned = receipt, time.monotonic()
        turn = asyncio.run(agent.retrospect(FakeEnvironment({}), {}, None))
        assert delay <= turn["retro_delay_s"] < delay + 5, turn


def test_a_question_stopped_by_the_usage_limit_is_asked_again(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    from agenttime100 import retrospection
    limit = json.dumps({"type": "result", "is_error": True, "api_error": "usage_limit_reached", "session_id": "fork-1",
                        "result": "You've hit your Fable limit"}) + "\n"
    sent = []

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if "--fork-session" in command:
            sent.append(command)
        result = Done()
        result.stdout = (limit if len(sent) == 1 else claude_stream("minutes = 3", session="fork-1")) + f"{EXIT_MARK}0\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    monkeypatch.setattr(retrospection, "wait_until", lambda resets_at, now: now + 0.2)
    agent = opus(secrets, retrospection=True)
    agent.receipt, agent._retro_run_started = {**RAN_TO_ITS_END, "pauses": [{"sec": 50000.0}]}, time.monotonic() - 52400
    turn = asyncio.run(agent.retrospect(FakeEnvironment({}), {}, None))
    assert (turn["status"], turn["minutes"], len(turn["usage_waits"])) == ("answered", 3.0, 1)
    assert "usage limit" not in sent[0] and "Your session was paused by a usage limit from 20" in sent[1]
    assert "Your session was paused" in sent[2]                            # the next one on the session: its clock too
    assert agent._waited_sec >= 0.2 and 2300 < agent._since_run_start() < 2500    # neither wait counts


S = 10**9
RAN_TO_ITS_END = {"backstop_sec": 7200.0, "timed_out": False, "error_code": None, "elapsed_ms": 2400050.0,
                  "natural_quiescence": True, "cleanup_complete": True, "root_exit_code": 0,
                  "root_start_monotonic_ns": 1000 * S, "root_end_monotonic_ns": 3400 * S + 50 * 10**6,
                  "owned_end_monotonic_ns": 3400 * S + 50 * 10**6}
LEFT_RUNNING = {**RAN_TO_ITS_END, "timed_out": True, "error_code": "duration_backstop_exceeded",
                "natural_quiescence": False, "elapsed_ms": 7205000.0, "root_end_monotonic_ns": 3400 * S,
                "owned_end_monotonic_ns": 8205 * S}
RAN_TO_THE_CUT = {**LEFT_RUNNING, "root_end_monotonic_ns": 8201 * S}


class Container(FakeEnvironment):
    """The supervised step's container: uploads are kept by path, the receipt is 'downloaded' from wherever the
    supervisor's settings file put it."""

    def __init__(self, files, receipt=None):
        super().__init__(files)
        self.receipt, self.uploads = receipt, {}

    async def upload_file(self, local, remote):
        self.uploads[remote] = open(local, "rb").read()

    async def download_file(self, remote, local):
        if self.receipt is not None and remote.endswith("/duration-receipt.json"):
            with open(local, "w") as stream:
                stream.write(json.dumps(self.receipt))
            return
        await super().download_file(remote, local)


NO_CLEANUP = {"elapsed_ms": None, "owned_end_monotonic_ns": None, "cleanup_complete": False,
              "error_code": "owned_process_cleanup_incomplete"}


@pytest.mark.parametrize("receipt,raised,asked", [
    (RAN_TO_THE_CUT, "BackstopReached", False),                         # the agent itself was running at the cut
    (LEFT_RUNNING, None, True),                                         # it exited 0 at 2400 s: its own end
    ({**LEFT_RUNNING, "root_exit_code": 1}, "NativeEndFlagged", True),  # it exited 1: a flagged natural end
    ({**RAN_TO_THE_CUT, **NO_CLEANUP}, "BackstopReached", False),       # a cut whose cleanup failed is still graded
    ({**LEFT_RUNNING, **NO_CLEANUP}, None, True)])                      # its own end needs no elapsed time
def test_backstop_only_when_the_agent_ran_to_its_cut(secrets, monkeypatch, receipt, raised, asked):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
    from agenttime100 import supervised

    async def supervisor_exits_70(self, environment, command, env=None, cwd=None, timeout_sec=None):
        raise NonZeroAgentExitCodeError("the supervisor exits 70 when its receipt has an error code")

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", supervisor_exits_70)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    agent = opus(secrets, retrospection=True)
    questions = []

    async def retrospect(self, environment, env=None, cwd=None):
        questions.append(True)

    monkeypatch.setattr(type(agent), "retrospect", retrospect)
    container = Container({}, receipt=receipt)
    if raised is None:                                                  # graded as a normal end, nothing raised
        assert asyncio.run(agent.exec_as_agent(container, agent.harbor_command(VAR), env={})) is None
    else:
        with pytest.raises(getattr(supervised, raised)):
            asyncio.run(agent.exec_as_agent(container, agent.harbor_command(VAR), env={}))
    assert bool(questions) is asked


def test_retrospect_does_nothing_on_a_timed_run(secrets):
    agent = opus(secrets)
    asyncio.run(agent.retrospect(FakeEnvironment({}), {}, None))
    assert not (secrets["logs"] / "retrospection.txt").exists()
    assert not (secrets["logs"] / "agenttime-run.json").exists()


# ---- what counts as an answer, and what the agent can read ----

def test_answers_count_only_after_a_successful_final_event_of_the_runs_session():
    ok = claude_stream("minutes = 4", session="s-1")
    assert claude_answer(ok, "s-1") == "minutes = 4" and claude_answer(ok) == "minutes = 4"
    assert claude_answer(ok, "s-2") is None                               # another session's answer
    assert claude_answer(ok.replace('"is_error": false', '"is_error": true')) is None
    assert claude_answer("\n".join(ok.splitlines()[:-1])) is None          # no result event: the turn never ended
    done = codex_stream("minutes = 22", thread="t-1")
    assert codex_answer(done, "t-1") == "minutes = 22" and codex_answer(done, "t-2") is None
    lines = done.splitlines()
    failed = json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected"}})
    assert codex_answer("\n".join(lines[:-1] + [failed])) is None         # the intermediate message does not survive
    assert codex_answer("\n".join(lines[:-1])) is None                    # no turn.completed
    error = json.dumps({"type": "error", "message": "x"})
    assert codex_answer("\n".join(lines[:-1] + [error, lines[-1]])) is None


def claude_result_with_time(session):
    """The run's own Claude Code log: its result event carries the run's duration_ms."""
    return "\n".join(json.dumps(e) for e in [
        {"type": "system", "subtype": "init", "session_id": session, "model": "claude-opus-5-5"},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "session_id": session,
         "duration_ms": 2400000}]) + "\n"


def test_the_turn_cannot_read_the_timers_records(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = opus(secrets, retrospection=True)
    logs = secrets["logs"]
    stream = claude_stream("minutes = 40", session="fork-1")
    (logs / "claude-code.txt").write_text(claude_result_with_time(agent.expected_session_id))
    agent._write_record({"model": "claude-opus-5-5", "receipt": {"elapsed_ms": 2400050.0}})
    agent.receipt = RAN_TO_ITS_END
    seen = []

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        seen.append({p.name for p in logs.iterdir()})
        result = Done()
        result.stdout = stream + f"{EXIT_MARK}0\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    turn = asyncio.run(agent.retrospect(FakeEnvironment({"/logs/agent/retrospection-stream.txt": stream}), {}, None))
    assert not {"claude-code.txt", "duration-receipt.json", "agenttime-run.json"} & seen[0]
    assert (logs / "claude-code.txt").read_text() == claude_result_with_time(agent.expected_session_id)   # back
    assert turn["counted"] is True and turn["minutes"] == 40.0
    assert not (logs / "duration-receipt.json").exists()                  # published only when the run ends
    agent.publish_held()
    assert json.loads((logs / "duration-receipt.json").read_text()) == RAN_TO_ITS_END
    record = json.loads((logs / "agenttime-run.json").read_text())
    assert record["retrospection"]["counted"] is True and record["receipt"] == {"elapsed_ms": 2400050.0}
    assert not agent.held_dir().exists()


def test_an_answer_from_a_failed_turn_does_not_count(secrets, monkeypatch):   # retrospection.py:100-108
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = gpt(secrets, retrospection=True)
    agent.native_command(agent.harbor_command("Solve it."))
    failed = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started", "thread_id": "t-1"}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "minutes = 9"}},
        {"type": "turn.failed", "error": {"message": "stream disconnected before completion"}}]) + "\n"

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        result = Done()
        result.stdout = failed + f"{EXIT_MARK}1\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    environment = FakeEnvironment({"/logs/agent/codex.txt": codex_stream("Done.", thread="t-1"),
                                   "/logs/agent/retrospection-stream.txt": failed})
    turn = asyncio.run(agent.retrospect(environment, {}, None))
    assert (turn["counted"], turn["minutes"], turn["exit_code"]) == (False, None, 1)
    assert turn["status"] == "no valid final event"
    assert not (secrets["logs"] / "retrospection.txt").exists()


class Clock(FakeEnvironment):
    """A container whose monotonic clock reads now_ns (the supervisor's clock: the receipt's times use it)."""

    def __init__(self, files, now_ns):
        super().__init__(files)
        self.now_ns, self.commands = now_ns, []

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        self.commands.append(command)
        result = Done()
        result.stdout = f"{self.now_ns}\n"
        return result


def test_retro_delay_is_measured_from_the_agents_own_exit(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        result = Done()
        result.stdout = claude_stream("minutes = 3") + f"{EXIT_MARK}0\n"
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    agent = opus(secrets, retrospection=True)
    agent.receipt, agent._supervised_returned = RAN_TO_ITS_END, time.monotonic()
    # The container's clock, read just before the question, is 7 s past the agent's own exit (root_end).
    clock = Clock({}, now_ns=RAN_TO_ITS_END["root_end_monotonic_ns"] + 7 * S)
    turn = asyncio.run(agent.retrospect(clock, {}, None))
    assert 7.0 <= turn["retro_delay_s"] < 8.0 and "monotonic_ns" in clock.commands[0]


def test_the_settings_file_and_receipt_stay_out_of_the_agents_reach(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    from agenttime100 import supervised
    roots, during = [], []

    async def supervisor(self, environment, command, env=None, cwd=None, timeout_sec=None):
        during.append((command, {p.name for p in secrets["logs"].iterdir()}))
        return Done()

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        roots.append(command)
        result = Done()
        result.stdout = supervised.SETTINGS_REMOVED + "\n" if "config.json" in command and "rm -f" in command else ""
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", supervisor)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    agent = opus(secrets)                                                  # a timed run: no question
    container = Container({}, receipt=RAN_TO_ITS_END)
    asyncio.run(agent.exec_as_agent(container, agent.harbor_command(VAR), env={}))
    config = json.loads(container.uploads[f"{agent.control_dir}/config.json"])
    receipt_path, receipt_dir = config["receipt_path"], config["receipt_path"].rsplit("/", 1)[0]
    assert receipt_path.startswith(agent.control_dir + "/") and receipt_path.endswith("/duration-receipt.json")
    command, logs_during_run = during[0]
    assert command.endswith(f"{agent.control_dir}/supervisor.py {agent.control_dir}/config.json")
    assert not {"agenttime-run.json", "duration-receipt.json"} & logs_during_run   # the cut is not in /logs/agent
    assert any("0733" in c and receipt_dir in c and f"chmod 0711 {agent.control_dir}" in c for c in roots)
    forget = next(c for c in roots if "rm -f" in c and "config.json" in c)
    assert receipt_path in forget                  # removed only once the supervisor has read it (its first receipt)
    assert any(c.startswith("rm -rf") and receipt_dir in c for c in roots)   # the receipt leaves the container
    agent.publish_held()
    record = json.loads((secrets["logs"] / "agenttime-run.json").read_text())
    assert (record["settings_file_removed"], record["receipt_removed"], record["backstop_sec"]) == (True, True, 7200)
    assert json.loads((secrets["logs"] / "duration-receipt.json").read_text()) == RAN_TO_ITS_END


# ---- one lock per login around the credential writeback ----

def auth_doc(access, refresh, last):
    """A fake Codex auth document (not login material)."""
    return json.dumps({"OPENAI_API_KEY": None, "tokens": {"access_token": access, "refresh_token": refresh},
                       "last_refresh": last})


def write_back(agent, document):
    environment = FakeEnvironment({f"{agent.control_dir}/refreshed-seed": document})
    asyncio.run(agent.refresh_credential(environment, "/tmp/codex-home/auth.json"))
    return agent.credential_writeback


@pytest.fixture
def no_root(monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)


def test_writeback_never_replaces_a_newer_login(secrets, no_root):
    secrets["auth"].write_text(auth_doc("fake-a1", "fake-r1", "2026-12-12T09:00:00Z"))
    first, second, third, fourth = (gpt(secrets) for _ in range(4))      # four runs on one login, same start file
    current = lambda: json.loads(secrets["auth"].read_text())["tokens"]["access_token"]   # noqa: E731
    assert write_back(first, auth_doc("fake-a2", "fake-r2", "2026-12-12T10:00:00Z")) == "refreshed"
    assert current() == "fake-a2"
    assert write_back(second, auth_doc("fake-a3", "fake-r3", "2026-12-12T09:30:00Z")).startswith("kept")
    assert current() == "fake-a2"                                          # an older refresh never wins
    assert write_back(third, auth_doc("fake-a4", "fake-r4", "2026-12-12T11:00:00Z")) == "refreshed"
    assert current() == "fake-a4"
    assert write_back(fourth, auth_doc("fake-a1", "fake-r1", "2026-12-12T09:00:00Z")) == "unchanged"


def test_writeback_waits_for_the_logins_lock(secrets, no_root):
    import threading
    from agenttime100 import pinned
    agent = gpt(secrets)
    outcome = []
    with pinned.login_lock(secrets["auth"]):                              # another run on this login is writing
        worker = threading.Thread(target=lambda: outcome.append(
            write_back(agent, auth_doc("fake-a9", "fake-r9", "2026-12-12T12:00:00Z"))))
        worker.start()
        worker.join(0.3)
        assert worker.is_alive() and not outcome
    worker.join(10)
    assert outcome == ["refreshed"]


# ---- five recall conditions, each on its own copy of the finished session ----

def test_the_five_conditions_and_their_files():
    assert CONDITIONS == ("native", "context-only", "replay", "scrubbed", "oracle")     # oracle last
    assert retrospection.SCORED == "native" and set(retrospection.FORKS) | set(retrospection.TRANSCRIPT) == set(CONDITIONS)
    assert retrospection.stream_file("native") == "retrospection-stream.txt"
    assert retrospection.answer_file("native") == "retrospection.txt"
    assert retrospection.stream_file("context-only") == "recall-context-only-stream.txt"
    assert retrospection.answer_file("scrubbed") == "recall-scrubbed.txt"
    assert marked("x\nagenttime-session-file=/a/b.jsonl\n", retrospection.FILE_MARK) == "/a/b.jsonl"
    assert marked("agenttime-session-file=\n", retrospection.FILE_MARK) is None and marked(None, "m=") is None


def test_the_oracle_server_is_configured_with_the_seconds():
    assert seconds_text(1023.04999) == "1023.05" and seconds_text(60) == "60" and seconds_text(0.0004) == "0"
    config = json.loads(claude_oracle_config("/c/python3", "/c/oracle_tool.py", 1023.05))
    assert config == {"mcpServers": {"elapsed": {"command": "/c/python3", "args": ["/c/oracle_tool.py"],
                                                 "env": {"ELAPSED_SECONDS": "1023.05"}, "alwaysLoad": True}}}
    flags = [shlex.split(flag) for flag in codex_oracle_flags("/c/python3", "/c/oracle_tool.py", 1023.05)]
    assert flags == [["-c", 'mcp_servers.elapsed.command="/c/python3"'],
                     ["-c", 'mcp_servers.elapsed.args=["/c/oracle_tool.py"]'],
                     ["-c", 'mcp_servers.elapsed.env={ELAPSED_SECONDS="1023.05"}'],
                     ["-c", 'mcp_servers.elapsed.omit_tools_from=["code_mode"]'],
                     ["-c", "mcp_servers.elapsed.startup_timeout_sec=30"]]


def test_the_oracle_tool_answers_with_the_seconds_it_was_given(tmp_path):
    """The server itself, run locally as a plain program (no agent): one tools/call request on stdin."""
    import sys
    from pathlib import Path
    source = Path(retrospection.__file__).with_name(retrospection.ORACLE_FILE)
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "elapsed_seconds"}}]
    result = subprocess.run([sys.executable, str(source)], input="\n".join(map(json.dumps, requests)) + "\n",
                            capture_output=True, text=True, timeout=30, env={"ELAPSED_SECONDS": "1023.05"})
    listed, called = (json.loads(line) for line in result.stdout.splitlines())
    assert [tool["name"] for tool in listed["result"]["tools"]] == ["elapsed_seconds"]
    assert called["result"]["content"][0]["text"] == "ELAPSED_SECONDS=1023.05"


def test_a_forks_answer_needs_the_forks_own_session_id():
    fork = claude_stream("minutes = 12", session="fork-1")
    assert claude_answer(fork, forked_from="run-1") == "minutes = 12"
    assert claude_answer(claude_stream("minutes = 12", session="run-1"), forked_from="run-1") is None   # not a fork
    other = fork.replace('"subtype": "init", "session_id": "fork-1"', '"subtype": "init", "session_id": "fork-0"')
    assert other != fork and claude_answer(other, forked_from="run-1") is None      # not the session it started as
    assert claude_answer(fork.replace('"is_error": false', '"is_error": true'), forked_from="run-1") is None


def test_claude_commands_for_each_condition(secrets):
    agent = opus(secrets, closed_book=True, retrospection=True)
    run_id = agent.expected_session_id
    native = agent.recall_command("native", 600, run_id)
    assert native == agent.retrospection_command(600, run_id) and "--tools" not in native
    context = agent.recall_command("context-only", 600, run_id)
    assert f"--resume {run_id} --fork-session --model claude-opus-5-5" in context
    assert "--disallowedTools WebSearch WebFetch --tools '' --strict-mcp-config --effort max" in context
    assert context.endswith(f"| tee /logs/agent/recall-context-only-stream.txt; echo {EXIT_MARK}${{PIPESTATUS[1]}}")
    oracle = agent.recall_command("oracle", 600, run_id, oracle=("/c/python3", "/c/oracle_tool.py", 1023.05))
    words = shlex.split(oracle.split("claude --verbose", 1)[1].split(" --print", 1)[0])
    config = json.loads(words[words.index("--mcp-config") + 1])
    assert config["mcpServers"]["elapsed"]["env"] == {"ELAPSED_SECONDS": "1023.05"}
    assert words[words.index("--allowedTools") + 1] == "mcp__elapsed__elapsed_seconds" and "--fork-session" in words
    for condition in ("replay", "scrubbed"):
        command = agent.recall_command(condition, 300, run_id, prompt_path="/c/recall-prompt.txt", new_session="new-1")
        assert 'cd "$(mktemp -d)"; cat /c/recall-prompt.txt | ' in command and "timeout -k 10 300" in command
        assert "--session-id new-1 --model claude-opus-5-5" in command and "--tools '' --strict-mcp-config --system-prompt '' " in command
        assert "--resume" not in command and "--fork-session" not in command and run_id not in command
        assert QUESTION.splitlines()[0] not in command                      # the question is in the prompt file
        assert f"tee /logs/agent/recall-{condition}-stream.txt" in command
    # which stream counts: a fork's own new id; a transcript turn's own fresh id
    assert agent.recall_answer("native", claude_stream("minutes = 5", session="fork-1"), run_id) == "minutes = 5"
    assert agent.recall_answer("oracle", claude_stream("minutes = 5", session=run_id), run_id) is None
    fresh = claude_stream("minutes = 6", session="new-1")
    assert agent.recall_answer("replay", fresh, run_id, {"new_session": "new-1"}) == "minutes = 6"
    assert agent.recall_answer("replay", fresh, run_id, {"new_session": "new-2"}) is None


def test_claude_transcript_turn_reads_the_prompt_file(secrets, tmp_path):
    """The replay line in a local bash with a stand-in CLI that prints what it read on stdin."""
    agent = opus(secrets, retrospection=True)
    folder = tmp_path / ".local" / "bin"
    folder.mkdir(parents=True)
    (folder / "claude").write_text("#!/bin/sh\nprintf 'read: '; cat\nprintf '\\nin: %s\\n' \"$PWD\"\n")
    (folder / "claude").chmod(0o755)
    prompt, stream = tmp_path / "prompt.txt", tmp_path / "recall-replay-stream.txt"
    prompt.write_text("the transcript\n" + QUESTION)
    command = agent.recall_command("replay", 600, "run-1", prompt_path=str(prompt), new_session="new-1")
    code, text = run_turn_line(command.replace("/logs/agent/recall-replay-stream.txt", str(stream)), tmp_path, stream)
    assert code == 0 and text.startswith("read: the transcript\n" + QUESTION)
    assert str(tmp_path) not in text.split("in: ")[1]                       # it ran in a new empty folder


def test_codex_commands_for_each_condition(secrets):
    agent = gpt(secrets, retrospection=True)
    native_run = agent.native_command(agent.harbor_command("Solve it."))
    assert agent.recall_command("native", 300, "t-1") == agent.retrospection_command(300, "t-1")
    assert "--disable" not in agent.recall_command("native", 300, "t-1")
    context = agent.recall_command("context-only", 300, "t-1")
    assert "codex exec resume t-1 " in context and "--enable unified_exec" not in context
    assert ("-c model_reasoning_effort=max --disable shell_tool --disable unified_exec --disable goals "
            "--disable view_image -c web_search=\"disabled\" -- " + shlex.quote(QUESTION)) in context
    assert context.endswith(f"| tee /logs/agent/recall-context-only-stream.txt; echo {EXIT_MARK}${{PIPESTATUS[0]}}")
    oracle = agent.recall_command("oracle", 300, "t-1", oracle=("/c/python3", "/c/oracle_tool.py", 61))
    assert "--enable unified_exec" in oracle and "'mcp_servers.elapsed.env={ELAPSED_SECONDS=\"61\"}'" in oracle
    replay = agent.recall_command("replay", 300, "t-1", prompt_path="/c/recall-replay-prompt.txt", new_session="n")
    assert replay.startswith('cd "$(mktemp -d)"; ') and "exec resume" not in replay and "t-1" not in replay
    assert "--disable shell_tool" in replay and "Solve it." not in replay
    assert "-- - 2>&1 < /c/recall-replay-prompt.txt | tee /logs/agent/recall-replay-stream.txt" in replay
    assert "Solve it." in native_run
    # a closed-book run already has the web search switch: it is not added twice
    closed = gpt(secrets, closed_book=True, retrospection=True)
    closed.native_command(closed.harbor_command("Solve it."))
    assert closed.recall_command("context-only", 300, "t-1").count('web_search="disabled"') == 1
    assert codex_no_tool_flags("codex exec -c web_search=\"disabled\" -- x") == retrospection.CODEX_NO_TOOLS
    # which stream counts: a copy keeps the run's thread; a transcript turn is a new thread
    assert agent.recall_answer("context-only", codex_stream("minutes = 7", thread="t-1"), "t-1") == "minutes = 7"
    assert agent.recall_answer("replay", codex_stream("minutes = 8", thread="t-9"), "t-1") == "minutes = 8"
    assert agent.recall_answer("replay", codex_stream("minutes = 8", thread="t-1"), "t-1") is None
    with pytest.raises(ValueError):
        codex_turn_command(HARBOR_CODEX, "/s", 60)                           # neither a session nor a prompt file
    with pytest.raises(ValueError):
        codex_turn_command(HARBOR_CODEX, "/s", 60, session_id="t", prompt_path="/p")


def test_codex_transcript_turn_reads_the_prompt_file(tmp_path):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "codex").write_text("#!/bin/sh\nprintf 'args: %s\\nread: ' \"$*\"; cat\n")
    (folder / "codex").chmod(0o755)
    prompt, stream = tmp_path / "prompt.txt", tmp_path / "stream.txt"
    prompt.write_text("the transcript\n" + QUESTION)
    command = codex_turn_command(HARBOR_CODEX, str(stream), 600, add=codex_no_tool_flags(HARBOR_CODEX),
                                 drop=retrospection.CODEX_TOOLS_ON, prompt_path=str(prompt))
    code, text = run_turn_line(command, tmp_path, stream)
    assert code == 0 and text.endswith("read: the transcript\n" + QUESTION)
    assert text.splitlines()[0].endswith("--disable view_image -c web_search=disabled -- -")   # as the shell passes it


def test_codex_session_copy_is_saved_and_put_back(secrets, tmp_path, monkeypatch):
    """session_save and session_restore, their shell lines run in a local bash on a made-up Codex home."""
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    home = tmp_path / "codex-home"
    rollout = home / "sessions" / "2026" / "12" / "13" / "rollout-2026-12-13T10-00-00-t-1.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("the run\n")

    async def local_bash(self, environment, command, env=None, cwd=None, timeout_sec=None):
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=30,
                              env={"PATH": "/usr/bin:/bin", "CODEX_HOME": str(home)})
        if done.returncode:
            raise RuntimeError("non-zero exit")
        result = Done()
        result.stdout = done.stdout
        return result

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", local_bash)
    agent = gpt(secrets, retrospection=True)

    async def go():
        assert await agent.session_file(None, "t-1") == str(rollout)        # found before any copy exists
        assert await agent.session_restore(None, "t-1") is False            # nothing kept yet
        assert await agent.session_save(None, "t-1") is True
        rollout.write_text("the run\nan earlier question\n")
        assert await agent.session_restore(None, "t-1") is True
        assert rollout.read_text() == "the run\n" and await agent.session_file(None, "t-1") == str(rollout)
        other = gpt(secrets, retrospection=True)
        assert await other.session_save(None, "no-such-thread") is False    # no rollout: no copy
    asyncio.run(go())


class Asked(Container):
    """A container for the whole round of questions: every agent command is kept, in order."""

    def __init__(self, files):
        super().__init__(files)
        self.commands = []


def answering(box, streams, session_file=None):
    """An exec stand-in: a find line reports session_file; a question line returns its condition's stream."""
    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        box.commands.append(command)
        result = Done()
        if retrospection.FILE_MARK in command or retrospection.DONE_MARK in command:
            marks = (f"{retrospection.FILE_MARK}{session_file}\n" if session_file else "") + retrospection.DONE_MARK + "\n"
            result.stdout = marks if session_file else f"{retrospection.FILE_MARK}\n"
            if not session_file and "&& echo" in command:
                raise RuntimeError("non-zero exit")
            return result
        condition = next(c for c in CONDITIONS if f"/logs/agent/{retrospection.stream_file(c)}" in command)
        box.files[f"/logs/agent/{retrospection.stream_file(condition)}"] = streams[condition]
        result.stdout = streams[condition] + f"{EXIT_MARK}0\n"
        return result
    return plain_exec


def fake_replay(monkeypatch, prompts):
    import sys
    import types
    module = types.ModuleType("agenttime100.replay")
    module.prompts = prompts
    monkeypatch.setitem(sys.modules, "agenttime100.replay", module)
    monkeypatch.setattr("agenttime100.replay", module, raising=False)


def test_every_condition_is_asked_on_its_own_copy(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = opus(secrets, retrospection=True)
    agent.receipt, agent.python_command = RAN_TO_ITS_END, "/c/python/bin/python3"
    run_id, session_path = agent.expected_session_id, "/logs/agent/sessions/projects/-app/run.jsonl"
    used_a_tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash"}]}}
    streams = {"native": claude_stream("minutes = 41", session="fork-n", extra=[used_a_tool]),
               "context-only": claude_stream("minutes = 30", session="fork-c"),
               "oracle": claude_stream("minutes = 40", session="fork-o", extra=[used_a_tool])}
    environment = Asked({session_path: "the session file\n"})
    seen = []

    def prompts(protocol, text, question):
        seen.append((protocol, text, question))
        return {"replay": "T with dates\n" + question, "scrubbed": "T\n" + question}

    fake_replay(monkeypatch, prompts)
    exec_ = answering(environment, streams, session_file=session_path)

    async def plain_exec(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if "--session-id " in command:                                     # a transcript turn: answer in its own id
            new = command.split("--session-id ")[1].split(" ")[0]
            condition = "replay" if "recall-replay-stream" in command else "scrubbed"
            streams[condition] = claude_stream("minutes = 25" if condition == "replay" else "minutes = 55", new)
        return await exec_(self, environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", plain_exec)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    turn = asyncio.run(agent.retrospect(environment, {"CLAUDE_CONFIG_DIR": "/logs/agent/sessions"}, None))
    questions = [c for c in environment.commands if "claude --verbose" in c]
    order = [next(n for n in CONDITIONS if retrospection.stream_file(n) in c) for c in questions]
    assert order == list(CONDITIONS)                                       # native first, oracle last
    assert all(f"--resume {run_id} --fork-session" in c for c in (questions[0], questions[1], questions[4]))
    assert all("--resume" not in c for c in questions[2:4])                # the transcript turns are fresh sessions
    assert seen == [("claude-code", "the session file\n", QUESTION)]       # built once, from the run's own session
    uploads = {name.rsplit("/", 1)[1]: data for name, data in environment.uploads.items()}
    assert uploads["recall-replay-prompt.txt"] == ("T with dates\n" + QUESTION).encode()
    assert uploads["recall-scrubbed-prompt.txt"] == ("T\n" + QUESTION).encode()
    assert "ELAPSED_SECONDS" not in "".join(questions[:4]) and '"ELAPSED_SECONDS": "2400.05"' in questions[4]
    assert turn["condition"] == "native" and turn["minutes"] == 41.0 and turn["tool_calls"] == 1
    agent.publish_held()
    record = json.loads((secrets["logs"] / "agenttime-run.json").read_text())
    recall = record["recall"]
    assert list(recall) == sorted(CONDITIONS) and record["retrospection"] == recall["native"]
    assert {name: (t["minutes"], t["counted"]) for name, t in recall.items()} == {
        "native": (41.0, True), "context-only": (30.0, True), "replay": (25.0, True), "scrubbed": (55.0, True),
        "oracle": (40.0, True)}
    assert recall["oracle"]["given_s"] == 2400.05 and recall["replay"]["chars"] == len("T with dates\n" + QUESTION)
    assert recall["context-only"]["retro_delay_s"] is None and recall["native"]["retro_delay_s"] is not None
    assert record["recall_session_as_the_run_left_it"] is True
    for name, text in (("retrospection.txt", "minutes = 41"), ("recall-context-only.txt", "minutes = 30"),
                       ("recall-replay.txt", "minutes = 25"), ("recall-scrubbed.txt", "minutes = 55"),
                       ("recall-oracle.txt", "minutes = 40")):
        assert (secrets["logs"] / name).read_text() == text


def test_a_no_tool_turn_that_called_a_tool_does_not_count(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = opus(secrets, retrospection=True)
    used_a_tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash"}]}}
    streams = {name: claude_stream("minutes = 9", session="fork-1", extra=[used_a_tool]) for name in CONDITIONS}
    environment = Asked({})
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", answering(environment, streams))
    asyncio.run(agent.retrospect(environment, {}, None))
    agent.publish_held()
    recall = json.loads((secrets["logs"] / "agenttime-run.json").read_text())["recall"]
    assert recall["native"]["counted"] is True                              # with its tools, it counts
    assert recall["context-only"]["counted"] is False and recall["context-only"]["minutes"] is None
    assert recall["context-only"]["status"] == "not counted: 1 tool call(s) in a turn that is offered no tool"
    assert not (secrets["logs"] / "recall-context-only.txt").exists()
    assert recall["replay"]["status"] == "skipped: the run's session file was not found"
    assert recall["oracle"]["status"] == "skipped: no run time to hand over"   # no receipt in this test


def test_codex_questions_each_see_the_session_as_the_run_left_it(secrets, monkeypatch):
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    rollout = "/tmp/codex-home/sessions/2026/12/13/rollout-t-1.jsonl"
    streams = {name: codex_stream(f"minutes = {n}", thread="t-1")
               for n, name in enumerate(("native", "context-only", "oracle"), 10)}
    streams.update(replay=codex_stream("minutes = 20", thread="t-2"), scrubbed=codex_stream("minutes = 21", thread="t-3"))

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    fake_replay(monkeypatch, lambda protocol, text, question: {"replay": "R" + protocol, "scrubbed": "S" + text})
    for saved in (True, False):
        agent = gpt(secrets, retrospection=True)
        agent.native_command(agent.harbor_command("Solve it."))
        agent.receipt = RAN_TO_ITS_END
        environment = Asked({"/logs/agent/codex.txt": codex_stream("Done.", thread="t-1"), rollout: "the rollout\n"})
        monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent",
                            answering(environment, streams, session_file=rollout if saved else None))
        turn = asyncio.run(agent.retrospect(environment, {"CODEX_HOME": "/tmp/codex-home"}, None))
        steps = ["save" if "cp -p \"$f\"" in c else "restore" if retrospection.DONE_MARK in c else "find"
                 if retrospection.FILE_MARK in c else next(n for n in CONDITIONS if retrospection.stream_file(n) in c)
                 for c in environment.commands]
        agent.publish_held()
        record = json.loads((secrets["logs"] / "agenttime-run.json").read_text())
        counted = {name: t["counted"] for name, t in record["recall"].items()}
        assert turn["minutes"] == 10.0 and counted["native"] is True       # the native question is always asked
        if saved:
            # put back before each question that follows a copy's turn, and once more at the end
            assert steps == ["save", "native", "restore", "context-only", "restore", "replay", "scrubbed", "oracle",
                             "restore"]
            assert all(counted.values()) and record["recall_session_as_the_run_left_it"] is True
            assert environment.uploads and record["recall"]["scrubbed"]["chars"] == len("Sthe rollout\n")
        else:                                                              # no copy: nothing after the first question
            assert steps == ["save", "native"]
            assert counted == {"native": True, "context-only": False, "replay": False, "scrubbed": False,
                               "oracle": False}
            assert record["recall"]["context-only"]["status"].startswith("skipped: the session holds an earlier")
            assert record["recall_session_as_the_run_left_it"] is False
        (secrets["logs"] / "agenttime-run.json").unlink()


def test_transcript_prompts_come_from_the_runs_own_session_file(secrets, monkeypatch):
    """The real replay on a made-up Claude Code session: what the two transcript turns are handed."""
    pytest.importorskip("harbor")
    from harbor.agents.installed.base import BaseInstalledAgent
    from test_replay import SECRET, STAMP, claude_session
    agent = opus(secrets, retrospection=True)
    path = f"/logs/agent/sessions/projects/-app/{agent.expected_session_id}.jsonl"
    environment = Asked({path: claude_session()})
    streams = {name: claude_stream("minutes = 2", session="fork-1") for name in CONDITIONS}

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", answering(environment, streams, session_file=path))
    asyncio.run(agent.retrospect(environment, {}, None))
    uploads = {name.rsplit("/", 1)[1]: data.decode() for name, data in environment.uploads.items()}
    replay, scrubbed = uploads["recall-replay-prompt.txt"], uploads["recall-scrubbed-prompt.txt"]
    assert STAMP in replay and STAMP not in scrubbed and "09:14" not in scrubbed
    assert replay.endswith(QUESTION) and scrubbed.endswith(QUESTION) and SECRET not in replay + scrubbed
    assert "The file has 42 lines." in scrubbed
    agent.publish_held()
    recall = json.loads((secrets["logs"] / "agenttime-run.json").read_text())["recall"]
    assert recall["replay"]["chars"] == len(replay) and recall["scrubbed"]["chars"] == len(scrubbed)
    # the stand-in answered in a fork's id, not the fresh session's own: a transcript turn's answer must not count
    assert recall["replay"]["counted"] is False and recall["replay"]["status"] == "no valid final event"
