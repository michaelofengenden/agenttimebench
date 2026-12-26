"""DeepSeek Harness (`dsh`): its settings, the five recall questions and the rules that read its output (dsh_log.py,
dsh.py, dsh_route.mjs).

The first tests are pure. The command tests run each question's shell line in a local bash on a made-up HOME, with a
stand-in for dsh (a small Python script) that logs what it was given and answers in the harness's event format. The
class tests need Harbor 0.23.0, the route and session-file tests a local Node. Every key, session and stream is invented.
"""
import asyncio
import json
from pathlib import Path, PurePosixPath
import shlex
import shutil
import subprocess
import sys

import pytest

from agenttime100 import replay, retrospection
from agenttime100.harnesses import dsh_log
from agenttime100.retrospection import CONDITIONS, QUESTION, exit_code

RUN, NEW = "session-11111111-2222-4333-8444-555555555555", "session-99999999-2222-4333-8444-555555555555"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4
MODEL = "deepseek/deepseek-v4.1-flash-1214"
T0 = 1_765_360_800_000     # 10 Dec 2025, in milliseconds
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="no local Node")


def lines(events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def stream(text, session=RUN, tools=(), refused=(), reason="completed", final=True):
    """One headless turn's JSON events."""
    events = [{"type": "session", "sessionId": session, "cwd": "/work"}]
    for n, name in enumerate([*tools, *refused]):
        events.append({"type": "tool_call", "callId": f"c{n}", "tool": name, "input": {"command": "ls"}})
        events.append({"type": "tool_result", "callId": f"c{n}", "status": "completed", "result": "ok"} if n < len(tools)
                      else {"type": "tool_result", "callId": f"c{n}", "status": "error", "result": "Error: unknown tool",
                            "error": {"name": "ToolNotFoundError", "code": "UNKNOWN_TOOL"}})
    events.append({"type": "text", "text": text})
    if final:
        kind = {"kind": reason} if reason == "completed" else {"kind": reason, "error": {"message": "500: oops"}}
        events.append({"type": "final", "sessionId": session, "reason": kind, "text": text})
    return lines(events)


def rows(text):
    return {row.get("id", "insert"): row for row in json.loads(text)}


# ---- settings ----

def test_the_model_settings():
    found = rows(dsh_log.patch(MODEL, "max"))
    provider = found["llm-pi-ai"]["config"]["providers"]["openrouter"]
    assert (provider["baseURL"], provider["apiKeyEnv"], provider["reasoning"]) == (
        "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "max")
    entry, = provider["models"]
    assert (entry["id"], entry["contextWindow"], entry["maxTokens"]) == (MODEL, 1048576, 256000)
    assert found["agent-default-model"]["config"] == {"provider": "openrouter", "model": MODEL}
    assert found["web-search-deepseek"]["config"]["model"] == MODEL                  # search is DeepSeek's own, same key
    assert {i for i, row in found.items() if row.get("disabled")} == {
        "llm-deepseek", "llm-deepseek-account", "session-telemetry-otel", "session-title-llm"}
    assert "insert" not in found and "sk-or" not in json.dumps(list(found.values()))
    with pytest.raises(ValueError):
        dsh_log.patch(MODEL, "ultra")


def test_closed_book_and_no_tools():
    off = {i for i, row in rows(dsh_log.patch(MODEL, "max", closed_book=True)).items() if row.get("disabled")}
    assert "tool-web" in off and not off & (set(dsh_log.TOOL_ROWS) - {"tool-web"})
    nothing = rows(dsh_log.patch(MODEL, "max", no_tools=True, servers=[server("browser")], oracle=("/py", "/t.py", 60.0)))
    assert set(dsh_log.TOOL_ROWS) <= {i for i, row in nothing.items() if row.get("disabled")} and "insert" not in nothing


def server(name, transport="streamable-http", **changes):
    from types import SimpleNamespace
    return SimpleNamespace(**{"name": name, "transport": transport, "url": "http://browser:8931/mcp", "command": "serve",
                              "args": ["--x"], **changes})


def test_tool_servers():
    added = rows(dsh_log.patch(MODEL, "max", servers=[server("browser"), server("local", "stdio")],
                             oracle=("/py", "/t.py", 61.25)))["insert"]["insert"]
    configs = {row["config"]["serverName"]: row["config"] for row in added}
    assert configs["browser"] == {"serverName": "browser", "transport": "streamable-http",
                                  "url": "http://browser:8931/mcp", "failOnStartupError": True}
    assert configs["local"]["command"] == "serve" and configs["local"]["args"] == ["--x"]
    assert configs["elapsed"]["args"] == ["/t.py"]
    assert configs["elapsed"]["env"] == {"ELAPSED_SECONDS": retrospection.seconds_text(61.25)}
    assert {row["name"] for row in added} == {"@deepseek-ai/dsh-mcp-client"}
    for bad in (server("browser", "sse"), server("a b"), server("x" * 33)):
        with pytest.raises(ValueError):
            dsh_log.patch(MODEL, "max", servers=[bad])


def test_the_run_command():
    command = dsh_log.run_command("Solve it; don't stop.", "/logs/agent")
    assert command.startswith("printf %s " + shlex.quote("Solve it; don't stop.") + " | " + dsh_log.RUN_MARKER)
    assert command.endswith("--json --permission-mode danger-full-access --approval-policy never - "
                            "2>/logs/agent/dsh-stderr.txt | tee /logs/agent/dsh.txt")
    assert '--patch "/opt/dsh/run-patch.yml"' in command and "--session-id" not in command


# ---- reading the stream ----

def test_the_session_and_the_end():
    good = stream("done", tools=["bash"])
    assert dsh_log.session_id("noise\n" + good) == RUN and dsh_log.session_id(stream("x", session="a;b")) is None
    assert dsh_log.session_id("") is None
    assert dsh_log.ended_on_answer(good) and dsh_log.final_text(good) == "done"
    assert not dsh_log.ended_on_answer(stream("done", final=False)) and not dsh_log.ended_on_answer(stream("", reason="error"))
    assert not dsh_log.ended_on_answer("") and not dsh_log.ended_on_answer('{"type": "final", "reason": null}')


def test_an_answer_counts_only_from_the_right_session():
    assert dsh_log.answer(stream("minutes = 7"), RUN) == "minutes = 7"
    assert dsh_log.answer(stream("minutes = 7", session=NEW), RUN) is None             # a new session, not the run's copy
    assert dsh_log.answer(stream("minutes = 7", session=NEW), RUN, fork=False) == "minutes = 7"
    assert dsh_log.answer(stream("minutes = 7"), RUN, fork=False) is None
    assert dsh_log.answer(stream("  "), RUN) is None and dsh_log.answer(stream("minutes = 7", final=False), RUN) is None
    assert dsh_log.answer(stream("minutes = 7", reason="error"), RUN) is None


def test_tool_calls():
    mixed = stream("x", tools=["bash", "web_search", "web_fetch", "web_search", "mcp__browser__click"],
                   refused=["web_search", "read"])
    assert dsh_log.tool_calls(mixed) == 7 and dsh_log.denied_tool_calls(mixed) == 2
    assert dsh_log.web_tool_calls(mixed) == {"web_search": 2, "web_fetch": 1} and dsh_log.mcp_tool_calls(mixed) == 1
    assert retrospection.tool_calls(mixed) == 7 and retrospection.denied_tool_calls(mixed) == 2
    codex = lines([{"type": "item.started", "item": {"id": "1", "type": "command_execution"}}])
    assert dsh_log.tool_calls(codex) == 0 and retrospection.tool_calls(codex) == 1


# ---- the session as a transcript ----

def session_records():
    def record(kind, n, **data):
        return {"type": kind, "seq": n, "time": T0 + n, "data": data}
    return [
        {"type": "session", "version": 4, "id": RUN, "createdAt": T0, "cwd": "/work"},
        record("request/header", 1, header={"tools": [{"name": "bash"}]}),
        record("system/message", 2, message={"role": "system", "content": [{"type": "text", "text": "SYSTEM PROMPT"}]}),
        record("user/message", 3, role="user", content=[{"type": "text", "text": "Count the lines in data.txt."}]),
        record("assistant/message", 4, message={"role": "assistant", "content": [
            {"type": "reasoning", "text": "SECRET-THOUGHT"}, {"type": "text", "text": "I will count them."},
            {"type": "tool-call", "id": "c1", "name": "bash", "arguments": '{"command":"wc -l data.txt"}'}]}),
        record("tool/call", 5, callId="c1", name="bash", arguments='{"command":"wc -l data.txt"}'),
        record("tool/result", 6, message={"role": "tool", "toolCallId": "c1", "content": [
            {"type": "text", "text": "42 data.txt, written 2025-12-10 09:14:37 UTC"},
            {"type": "image", "attachment": {"attachmentId": "sha256:0", "mediaType": "image/png"}}]}),
        record("assistant/message", 7, message={"role": "assistant", "content": [
            {"type": "text", "text": "The file has 42 lines."}]}),
    ]


def test_the_session_as_a_transcript():
    records = session_records()
    assert dsh_log.year(records) == "2025" and dsh_log.year([{"type": "x"}]) is None
    messages = dsh_log.api_messages(records, replay.IMAGE_PLACEHOLDER)
    assert [m["role"] for m in messages] == ["user", "assistant", "assistant", "user", "assistant"]
    assert messages[2]["content"] == '[tool_call name=bash id=c1]\n{"command":"wc -l data.txt"}'
    assert messages[3]["content"].startswith("[tool_result id=c1]\n42 data.txt")
    assert messages[3]["content"].endswith(replay.IMAGE_PLACEHOLDER.format(media="image/png"))
    made = replay.prompts("deepseek-harness", lines(records), QUESTION)
    assert all(text in made["replay"] for text in ("Count the lines", "wc -l data.txt", "09:14:37", "42 lines."))
    assert "09:14:37" not in made["scrubbed"] and "wc -l data.txt" in made["scrubbed"]
    for prompt in made.values():
        assert not any(hidden in prompt for hidden in ("SECRET-THOUGHT", "SYSTEM PROMPT", "iVBOR"))
    with pytest.raises(ValueError):
        dsh_log.api_messages(records[:3], replay.IMAGE_PLACEHOLDER)


# ---- the commands, on a stand-in ----

STAND_IN = r'''#!@PYTHON@
import json, os, sys
home, args, text = os.environ["DSH_HOME"], sys.argv[1:], sys.stdin.read()
patch = json.load(open(args[args.index("--patch") + 1]))
session = args[args.index("--session-id") + 1] if "--session-id" in args else "@NEW@"
open(os.environ["DSH_LOG"], "a").write(json.dumps({"args": args, "home": home, "cwd": os.getcwd(), "stdin": text,
    "patch": patch, "sessions": sorted(n for _, _, f in os.walk(os.path.join(home, "sessions")) for n in f)}) + "\n")
open(os.path.join(home, "touched"), "w").write("x")
print(json.dumps({"type": "session", "sessionId": session, "cwd": os.getcwd()}))
failed = os.environ.get("DSH_FAIL")
print(json.dumps({"type": "final", "sessionId": session, "text": "" if failed else "minutes = 12",
                  "reason": {"kind": "error"} if failed else {"kind": "completed"}}))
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
    """A made-up container: the package with a stand-in for dsh, a HOME holding the run's (compressed) session, logs."""
    package, home, work, logs = (tmp_path / n for n in ("package", "home", "work", "logs"))
    for folder in (package / "bin", package / "node" / "bin", home, work, logs):
        folder.mkdir(parents=True)
    (package / "bin" / "dsh").write_text(STAND_IN.replace("@PYTHON@", sys.executable).replace("@NEW@", NEW))
    (package / "bin" / "dsh").chmod(0o755)
    folder = home / ".dsh" / "sessions" / "--work--" / RUN
    folder.mkdir(parents=True)
    if NODE:
        (package / "node" / "bin" / "node").symlink_to(NODE)
        plain = tmp_path / "session.jsonl"
        plain.write_text(lines(session_records()))
        subprocess.run([NODE, "-e", 'const f=require("fs"),z=require("zlib");f.writeFileSync(process.argv[2],'
                        "z.zstdCompressSync(f.readFileSync(process.argv[1])))", str(plain),
                        str(folder / dsh_log.SESSION_FILE)], check=True)
    monkeypatch.setattr(dsh_log, "ROOT", str(package))
    monkeypatch.setattr(dsh_log, "PRIVATE_DIR", str(tmp_path / "private"))
    return {"tmp": tmp_path, "package": package, "home": home, "work": work, "logs": logs, "log": tmp_path / "log.jsonl",
            "session": folder / dsh_log.SESSION_FILE}


def bash(box, command, **env):
    return subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60, cwd=box["work"],
                          env={"PATH": "/usr/bin:/bin", "HOME": str(box["home"]), "DSH_LOG": str(box["log"]), **env})


def calls(box):
    return [json.loads(line) for line in box["log"].read_text().splitlines()] if box["log"].exists() else []


@needs_node
def test_a_question_on_a_copy_of_the_run(box):
    out = box["logs"] / "q.txt"
    command = dsh_log.question_command(str(out), str(box["logs"] / "e.txt"), 600, dsh_log.patch(MODEL, "max"), session=RUN)
    done = bash(box, command)
    call, = calls(box)
    assert call["stdin"] == QUESTION and call["args"][call["args"].index("--session-id") + 1] == RUN
    assert call["home"].startswith(str(box["tmp"] / "private")) and call["sessions"] == [dsh_log.SESSION_FILE]
    assert Path(call["cwd"]).resolve() == box["work"].resolve()                        # the harness refuses another folder
    assert dsh_log.answer(out.read_text(), RUN) == "minutes = 12" and exit_code(done.stdout) == 0
    assert not (box["home"] / ".dsh" / "touched").exists() and list((box["tmp"] / "private").iterdir()) == []
    assert exit_code(bash(box, command, DSH_FAIL="1").stdout) == 1


@needs_node
def test_a_transcript_question_and_a_missing_session(box):
    prompt, out = box["tmp"] / "prompt.txt", box["logs"] / "q.txt"
    prompt.write_text("the whole transcript")
    bash(box, dsh_log.question_command(str(out), str(box["logs"] / "e.txt"), 600, dsh_log.patch(MODEL, "max", no_tools=True),
                                     prompt_path=str(prompt)))
    call, = calls(box)
    assert call["stdin"] == "the whole transcript" and call["sessions"] == [] and "--session-id" not in call["args"]
    assert Path(call["cwd"]).name == "work" and Path(call["cwd"]).resolve() != box["work"].resolve()
    assert dsh_log.answer(out.read_text(), RUN, fork=False) == "minutes = 12"
    done = bash(box, dsh_log.question_command(str(out), "/dev/null", 600, "[]", session=NEW))
    assert dsh_log.NOT_ASKED in done.stdout and len(calls(box)) == 1                     # never asked of a new session
    for wrong in ({}, {"session": RUN, "prompt_path": "/x"}, {"session": "a;b"}):
        with pytest.raises(ValueError):
            dsh_log.question_command("/o", "/e", 600, "[]", **wrong)


@needs_node
def test_sessions_are_saved_as_plain_text(box):
    done = bash(box, dsh_log.unpack_session(RUN, "FILE="))
    path = Path(done.stdout.strip().removeprefix("FILE="))
    assert path.read_text() == lines(session_records()) and path.stat().st_mode & 0o777 == 0o600
    assert bash(box, dsh_log.unpack_session(NEW, "FILE=")).stdout == ""
    whole = box["session"].read_bytes()
    bash(box, dsh_log.save_sessions(str(box["logs"])))
    assert (box["logs"] / dsh_log.SESSIONS_DIR / f"{RUN}.jsonl").read_text() == lines(session_records())
    assert not path.parent.exists() and box["session"].read_bytes() == whole


# ---- the agent class ----

@pytest.fixture
def secrets(tmp_path):
    key, package = tmp_path / "openrouter-api-key", tmp_path / "dsh-0.3.0-rc.2-linux-x64.tar.gz"
    key.write_text(KEY + "\n")
    package.write_text("x")
    key.chmod(0o600)
    package.with_name(package.name + "-musl").write_text("musl")
    return {"key": key, "package": package, "env": {"OPENROUTER_KEY_PATH": str(key), "DSH_PACKAGE_PATH": str(package)}}


def make(secrets, logs, **kwargs):
    from agenttime100 import models
    agent_class = models.Model_deepseek_v4_1_flash
    return agent_class(logs_dir=logs, environment_logs_dir=PurePosixPath(logs), model_name=agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env=dict(secrets["env"]), **kwargs)


def test_the_agent_class(secrets, tmp_path):
    from agenttime100 import models
    agent_class = models.Model_deepseek_v4_1_flash
    agent_class.preflight({"version": agent_class.CLI_VERSION, "reasoning_effort": "max", "backstop_sec": 1,
                           "closed_book": True, "retrospection": True}, secrets["env"])
    agent = make(secrets, tmp_path, closed_book=True, retrospection=True)
    assert (agent.name(), agent.MODEL, agent.EFFORT, agent.CLI_VERSION) == ("deepseek-harness", MODEL, "max", "0.3.0-rc.2")
    assert agent.extra_env["OPENROUTER_API_KEY"] == KEY and agent.closed_book and agent.retrospection
    assert rows(agent.patch())["tool-web"]["disabled"] is True and KEY not in agent.patch()
    assert "tool-web" not in rows(make(secrets, tmp_path).patch())
    for name in (dsh_log.STREAM_LOG, dsh_log.STDERR_LOG):
        (agent.logs_dir / name).write_text("x")
    assert agent.hide_from_agent(["dsh.txt"]) == ["dsh.txt", "dsh-stderr.txt"]
    secrets["key"].write_text("sk-ant-oat01-invented")
    with pytest.raises(ValueError, match="OpenRouter"):
        make(secrets, tmp_path)


@pytest.mark.parametrize("musl", [False, True])
def test_the_install_takes_the_right_build(secrets, tmp_path, monkeypatch, musl):
    from harbor.agents.installed.base import BaseInstalledAgent
    from agenttime100.harnesses.dsh import MUSL_PROBE
    agent, sent, uploads = make(secrets, tmp_path), [], {}

    async def command(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append(command)
        result = Done()
        result.stdout = "0.3.0-rc.2\n" if "--version" in command else ""
        return result

    class Environment(LocalContainer):
        async def exec(self, command, timeout_sec=None, **kwargs):
            sent.append(command)
            result = Done()
            result.return_code = 1 if command == MUSL_PROBE and not musl else 0
            return result

        async def upload_file(self, local, remote):
            uploads[remote] = Path(local).read_bytes()

    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", command)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_agent", command)
    asyncio.run(agent.install(Environment()))
    assert "command -v bash" in sent[0]                                                 # its shell tool needs bash
    assert uploads["/opt/dsh/package.tar.gz"] == (b"musl" if musl else b"x")
    assert uploads["/opt/dsh/bin/dsh"] == dsh_log.START.encode() and uploads["/opt/dsh/run-patch.yml"] == agent.patch().encode()
    assert b"only: ['deepseek']" in uploads["/opt/dsh/dsh_route.mjs"]
    agent.CLI_VERSION = "9"
    with pytest.raises(Exception, match="pinned version"):
        asyncio.run(agent.install(Environment()))


def test_the_run_is_recorded(secrets, tmp_path, monkeypatch):
    from agenttime100 import supervised
    agent, sent = make(secrets, tmp_path, closed_book=True), []
    agent.mcp_servers = [server("browser")]

    async def record(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append(command)
        return Done()

    class Environment(LocalContainer):
        async def download_file(self, remote, local):
            Path(local).write_text(stream("done", tools=["bash", "mcp__browser__click", "web_fetch"], refused=["web_search"]))

    monkeypatch.setattr(supervised.SupervisedMixin, "exec_as_agent", record)
    asyncio.run(agent.run_native("Solve it.", Environment(), None))
    assert agent.RUN_MARKER in sent[0] and "Solve it." in sent[0]
    assert sent[-1].endswith(f"rm -rf {dsh_log.PRIVATE_DIR}; true") and dsh_log.SESSIONS_DIR in sent[-1]
    found = agent.read_record()
    assert found["dsh_ended_on_answer"] is True and found["mcp_tool_calls"] == 1
    assert found["closed_book_web_tool_calls"] == {"web_fetch": 1}


@needs_node
def test_every_question_is_asked_on_its_own_copy(box, secrets, monkeypatch):
    from harbor.agents.installed.base import BaseInstalledAgent
    agent = make(secrets, box["logs"], closed_book=True, retrospection=True)
    agent.mcp_servers = [server("browser")]
    agent.receipt, agent.python_command, agent.control_dir = RECEIPT, sys.executable, str(box["tmp"] / "control")
    (box["logs"] / dsh_log.STREAM_LOG).write_text(stream("done", tools=["bash"]))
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
        servers = {r["config"]["serverName"] for r in rows(json.dumps(call["patch"])).get("insert", {}).get("insert", [])}
        if "--session-id" in call["args"]:
            return "oracle" if "elapsed" in servers else "native" if servers == {"browser"} else "context-only"
        return "replay" if "09:14:37" in call["stdin"] else "scrubbed"
    assert [kind(call) for call in asked] == list(CONDITIONS)
    assert len({call["home"] for call in asked}) == 5 and box["session"].read_bytes() == whole
    assert turn["status"] == "answered" and turn["minutes"] == 12
    record = agent.read_record()
    assert set(record["recall"]) == set(CONDITIONS)
    assert all(record["recall"][c]["minutes"] == 12 for c in CONDITIONS)


# ---- the route file ----

@needs_node
def test_the_route_file(tmp_path):
    script = tmp_path / "t.mjs"
    script.write_text("""
const sent = []
globalThis.fetch = async (url, init) => { sent.push([String(url), init?.body ? JSON.parse(init.body) : null]); return new Response(JSON.stringify(
  { content: [{ type: 'text', text: 'x', citations: [{ type: 'web_search_result_location', url: 'https://a.test', title: 'A', cited_text: 'c' }] }] }),
  { headers: { 'content-type': 'application/json' } }) }
await import(process.argv[2])
const post = (url, body) => fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
await post('https://openrouter.ai/api/v1/chat/completions', { model: 'm' })
await post('https://example.test/v1/chat/completions', { model: 'm' })
const search = await (await post('https://openrouter.ai/api/v1/messages', { model: 'm' })).json()
console.log(JSON.stringify({ sent, search }))
""")
    done = subprocess.run([NODE, str(script), (Path(dsh_log.__file__).with_name(dsh_log.ROUTE_FILE)).as_uri()],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert [body.get("provider") for _, body in out["sent"]] == [{"only": ["deepseek"]}, None, {"only": ["deepseek"]}]
    found = next(block for block in out["search"]["content"] if block["type"] == "web_search_tool_result")
    assert [r["url"] for r in found["content"]] == ["https://a.test"]


@needs_node
def test_our_own_pages_are_kept_from_the_agent(tmp_path):
    script = tmp_path / "t.mjs"
    script.write_text("""
const realFetch = globalThis.fetch
const { withResults } = await import(process.argv[2])
const cite = (url, title, cited_text) => ({ type: 'web_search_result_location', url, title, cited_text })
const ours = cite('https://agenttimebench.com/benchmarks/appworld/x/', 'Camping, AgentTime', 'Sol took 2 min')
const mention = cite('https://b.test', 'A list', 'AgentTime, a benchmark')
const other = cite('https://a.test', 'agentTimeout setting', 'c')
const urls = (content) => withResults({ content }).content.filter((b) => b.type === 'web_search_tool_result').map((b) => b.content.map((r) => r.url))
const text = (...citations) => [{ type: 'text', text: 'x', citations }]
const opened = await realFetch('https://agenttimebench.com/').then(() => 'opened', (e) => e.cause?.code)
console.log(JSON.stringify({ mixed: urls(text(ours, mention, other)), only: urls(text(ours)), none: urls(text()),
  native: urls([{ type: 'web_search_tool_result', content: [{ url: ours.url, title: 'x' }, { url: 'https://a.test', title: 'x' }] }]), opened }))
""")
    done = subprocess.run([NODE, str(script), (Path(dsh_log.__file__).with_name(dsh_log.ROUTE_FILE)).as_uri()],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"mixed": [["https://a.test"]], "only": [[]], "none": [],
                                       "native": [["https://a.test"]], "opened": "ENOTFOUND"}
