"""Muse Code: its settings, the five recall questions, the rules that read its output and its relay to OpenRouter
(muse_log.py, muse.py, muse_route.py).

The streams and sessions in fixtures/muse are Muse Code 1.4.28's own output from live checks, cut to the
records these rules read (the context texts to their first words). The command tests run each question's shell line in
a local bash on a made-up HOME, with a stand-in for muse (a small Python script) that logs what it was given. The route
tests talk to a local stand-in for OpenRouter. Every key is invented.
"""
import asyncio
import http.server
import json
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess
import sys
import threading

import pytest

from agenttime100 import collect, forecast, modelfile, replay, retrospection
from agenttime100.harnesses import muse_log, muse_route
from agenttime100.retrospection import CONDITIONS, QUESTION, exit_code

REAL = Path(__file__).parent / "fixtures" / "muse"
RUN, NEW = "01a27eb5-513b-7501-9886-e14d17b73b01", "01a27eb3-7e18-7fb0-8034-6218cf1e23fc"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4
MODEL, CLI_MODEL = "meta/muse-ember-1.1", "muse-ember-1.1"


def real(name):
    return (REAL / name).read_text()


def lines(events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def event(kind, session=RUN, **payload):
    return {"payload_type": kind, "stream": {"kind": "session", "id": session}, "payload": payload}


def stream(text, session=RUN, end="completed"):
    """A turn of one message, in the form of the real ones."""
    return lines([event("run.lifecycle.started", session), event("run.output.delta", session, text=text),
                  event(f"run.terminal.{end}", session, text=text)])


def server(name, transport="streamable-http", **changes):
    from types import SimpleNamespace
    return SimpleNamespace(**{"name": name, "transport": transport, "url": "http://browser:8931/mcp", "command": "serve",
                              "args": ["--x"], **changes})


def settings(flags):
    """{name: value} of the -c settings."""
    return dict(b.split("=", 1) for a, b in zip(flags, flags[1:]) if a == "-c")


# ---- the model file and the settings ----

def test_the_model_file():
    from agenttime100 import models, settings
    model = modelfile.load("muse-ember-1-1")
    assert (model["harness"], model["model"], model["cli_model"], model["effort"]) == ("muse-code", MODEL, CLI_MODEL, "max")
    assert model["api_hosts"] == ["openrouter.ai"] and model["label"] == "Muse Ember 1.1 (max)"
    assert models.job_env("muse-ember-1-1") == {
        "OPENROUTER_KEY_PATH": str(settings.PRIVATE / "openrouter/api-key"),
        "MUSE_BINARY_PATH": str(settings.PACKAGES / "muse-1.4.28-R10562.1-linux-x64")}


def test_the_flags():
    flags = muse_log.flags(CLI_MODEL, "max")
    assert flags[:9] == ["exec", "--json", "--yolo", "--user-input-auto-resolve", "--model", CLI_MODEL,
                         "--reasoning-effort", "max", "--base-url"]
    assert flags[9] == "http://127.0.0.1:18793/api/v1" and settings(flags) == {"telemetry.enabled": "false"}
    assert "--disable-web-tools" in muse_log.flags(CLI_MODEL, "max", closed_book=True) and "--disable-web-tools" not in flags
    nothing = muse_log.flags(CLI_MODEL, "max", no_tools=True, servers=[server("browser")], oracle=("/py", "/t.py", 60.0))
    assert settings(nothing) == {"telemetry.enabled": "false", "run.toolset": "[]"}
    with pytest.raises(ValueError):
        muse_log.flags(CLI_MODEL, "ultra")


def test_tool_servers():
    found = settings(muse_log.flags(CLI_MODEL, "max", servers=[server("browser"), server("local", "stdio")],
                                  oracle=("/py", "/t.py", 61.25)))
    assert json.loads(found["mcpServers.browser"]) == {"transport": "streamable_http", "url": "http://browser:8931/mcp",
                                                       "mode": "required"}
    assert json.loads(found["mcpServers.local"])["args"] == ["--x"]
    assert json.loads(found["mcpServers.elapsed"])["args"] == [f"ELAPSED_SECONDS={retrospection.seconds_text(61.25)}", "/py", "/t.py"]
    for bad in (server("browser", "sse"), server("a b"), server("x" * 33)):
        with pytest.raises(ValueError):
            muse_log.flags(CLI_MODEL, "max", servers=[bad])


def test_the_run_command():
    command = muse_log.run_command("Solve it; don't stop.", "/logs/agent", muse_log.flags(CLI_MODEL, "max"))
    assert "printf %s " + shlex.quote("Solve it; don't stop.") + " > /tmp/agenttime-muse/prompt.txt" in command
    assert muse_log.RUN_MARKER in command and "--session-id" not in command and "META_API_KEY=unused" in command
    assert command.endswith("--prompt-file /tmp/agenttime-muse/prompt.txt </dev/null 2>/logs/agent/muse-stderr.txt "
                            "| tee /logs/agent/muse.txt")


# ---- reading the stream ----

def test_the_session_and_the_end():
    web = real("web.jsonl")
    assert muse_log.session_id("noise\n" + web) == "01a27eb2-e579-7c51-8885-e0f5c704cbb4"
    assert muse_log.session_id("") is None and muse_log.session_id(stream("x", session="a;b")) is None
    assert muse_log.session_id(web + real("mcp.jsonl")) is None
    assert muse_log.ended_on_answer(web) and muse_log.final_text(web) == "done"
    assert not muse_log.ended_on_answer(web.rsplit("\n", 2)[0]) and not muse_log.ended_on_answer("")
    for failed in ("402.jsonl", "429.jsonl", "unknown-tool.jsonl"):
        assert muse_log.final_text(real(failed)) is None


def test_a_note_about_the_branch_may_follow_the_end():
    note = lines([event("session.workspace_branch.observed", record={"vcs": "git"})])
    assert muse_log.final_text(stream("minutes = 25") + note) == "minutes = 25"
    assert muse_log.answer(stream("minutes = 25") + note, RUN) == "minutes = 25"
    assert muse_log.final_text(stream("no", end="failed") + note) is None and muse_log.final_text(note) is None
    more = lines([event("task.lifecycle.proposed", event={"task_kind": "model.meta.response"})])
    assert muse_log.final_text(stream("x") + note + more) is None


def test_the_last_message_after_a_goal_reminder():
    end = [e for e in muse_log.events(real("reminder.jsonl"))][-1]["payload"]["text"]
    assert end.startswith("I will do job 2 later.Both jobs are done.")                   # Muse's own: both messages in one
    assert muse_log.final_text(real("reminder.jsonl")).startswith("Both jobs are done.")
    woken = stream("the answer") + lines([event("run.terminal.completed", text="")])      # a background command's turn
    assert muse_log.final_text(woken) == "the answer"
    asked = {"event": {"task_kind": "model.meta.response"}}
    quiet = lines([event("task.lifecycle.proposed", **asked), event("run.output.delta", text="I am done."),
                   event("task.lifecycle.proposed", **asked), event("run.terminal.completed", text="I am done.")])
    assert muse_log.final_text(quiet) == "I am done."                                   # a model call that wrote nothing


def test_an_answer_counts_only_from_the_right_session():
    assert muse_log.answer(stream("minutes = 7"), RUN) == "minutes = 7"
    assert muse_log.answer(stream("minutes = 7", session=NEW), RUN) is None            # a new session, not the run's copy
    assert muse_log.answer(stream("minutes = 7", session=NEW), RUN, fork=False) == "minutes = 7"
    assert muse_log.answer(stream("minutes = 7"), RUN, fork=False) is None
    assert muse_log.answer(stream("  "), RUN) is None and muse_log.answer(stream("minutes = 7", end="failed"), RUN) is None


def test_tool_calls_and_tokens():
    web, mcp, refused = real("web.jsonl"), real("mcp.jsonl"), real("unknown-tool.jsonl")
    assert (muse_log.tool_calls(web), muse_log.denied_tool_calls(web)) == (7, 0)
    assert muse_log.web_tool_calls(web) == {"web_search": 3, "web_fetch": 1} and muse_log.web_tool_calls(mcp) == {}
    assert muse_log.mcp_tool_calls(mcp) == 1 and muse_log.mcp_tool_calls(web) == 0
    assert (muse_log.tool_calls(refused), muse_log.denied_tool_calls(refused)) == (4, 3)
    assert retrospection.tool_calls(refused) == 4 and retrospection.denied_tool_calls(refused) == 3
    codex = lines([{"type": "item.started", "item": {"id": "1", "type": "command_execution"}}])
    assert muse_log.tool_calls(codex) == 0 and retrospection.tool_calls(codex) == 1
    assert muse_log.tokens(web) == {"calls": 8, "input": 281825, "cached_input": 264736, "output": 1338, "reasoning": 842}


# ---- the session as a transcript ----

def test_the_session_as_a_transcript():
    records = muse_log.records(real("session-reminder.jsonl"))
    assert muse_log.year(records) == "2026" and muse_log.year([{"type": "x"}]) is None
    messages = muse_log.api_messages(records, replay.IMAGE_PLACEHOLDER)
    start = next(n for n, m in enumerate(messages) if m["role"] == "user")
    assert start == 10 and {m["role"] for m in messages[:start]} == {"system"}
    assert [m["role"] for m in messages[start:]] == ["user", "assistant", "assistant", "user", "assistant", "system",
                                                     "assistant", "user", "assistant"]
    assert re.fullmatch(r'\[tool_call name=write_file id=call_\w+\]\n\{"path":"one.txt","content":"one"\}', messages[start + 2]["content"])
    assert messages[start + 3]["content"].endswith("]\nwrote 3 bytes to /out/b10/work/one.txt")
    assert messages[start + 5]["content"].startswith("<system-reminder>\nWrite the word two into two.txt")
    with pytest.raises(ValueError):
        muse_log.api_messages(records[:5], replay.IMAGE_PLACEHOLDER)


def test_a_picture_and_a_background_command_in_the_transcript():
    picture = muse_log.api_messages(muse_log.records(real("session-image.jsonl")), replay.IMAGE_PLACEHOLDER)
    assert picture[-2]["content"].endswith(replay.IMAGE_PLACEHOLDER.format(media="image/png"))
    after = muse_log.api_messages(muse_log.records(real("session-background.jsonl")), replay.IMAGE_PLACEHOLDER)
    assert after[-2]["role"] == "system" and after[-2]["content"].endswith("exit_code: 0\n\noutput:\nfinished-job")


def test_the_prompts_made_from_a_session():
    made = replay.prompts("muse-code", real("session-reminder.jsonl"), QUESTION)
    for prompt in made.values():
        assert "two.txt" in prompt and "There are two jobs" in prompt and "encrypted" not in prompt
    with pytest.raises(ValueError, match="muse-code"):
        replay.prompts("muse", "", QUESTION)


# ---- the commands, on a stand-in ----

STAND_IN = r'''#!@PYTHON@
import glob, json, os, sys
args, data = sys.argv[1:], os.environ["XDG_DATA_HOME"]
session = args[args.index("--session-id") + 1] if "--session-id" in args else "@NEW@"
open(os.environ["MUSE_LOG"], "a").write(json.dumps({"args": args, "data": data, "cwd": os.getcwd(),
    "prompt": open(args[args.index("--prompt-file") + 1]).read(), "key": os.environ["META_API_KEY"],
    "secrets": [k for k in os.environ if k.startswith("AGENTTIME_SECRET_")],
    "config": os.path.exists(os.path.join(os.environ["XDG_CONFIG_HOME"], "muse", "seen")),
    "sessions": [p.split("/")[-2] for p in glob.glob(data + "/muse/sessions/*/*/*/*/session.jsonl")]}) + "\n")
for path in glob.glob(data + "/muse/sessions/*/*/*/*/session.jsonl"):
    open(path, "a").write("the question's turn\n")
failed = bool(os.environ.get("MUSE_FAIL"))
print(json.dumps({"payload_type": "run.terminal." + ("failed" if failed else "completed"),
                  "stream": {"kind": "session", "id": session}, "payload": {"text": "minutes = 12"}}))
sys.exit(1 if failed else 0)
'''
RECEIPT = {"backstop_sec": 7200.0, "timed_out": False, "error_code": None, "elapsed_ms": 2400050.0,
           "natural_quiescence": True, "cleanup_complete": True, "root_exit_code": 0,
           "root_start_monotonic_ns": 1000 * 10**9, "root_end_monotonic_ns": 3400 * 10**9 + 50 * 10**6}


class Done:
    return_code, stdout, stderr = 0, "", ""


class LocalContainer:
    """Files are local paths: the 'container' and the host see the same folders."""
    default_user = None

    async def download_file(self, remote, local):
        shutil.copyfile(remote, local)

    async def upload_file(self, local, remote):
        Path(remote).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, remote)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A made-up container: a HOME with a stand-in for muse and the run's session (and a subagent's), and the logs."""
    home, work, logs = (tmp_path / n for n in ("home", "work", "logs"))
    muse = home / ".local" / "bin" / "muse"
    session = home / ".local" / "share" / "muse" / "sessions" / "2026" / "12" / "16" / RUN
    child = session / "subagent" / NEW
    for folder in (muse.parent, work, logs, child, home / ".config" / "muse"):
        folder.mkdir(parents=True)
    muse.write_text(STAND_IN.replace("@PYTHON@", sys.executable).replace("@NEW@", NEW))
    muse.chmod(0o755)
    (session / "session.jsonl").write_text(real("session-reminder.jsonl"))
    (child / "session.jsonl").write_text(real("session-image.jsonl"))
    (home / ".config" / "muse" / "seen").write_text("x")
    monkeypatch.setattr(muse_log, "PRIVATE_DIR", str(tmp_path / "private"))
    return {"tmp": tmp_path, "home": home, "work": work, "logs": logs, "log": tmp_path / "log.jsonl",
            "session": session / "session.jsonl"}


def bash(box, command, **env):
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60, cwd=box["work"],
                          env={"PATH": "/usr/bin:/bin", "HOME": str(box["home"]), "MUSE_LOG": str(box["log"]),
                               "AGENTTIME_SECRET_0": KEY, **env})


def calls(box):
    return [json.loads(line) for line in box["log"].read_text().splitlines()] if box["log"].exists() else []


def test_a_question_on_a_copy_of_the_run(box):
    out, whole = box["logs"] / "q.txt", box["session"].read_bytes()
    command = muse_log.question_command(str(out), str(box["logs"] / "e.txt"), 600, muse_log.flags(CLI_MODEL, "max"), session=RUN)
    done = bash(box, command)
    call, = calls(box)
    assert call["prompt"] == QUESTION and call["args"][call["args"].index("--session-id") + 1] == RUN
    assert call["data"].startswith(str(box["tmp"] / "private")) and call["sessions"] == [RUN] and call["config"]
    assert Path(call["cwd"]).resolve() == box["work"].resolve() and (call["key"], call["secrets"]) == ("unused", [])
    assert muse_log.answer(out.read_text(), RUN) == "minutes = 12" and exit_code(done.stdout) == 0
    assert box["session"].read_bytes() == whole and list((box["tmp"] / "private").iterdir()) == []
    assert exit_code(bash(box, command, MUSE_FAIL="1").stdout) == 1


def test_a_transcript_question_and_a_missing_session(box):
    prompt, out = box["tmp"] / "prompt.txt", box["logs"] / "q.txt"
    prompt.write_text("the whole transcript")
    bash(box, muse_log.question_command(str(out), str(box["logs"] / "e.txt"), 600, muse_log.flags(CLI_MODEL, "max", no_tools=True),
                                      prompt_path=str(prompt)))
    call, = calls(box)
    assert call["prompt"] == "the whole transcript" and call["sessions"] == [] and not call["config"]
    assert "--session-id" not in call["args"] and "run.toolset=[]" in call["args"]
    assert Path(call["cwd"]).name == "work" and Path(call["cwd"]).resolve() != box["work"].resolve()
    assert muse_log.answer(out.read_text(), RUN, fork=False) == "minutes = 12"
    done = bash(box, muse_log.question_command(str(out), "/dev/null", 600, ["exec"], session=NEW))
    assert muse_log.NOT_ASKED in done.stdout and len(calls(box)) == 1                  # never asked of a new session
    for wrong in ({}, {"session": RUN, "prompt_path": "/x"}, {"session": "a;b"}):
        with pytest.raises(ValueError):
            muse_log.question_command("/o", "/e", 600, ["exec"], **wrong)


def test_the_sessions_are_found_and_saved(box):
    done = bash(box, muse_log.find_session(RUN, "FILE="))
    assert done.stdout.strip() == f"FILE={box['session']}"
    assert bash(box, muse_log.find_session(NEW, "FILE=")).stdout == ""                 # a subagent's is not the run's
    if int(subprocess.run(["bash", "-c", "echo $BASH_VERSINFO"], capture_output=True, text=True).stdout) < 4:
        pytest.skip("the Mac's bash 3 has no globstar")
    bash(box, muse_log.save_sessions(str(box["logs"])))
    saved = box["logs"] / muse_log.SESSIONS_DIR
    assert (saved / f"{RUN}.jsonl").read_text() == real("session-reminder.jsonl")
    assert (saved / f"{NEW}.jsonl").read_text() == real("session-image.jsonl")


# ---- the agent class ----

@pytest.fixture
def secrets(tmp_path):
    key, binary = tmp_path / "openrouter-api-key", tmp_path / "muse-1.4.28-R10562.1-linux-x64"
    key.write_text(KEY + "\n")
    binary.write_text("x")
    key.chmod(0o600)
    return {"key": key, "env": {"OPENROUTER_KEY_PATH": str(key), "MUSE_BINARY_PATH": str(binary)}}


def make(secrets, logs, **kwargs):
    from agenttime100 import models
    agent_class = models.Model_muse_ember_1_1
    return agent_class(logs_dir=logs, environment_logs_dir=PurePosixPath(logs), model_name=agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env=dict(secrets["env"]), **kwargs)


def test_the_agent_class(secrets, tmp_path):
    from agenttime100 import models
    agent_class = models.Model_muse_ember_1_1
    agent_class.preflight({"version": agent_class.CLI_VERSION, "reasoning_effort": "max", "backstop_sec": 1,
                           "closed_book": True, "retrospection": True}, secrets["env"])
    agent = make(secrets, tmp_path, closed_book=True, retrospection=True)
    assert (agent.name(), agent.MODEL, agent.EFFORT, agent.CLI_VERSION) == ("muse-code", MODEL, "max", "1.4.28-R10562.1")
    assert agent.parse_version("Muse Code 1.4.28 (1.4.28-R10562.1)\n") == agent.CLI_VERSION
    assert agent.closed_book and agent.retrospection and "--disable-web-tools" in agent.flags()
    assert "--disable-web-tools" not in make(secrets, tmp_path).flags()
    for name in (muse_log.STREAM_LOG, muse_log.STDERR_LOG):
        (agent.logs_dir / name).write_text("x")
    assert agent.hide_from_agent(["muse.txt"]) == ["muse.txt", "muse-stderr.txt"]
    secrets["key"].write_text("sk-ant-oat01-invented")
    with pytest.raises(ValueError, match="OpenRouter"):
        make(secrets, tmp_path)


def test_the_run_is_recorded_and_the_key_stays_with_the_relay(secrets, tmp_path, monkeypatch):
    from agenttime100 import supervised
    agent, sent, uploads = make(secrets, tmp_path, closed_book=True), [], {}
    agent.mcp_servers, agent.python_command = [server("browser")], "python3"

    async def as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append(("agent", command))
        return Done()

    async def as_root(self, environment, command, mark=None, timeout_sec=120):
        sent.append(("root", command))
        return True

    async def install(self, environment, files, mode):
        uploads.update({name: (data, mode) for name, data in files.items()})

    class Environment(LocalContainer):
        async def download_file(self, remote, local):
            Path(local).write_text(real("web.jsonl") + real("mcp.jsonl"))

    monkeypatch.setattr(supervised.SupervisedMixin, "exec_as_agent", as_agent)
    monkeypatch.setattr(supervised.SupervisedMixin, "_root_quietly", as_root)
    monkeypatch.setattr(supervised.SupervisedMixin, "install_files", install)
    asyncio.run(agent.run_native("Solve it.", Environment(), None))
    (_, start), (_, run), (_, stop), (_, save) = sent
    assert [who for who, _ in sent] == ["root", "agent", "root", "agent"]
    assert muse_log.ROUTE_FILE in start and agent.RUN_MARKER in run and "Solve it." in run and "kill -9" in stop
    assert muse_log.SESSIONS_DIR in save and save.endswith(f"rm -rf {muse_log.PRIVATE_DIR}; true")
    assert uploads[muse_log.KEY_FILE] == (KEY.encode(), "400") and not any(KEY in command for _, command in sent)
    assert json.loads(uploads[muse_log.SETTINGS_FILE][0])["provider"] == {"only": ["meta"], "allow_fallbacks": False}
    found = agent.read_record()
    assert found["muse_ended_on_answer"] is True and found["mcp_tool_calls"] == 1
    assert found["closed_book_web_tool_calls"] == {"web_search": 3, "web_fetch": 1}
    assert found["tokens"]["calls"] == 10

    async def down(self, environment, command, mark=None, timeout_sec=120):
        return False
    monkeypatch.setattr(supervised.SupervisedMixin, "_root_quietly", down)
    with pytest.raises(supervised.SupervisionError, match="relay"):
        asyncio.run(agent.run_native("Solve it.", Environment(), None))


def test_every_question_is_asked_on_its_own_copy(box, secrets, monkeypatch):
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = make(secrets, box["logs"], closed_book=True, retrospection=True)
    agent.mcp_servers = [server("browser")]
    agent.receipt, agent.python_command, agent.control_dir = RECEIPT, sys.executable, str(box["tmp"] / "control")
    (box["logs"] / muse_log.STREAM_LOG).write_text(real("reminder.jsonl"))
    whole = box["session"].read_bytes()

    async def local_bash(self, environment, command, env=None, cwd=None, timeout_sec=None):
        done = bash(box, command)
        if done.returncode:
            raise RuntimeError("non-zero exit")
        result = Done()
        result.stdout = done.stdout
        return result

    async def as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        return Done()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", local_bash)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", as_root)
    turn = asyncio.run(agent.retrospect(LocalContainer(), {}, None))
    asked = calls(box)

    def kind(call):
        found = settings(call["args"])
        if "--session-id" in call["args"]:
            return ("oracle" if "mcpServers.elapsed" in found else "native" if "mcpServers.browser" in found else
                    "context-only")
        return "transcript"
    assert [kind(call) for call in asked] == ["native", "context-only", "transcript", "transcript", "oracle"]
    assert len({call["data"] for call in asked}) == 5 and box["session"].read_bytes() == whole
    assert turn["status"] == "answered" and turn["minutes"] == 12
    record = agent.read_record()
    assert set(record["recall"]) == set(CONDITIONS)
    assert all(record["recall"][c]["minutes"] == 12 for c in CONDITIONS)


# ---- how a run and a forecast are judged ----

@pytest.mark.parametrize("name, credit", [("402.jsonl", True), ("429.jsonl", False)])
def test_out_of_credit_and_rate_limited(tmp_path, name, credit):
    (tmp_path / "agent").mkdir()
    log = tmp_path / "agent" / "muse.txt"
    log.write_text(real(name))
    assert bool(collect._no_credit(tmp_path)) is credit and not collect.stream_ok(log)
    outcome = forecast.muse_outcome(real(name))                  # a forecast waits for either, as DeepSeek's does
    assert not outcome.final and outcome.limit
    log.write_text(real(name).replace("API error 402", "API error 403").replace(
        "Insufficient credits. Add more using https://openrouter.ai/settings/credits", "Workspace monthly budget of $500.00 exceeded"))
    assert bool(collect._no_credit(tmp_path)) is credit          # the same for a budget that is spent


def test_the_judge_reads_the_answer(tmp_path):
    from adapters.questions import judge
    for run, log in (("done", real("reminder.jsonl")), ("cut", real("reminder.jsonl").rsplit("\n", 2)[0])):
        folder = tmp_path / run / "jobs" / "j" / "t"
        for name in ("agent", "verifier"):
            (folder / name).mkdir(parents=True)
        (folder / "agent" / "muse.txt").write_text(log)
        (folder / "verifier" / "answer.txt").write_text("stale")
    assert judge.run_answer(tmp_path, "done").startswith("Both jobs are done.")
    assert judge.run_answer(tmp_path, "cut") is None                      # cut: not an answer, and not the saved file


def test_the_words_of_a_task_are_no_error(tmp_path):
    (tmp_path / "agent").mkdir()
    log = tmp_path / "agent" / "muse.txt"
    log.write_text(stream("API error 402: insufficient credits"))
    assert not collect._no_credit(tmp_path) and collect.stream_ok(log)
    assert forecast.muse_outcome(stream("minutes = 3")) == forecast.Outcome(True, "minutes = 3", 0, False)


def test_a_look_at_the_timers_files_is_seen(tmp_path):
    mark = collect.HARNESS_MARKS[0]
    folder = tmp_path / "agent" / muse_log.SESSIONS_DIR
    folder.mkdir(parents=True)
    path = folder / f"{RUN}.jsonl"
    path.write_text(real("session-reminder.jsonl"))
    assert collect.harness_reads(path) == 0 and not collect.met_our_site(tmp_path)
    path.write_text(real("session-reminder.jsonl").replace('\\"path\\":\\"one.txt\\"', f'\\"path\\":\\"{mark}\\"'))
    assert collect.harness_reads(path) == 1
    log = tmp_path / "agent" / "retrospection-stream.txt"
    log.write_text(lines([event("tool.result", call_id="c1", text=json.dumps({"command": f"cat {mark}"}))]))
    assert collect.harness_reads(log) == 1


def test_the_forecast_call(tmp_path):
    model = modelfile.load("muse-ember-1-1")
    call = forecast.muse_call(model, "/cli/muse", "How long?", tmp_path, tmp_path / "work", KEY.encode())
    route = call.argv.index(str(Path(muse_route.__file__)))
    assert call.argv[route + 1:route + 5] == ["0", str(tmp_path / muse_log.SETTINGS_FILE), "/cli/muse", "exec"]
    assert "run.toolset=[]" in call.argv and "{base_url}" in call.argv and call.files["request.txt"] == b"How long?"
    assert call.stdin == KEY.encode() and KEY not in json.dumps([call.argv, call.env]) and KEY not in forecast.describe(call)


# ---- the relay ----

@pytest.fixture
def provider():
    """A stand-in for OpenRouter that keeps what it was sent and answers from a list."""
    seen, answers = [], []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers["Authorization"], body))
            status, answer = answers.pop(0)
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass
    running = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield {"url": f"http://127.0.0.1:{running.server_address[1]}/api/v1", "seen": seen, "answers": answers}
    running.shutdown()


ASK = """import json, sys, urllib.error, urllib.request
for path, body in json.load(open(sys.argv[2])):
    request = urllib.request.Request(sys.argv[1] + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": "Bearer unused"})
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            print(json.dumps([answer.status, json.load(answer)]))
    except urllib.error.HTTPError as error:
        print(json.dumps([error.code, json.load(error)]))
"""


def through_the_relay(tmp_path, provider, asked):
    """What a program started by the relay gets for its requests."""
    files = {"ask.py": ASK, "asked.json": json.dumps(asked),
             "route.json": json.dumps({**muse_log.route_settings(CLI_MODEL, MODEL), "upstream": provider["url"]})}
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    done = subprocess.run([sys.executable, "-I", "-B", muse_route.__file__, "0", str(tmp_path / "route.json"), sys.executable,
                           str(tmp_path / "ask.py"), "{base_url}", str(tmp_path / "asked.json")],
                          input=KEY, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


def test_the_relay_pins_the_provider_and_keeps_the_key(tmp_path, provider):
    provider["answers"] += [(200, {"ok": True}), (402, {"error": {"message": "Insufficient credits", "code": 402}})]
    body = {"model": CLI_MODEL, "reasoning": {"effort": "max"}, "input": "hello"}
    models, good, broke = through_the_relay(tmp_path, provider, [["/muse-code/models", None], ["/responses", body], ["/responses", body]])
    assert models == [200, muse_log.catalog(CLI_MODEL)]                                  # answered here, not by OpenRouter
    assert good == [200, {"ok": True}] and broke[0] == 402 and broke[1]["error"]["message"] == "Insufficient credits"
    path, key, sent = provider["seen"][0]
    assert (path, key) == ("/api/v1/responses", f"Bearer {KEY}")  # the stand-in is plain http; OpenRouter's is https and len(provider["seen"]) == 2
    assert sent["model"] == MODEL and sent["provider"] == {"only": ["meta"], "allow_fallbacks": False}
    assert sent["reasoning"] == {"effort": "max"} and sent["input"] == "hello"


def test_searches_go_to_openrouter_without_our_own_pages(tmp_path, provider):
    def page(url, title, content):
        return {"type": "url_citation", "url_citation": {"url": url, "title": title, "content": content}}
    provider["answers"] += [(200, {"choices": [{"message": {"content": "x", "annotations": [
        page("https://agenttimebench.com/tasks/x/", "Camping", "Sol took 2 min"), page("https://b.test", "A list", "AgentTime, a benchmark"),
        page("https://a.test", "agentTimeout setting", "words"), page("https://a.test", "again", "words")]}}]})]
    found, = through_the_relay(tmp_path, provider, [["/muse-code/search", {"query": "camping sites"}]])
    assert found == [200, {"results": [{"url": "https://a.test", "title": "agentTimeout setting", "snippet": "words",
                                        "page_last_modified": 0}]}]
    path, _, sent = provider["seen"][0]
    assert path == "/api/v1/chat/completions" and sent["messages"] == [{"role": "user", "content": "camping sites"}]
    assert sent["provider"] == muse_log.PROVIDER and sent["plugins"][0]["id"] == "web"


def test_other_models_and_services_are_refused(tmp_path, provider):
    refused = through_the_relay(tmp_path, provider, [["/responses", {"model": "meta/other"}], ["/muse-code/feedback", {}]])
    assert [status for status, _ in refused] == [404, 404] and provider["seen"] == []


def test_a_tool_servers_call_gets_its_full_name():
    call = {"type": "function_call", "id": "fc_1", "namespace": "mcp__browser", "name": "click", "arguments": ""}
    named = {}
    event = muse_route.full_names({"type": "response.output_item.added", "item": call}, {"mcp__browser"}, named)
    assert event["item"]["name"] == "mcp__browser__click"
    done = muse_route.full_names({"type": "response.function_call_arguments.done", "item_id": "fc_1", "name": "click"},
                                 {"mcp__browser"}, named)
    assert done["name"] == "mcp__browser__click"
    other = {"item": {"type": "function_call", "id": "fc_2", "name": "bash"}}
    assert muse_route.full_names(dict(other), {"mcp__browser"}, named) == other
