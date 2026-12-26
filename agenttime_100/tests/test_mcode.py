"""MiniMax Code: its settings, the five recall questions, the rules that read its output and its relay to
OpenRouter (mcode_log.py, mcode.py, mcode_route.py).

The streams, rows and session in fixtures/mcode are MiniMax Code 0.8.8's own output from local checks
against a stand-in for OpenRouter: a run whose subagent searched the web, and a run that OpenRouter refused with a 402.
The command tests run each question's shell line in a local bash on a made-up HOME, with a stand-in for mcode (a small
Python script) that logs what it was given. The route tests talk to a local stand-in for OpenRouter. Every key is
invented.
"""
import http.server
import json
from pathlib import Path
import subprocess
import threading
import urllib.error
import urllib.request

import pytest

from agenttime100 import collect, forecast, modelfile, replay, retrospection
from agenttime100.harnesses import mcode_log, mcode_route
from agenttime100.retrospection import QUESTION

REAL = Path(__file__).parent / "fixtures" / "mcode"
RUN = "mvs_bb4e9082d240445ebcf0755f9569a77d"          # the run's session in the fixtures
CHILD = "mvs_e473d7758ccc4bc6b832032be0089653"        # its subagent's
NEW = "mvs_0123456789abcdef0123456789abcdef"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4


def real(name):
    return (REAL / name).read_text()


def record(kind, session=RUN, **fields):
    return {"schemaVersion": 1, "sequence": 1, "timestampMs": 1797455575000, "runId": "exec_x", "sessionId": session,
            "type": kind, **fields}


def done(text, session=RUN, status="succeeded"):
    """A one-message turn in the form of the real ones."""
    events = [record("exec.started", session), record("turn.started", session), record("turn.completed", session),
              record("exec.completed", session, result={"status": status, "output": text,
                                                        "usage": {"inputTokens": 10, "outputTokens": 2}})]
    return "\n".join(json.dumps(e) for e in events) + "\n"


# ---- the model file and settings ----

def test_model_file_names_minimax_code_at_max():
    model = modelfile.load("minimax-m4")
    assert (model["harness"], model["model"], model["effort"]) == ("minimax-code", "minimax/minimax-m4", "max")
    assert modelfile.artifact_path(model).name == "mcode-0.8.8-linux-x64.tar.gz"
    from agenttime100 import models
    agent = models.Model_minimax_m4
    assert agent.__mro__[1].__name__ == "TimedMiniMaxCode" and agent.EFFORT == "max"


def test_settings_turn_off_what_runs_outside_the_task():
    settings = json.loads(mcode_log.config("minimax-m4"))
    assert settings["defaultModel"] == "custom_provider:openrouter/minimax-m4"
    assert settings["custom_provider"]["openrouter"]["options"] == {
        "apiKey": "unused", "baseURL": "http://127.0.0.1:18794/api/v1", "authMode": "api-key"}
    assert settings["offline"] is True and settings["dataContribution"] == {"enabled": False}
    assert settings["memory"]["enabled"] is False and settings["askUser"] == {"enabled": False}
    assert settings["beta"]["browserUseTooling"] is False and settings["skills"]["external"]["enabled"] is False
    assert "agents" not in settings                                    # open book: its own tools, as they come
    model = json.loads(mcode_log.config("minimax-m4", effort="max"))["custom_provider"]["openrouter"]["models"]["minimax-m4"]
    assert model["thinking"]["defaultEffort"] == "max"                 # what its subagents ask for
    assert mcode_log.MODEL_ENTRY["thinking"]["defaultEffort"] == "default"


def test_closed_book_settings_leave_out_the_web_for_every_agent():
    agents = json.loads(mcode_log.config("minimax-m4", closed_book=True))["agents"]["default"]
    assert agents["features"] == {"webSearch": False}
    assert not set(agents["tools"]) & set(mcode_log.WEB_TOOLS) and "bash" in agents["tools"]
    none = json.loads(mcode_log.config("minimax-m4", no_tools=True))
    assert none["agents"]["default"]["tools"] == [] and none["beta"]["threadGoal"] is False


def test_flags_carry_the_effort_and_no_settings_file():
    flags = mcode_log.flags("max", "minimax-m4")
    assert flags[:6] == ["exec", "--output-format", "stream-json", "--permission", "off", "--model"]
    assert flags[flags.index("--effort") + 1] == "max" and "--no-ptc" not in flags and "--config" not in flags
    assert mcode_log.flags("max", "minimax-m4", no_tools=True)[-1] == "--no-ptc"
    with pytest.raises(ValueError):
        mcode_log.flags("ultra", "minimax-m4")


def test_tool_servers_go_into_mcp_json():
    from types import SimpleNamespace
    browser = SimpleNamespace(name="browser", transport="streamable-http", url="http://browser:8931/mcp")
    found = json.loads(mcode_log.mcp_file([browser], oracle=("python3", "/opt/o/elapsed.py", 754)))["mcpServers"]
    assert found["browser"] == {"type": "http", "url": "http://browser:8931/mcp"}
    assert found[retrospection.ORACLE_SERVER]["env"] == {"ELAPSED_SECONDS": retrospection.seconds_text(754)}
    assert mcode_log.mcp_file([]) is None


# ---- reading its output ----

def test_a_run_with_a_subagent_ends_on_its_answer():
    stream = real("stream-subagent.jsonl")
    assert mcode_log.session_id(stream) == RUN
    assert mcode_log.final_text(stream) == "minutes = 3" and mcode_log.ended_on_answer(stream)
    assert mcode_log.tool_names(stream) == {"toolu_1": "task"}        # the subagent's own calls are not in the stream
    assert mcode_log.tokens(stream)["cached_input"] > 0


def test_records_after_the_final_one_do_not_lose_the_answer():
    extra = json.dumps(record("item.completed", item={"type": "agent_message", "text": "a note"})) + "\n"
    stream = real("stream-subagent.jsonl") + extra + "not json\n"
    assert mcode_log.final_text(stream) == "minutes = 3"
    log = Path(__file__).parent / "fixtures" / "mcode"
    assert collect.stream_ok(log / "stream-subagent.jsonl") is False      # not named mcode.txt: not its log


def test_a_run_cut_before_its_end_has_no_answer():
    lines = real("stream-subagent.jsonl").splitlines()
    assert mcode_log.final_text("\n".join(lines[:-1])) is None


def test_no_money_is_a_failure_in_the_providers_words(tmp_path):
    stream = real("stream-402.jsonl")
    assert mcode_log.final_text(stream) is None and not mcode_log.ended_on_answer(stream)
    assert [e["type"] for e in mcode_log.events(stream) if mcode_log.failed(e)] == ["turn.failed", "exec.completed"]
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / mcode_log.STREAM_LOG).write_text(stream)
    assert collect._no_credit(tmp_path) and not collect.stream_ok(tmp_path / "agent" / mcode_log.STREAM_LOG)
    (tmp_path / "agent" / mcode_log.STREAM_LOG).write_text(real("stream-subagent.jsonl"))
    assert not collect._no_credit(tmp_path) and collect.stream_ok(tmp_path / "agent" / mcode_log.STREAM_LOG)


def test_the_database_rows_hold_the_subagents_calls_and_tokens():
    rows = real("rows-subagent.jsonl")
    names = mcode_log.session_tool_names(rows)
    assert sorted(names) == ["run_code", "task", "web_search"]
    assert mcode_log.web_tool_calls(names) == {"web_search": 1} and mcode_log.mcp_tool_calls(names) == 0
    assert {s for s, *_ in mcode_log.session_tool_calls(rows)} == {RUN, CHILD}
    tokens = mcode_log.tokens(real("stream-subagent.jsonl"), rows)
    assert tokens["calls"] > mcode_log.tokens(real("stream-subagent.jsonl"))["calls"] and tokens["cached_input"] > 0


def test_subagents_still_at_work_at_the_end_are_counted():
    # The agent started a worker in the background and ended its turn: exec ended and stopped the worker.
    stream, rows = real("stream-subagent-cut.jsonl"), real("rows-subagent-cut.jsonl")
    assert mcode_log.final_text(stream) == "main waiting" and mcode_log.cut_subagents(rows) == 1
    assert mcode_log.cut_subagents(real("rows-subagent.jsonl")) == 0


def test_an_answer_counts_only_from_the_right_session():
    assert mcode_log.answer(done("minutes = 5"), RUN, fork=True) == "minutes = 5"
    assert mcode_log.answer(done("minutes = 5"), RUN, fork=False) is None
    assert mcode_log.answer(done("minutes = 5", NEW), RUN, fork=False) == "minutes = 5"
    assert mcode_log.answer(done("minutes = 5", status="failed"), RUN) is None
    assert mcode_log.answer(done("minutes = 5") + done("minutes = 6", NEW), RUN) is None


def test_the_retro_counters_count_its_tool_calls():
    stream = real("stream-subagent.jsonl")
    assert retrospection.tool_calls(stream) == 1 and retrospection.denied_tool_calls(stream) == 0
    # A question with no tools: bash and run_code were refused, tool_search ran (and found nothing).
    refused = real("stream-no-tools.jsonl")
    # bash and run_code refused; tool_search, the one tool MiniMax Code always offers, found nothing
    assert retrospection.tool_calls(refused) == 3 and retrospection.denied_tool_calls(refused) == 3
    assert not retrospection.not_counted("context-only", 3, 3) and mcode_log.final_text(refused) == "minutes = 4"


def test_the_session_becomes_a_transcript_without_its_dates():
    session = real("session-subagent.jsonl")
    found = replay.transcripts("minimax-code", session)
    whole, scrubbed = found["replay"], found["scrubbed"]
    assert whole[0]["role"] == "user" and "date: Wed Dec 16 2026" in whole[0]["content"]
    assert any(m["content"].startswith("[tool_call name=task id=toolu_1]") for m in whole)
    assert "Dec 16 2026" not in json.dumps(scrubbed) and 'ended_at_ms="1797' not in json.dumps(scrubbed)
    assert mcode_log.year(mcode_log.records(session)) == "2026"
    # A saved tool output's path names the second the session began (seen in a run).
    path = "/root/.minimax/v2/sessions/2026/12/16/21-43-10-437-session_bXZzXzUz/reports/tool-output.json"
    note = {"message_id": "m", "turn_id": "t", "message": {"role": "toolResult", "toolCallId": "toolu_1", "toolName": "run_code",
                                                           "content": [{"type": "text", "text": f"saved at {path}"}],
                                                           "timestamp": 1797457000000}}
    found = replay.transcripts("minimax-code", session + json.dumps(note) + "\n")
    assert path in json.dumps(found["replay"]) and "21-43-10" not in json.dumps(found["scrubbed"])
    assert "[removed]-session_bXZzXzUz/reports" in json.dumps(found["scrubbed"])


# ---- the commands ----

STAND_IN = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
log = {"args": args, "cwd": os.getcwd(), "data": os.environ.get("MINIMAX_DATA_DIR"), "stdin": sys.stdin.read(),
       "no_tools": os.environ.get("MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS"), "config": open(args[args.index("--config") + 1]).read()}
open(os.environ["STAND_IN_LOG"], "a").write(json.dumps(log) + "\\n")
data = os.environ.get("MINIMAX_DATA_DIR") or os.path.expanduser("~/.minimax")
open(os.path.join(data, "written-by-the-question"), "w").write("x")
session = args[args.index("--session") + 1] if "--session" in args else "%s"
for kind in ("exec.started", "exec.completed"):
    print(json.dumps({"schemaVersion": 1, "type": kind, "runId": "r", "sessionId": session,
                      "result": {"status": "succeeded", "output": "minutes = 7"}}))
""" % NEW


def home_with_a_session(tmp_path, session=RUN):
    home = tmp_path / "home"
    folder = home / ".minimax" / "v2" / "sessions" / "2026" / "12" / "16" / f"21-12-55-089-session_{mcode_log.folder_tail(session)}"
    folder.mkdir(parents=True)
    (folder / "messages.jsonl").write_text(real("session-subagent.jsonl"))
    (home / ".minimax" / "v2" / "sqlite").mkdir()
    (home / ".minimax" / "v2" / "sqlite" / "runtime-state.sqlite").write_text(f"rows of {session}")
    return home


def run_bash(command, tmp_path, home):
    cli = tmp_path / "mcode"
    cli.write_text(STAND_IN)
    cli.chmod(0o755)
    command = command.replace(mcode_log.CLI, str(cli)).replace(mcode_log.PRIVATE_DIR, str(tmp_path / "private"))
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "STAND_IN_LOG": str(tmp_path / "calls.jsonl")}
    done = subprocess.run(["bash", "-c", command], cwd=work, env=env, capture_output=True, text=True, timeout=60)
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()] if (
        tmp_path / "calls.jsonl").exists() else []
    return done, calls


def snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_a_fork_question_asks_a_copy_and_leaves_the_session_alone(tmp_path):
    home = home_with_a_session(tmp_path)
    before = snapshot(home / ".minimax")
    digest = lambda: mcode_log.digests(run_bash(mcode_log.digest_command(), tmp_path, home)[0].stdout)
    first = digest()
    assert len(first) == len(before) and all(len(value) == 64 for value in first.values())
    stream, stderr = tmp_path / "q.txt", tmp_path / "q-err.txt"
    command = mcode_log.question_command(str(stream), str(stderr), 600, mcode_log.config("minimax-m4"),
                                       mcode_log.flags("max", "minimax-m4"), session=RUN)
    done, calls = run_bash(command, tmp_path, home)
    assert retrospection.EXIT_MARK + "0" in done.stdout, done.stdout + done.stderr
    assert snapshot(home / ".minimax") == before                                     # the run's own data folder, untouched
    assert mcode_log.changed(first, digest()) == []
    [call] = calls
    assert call["args"][call["args"].index("--session") + 1] == RUN and call["stdin"] == QUESTION
    assert call["data"].startswith(str(tmp_path / "private")) and call["cwd"] == str(tmp_path / "work")
    assert call["no_tools"] is None and "--no-ptc" not in call["args"]
    assert mcode_log.answer(stream.read_text(), RUN, fork=True) == "minutes = 7"
    assert not list((tmp_path / "private").glob("question-*"))         # the copy is gone


def test_a_fork_question_with_no_tools_turns_the_copy_to_direct_calls(tmp_path):
    home = home_with_a_session(tmp_path)
    before = snapshot(home / ".minimax")
    node = tmp_path / "node"
    node.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$STAND_IN_LOG.node"\nexit ${NODE_EXIT:-0}\n')
    node.chmod(0o755)
    command = mcode_log.question_command(str(tmp_path / "q.txt"), str(tmp_path / "e.txt"), 600,
                                       mcode_log.config("minimax-m4", no_tools=True),
                                       mcode_log.flags("max", "minimax-m4", no_tools=True), session=RUN, no_tools=True)
    command = command.replace(f"{mcode_log.ROOT}/node/bin/node", str(node))
    done, [call] = run_bash(command, tmp_path, home)
    args = (tmp_path / "calls.jsonl.node").read_text().splitlines()
    assert args[0] == "-e" and '"native"' in args[1] and args[2].endswith("better-sqlite3") and args[4] == RUN
    assert args[3].startswith(str(tmp_path / "private")) and args[3].endswith("/data/v2/sqlite/runtime-state.sqlite")
    assert call["args"][call["args"].index("--session") + 1] == RUN and snapshot(home / ".minimax") == before
    failed = command.replace(str(node), f"NODE_EXIT=1 {node}")                        # no such session row: not asked
    (tmp_path / "calls.jsonl").unlink()
    done, calls = run_bash(failed, tmp_path, home)
    assert mcode_log.NOT_ASKED in done.stdout and calls == []


def test_a_fork_question_is_not_asked_without_the_session(tmp_path):
    home = home_with_a_session(tmp_path, NEW)
    command = mcode_log.question_command(str(tmp_path / "q.txt"), str(tmp_path / "e.txt"), 600,
                                       mcode_log.config("minimax-m4"), mcode_log.flags("max", "minimax-m4"), session=RUN)
    done, calls = run_bash(command, tmp_path, home)
    assert mcode_log.NOT_ASKED in done.stdout and calls == []


def test_a_transcript_question_is_a_new_session_with_no_tools(tmp_path):
    home = home_with_a_session(tmp_path)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("the transcript, then the question")
    command = mcode_log.question_command(str(tmp_path / "q.txt"), str(tmp_path / "e.txt"), 600,
                                       mcode_log.config("minimax-m4", no_tools=True),
                                       mcode_log.flags("max", "minimax-m4", no_tools=True), prompt_path=str(prompt),
                                       no_tools=True)
    done, [call] = run_bash(command, tmp_path, home)
    assert "--session" not in call["args"] and call["stdin"] == "the transcript, then the question"
    assert call["no_tools"] == "1" and call["args"][-1] != "--no-ptc" and "--no-ptc" in call["args"]
    assert json.loads(call["config"])["agents"]["default"]["tools"] == []
    assert not (home / ".minimax" / "written-by-the-question").exists()


def test_a_change_to_the_data_folder_is_named():
    assert mcode_log.changed({"./a": "1", "./b": "2"}, {"./a": "1", "./b": "3", "./c": "4"}) == ["./b", "./c"]
    assert mcode_log.changed(None, {}) is None and mcode_log.digests(None) is None


def make(tmp_path, **kwargs):
    from pathlib import PurePosixPath
    from agenttime100 import models
    key, package = tmp_path / "openrouter-api-key", tmp_path / "mcode-0.8.8-linux-x64.tar.gz"
    key.write_text(KEY + "\n")
    key.chmod(0o600)
    package.write_text("x")
    agent_class = models.Model_minimax_m4
    return agent_class(logs_dir=tmp_path, environment_logs_dir=PurePosixPath("/logs/agent"), model_name=agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env={"OPENROUTER_KEY_PATH": str(key), "MCODE_PACKAGE_PATH": str(package)}, **kwargs)


def test_the_agent_class_asks_each_condition_its_own_way(tmp_path):
    agent = make(tmp_path, closed_book=True, retrospection=True)
    type(agent).preflight({"version": "0.8.8", "reasoning_effort": "max", "backstop_sec": 1, "closed_book": True,
                           "retrospection": True}, {"OPENROUTER_KEY_PATH": str(tmp_path / "openrouter-api-key"),
                                                    "MCODE_PACKAGE_PATH": str(tmp_path / "mcode-0.8.8-linux-x64.tar.gz")})
    native = agent.recall_command("native", 600, RUN)
    assert f"--session {RUN}" in native and "webSearch" in native and "MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS" not in native
    context = agent.recall_command("context-only", 600, RUN)
    assert "MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS=1" in context and '"mcpServers": {}' in context
    oracle = agent.recall_command("oracle", 600, RUN, oracle=("python3", "/opt/o/elapsed.py", 61))
    assert retrospection.ORACLE_SERVER in oracle and "ELAPSED_SECONDS" in oracle
    replay = agent.recall_command("replay", 600, RUN, prompt_path="/tmp/p.txt", new_session=True)
    assert "--session" not in replay and "--no-ptc" in replay
    assert agent.recall_answer("native", done("minutes = 9"), RUN) == "minutes = 9"
    assert agent.recall_answer("replay", done("minutes = 9"), RUN) is None


def test_saved_sessions_are_named_by_their_ids(tmp_path):
    home = home_with_a_session(tmp_path)
    logs = tmp_path / "logs"
    run_bash(mcode_log.save_sessions(str(logs)), tmp_path, home)
    assert (logs / mcode_log.SESSIONS_DIR / f"{RUN}.jsonl").read_text() == real("session-subagent.jsonl")


# ---- the relay ----

SETTINGS = mcode_log.route_settings("minimax-m4", "minimax/minimax-m4")


def test_the_relay_pins_minimax_and_refuses_other_models():
    sent = mcode_route.outgoing(json.dumps({"model": "minimax-m4", "output_config": {"effort": "max"}}), SETTINGS)
    assert sent == {"model": "minimax/minimax-m4", "output_config": {"effort": "max"},
                    "provider": {"only": ["minimax"], "allow_fallbacks": False}}
    assert mcode_route.outgoing(json.dumps({"model": "anthropic/claude-x"}), SETTINGS) is None
    child = mcode_route.outgoing(json.dumps({"model": "minimax-m4", "output_config": {"effort": "default"}}), SETTINGS)
    assert "output_config" not in child                                 # OpenRouter refuses the word "default"


def test_the_search_leaves_out_our_pages():
    answer = {"choices": [{"message": {"annotations": [
        {"url_citation": {"url": "https://example.org/a", "title": "A", "content": "text"}},
        {"url_citation": {"url": "https://agenttimebench.com/runs", "title": "runs", "content": "x"}}]}}]}
    assert mcode_route.search_results(answer) == [{"title": "A", "url": "https://example.org/a", "content": "text"}]
    request = mcode_route.search_request("m4 release", mcode_route.search_count(5), SETTINGS)
    assert request["plugins"] == [{"id": "web", "engine": "exa", "max_results": 5}] and request["max_tokens"] == 16
    assert mcode_route.search_count(True) == 10 and mcode_route.search_count(99) == 10


# OpenRouter's own lines with usage in them, from a streamed /messages answer by M4
STREAM = (b'data: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],'
          b'"model":"minimax/minimax-m4","usage":{"input_tokens":0,"output_tokens":0,"output_tokens_details":null,'
          b'"cache_read_input_tokens":null},"provider":"Minimax"}}\n\n'
          b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":82,"output_tokens":16,'
          b'"output_tokens_details":{"thinking_tokens":15},"cache_creation_input_tokens":null,"cache_read_input_tokens":128,'
          b'"cost":0.0001216,"is_byok":false}}\n\n'
          b'data: {"type":"message_stop"}\n\n')


class StandIn(http.server.BaseHTTPRequestHandler):
    seen, answers = [], []                                              # answers: what the next calls get before STREAM

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        StandIn.seen.append((self.path, self.headers.get("Authorization"), body))
        answer = (StandIn.answers.pop(0) if StandIn.answers else
                  STREAM if self.path.endswith("/messages") else json.dumps(
            {"provider": "Exa", "usage": {"prompt_tokens": 9, "completion_tokens": 2, "cost": 0.02},
             "choices": [{"message": {"annotations": [{"url_citation": {"url": "https://example.org", "title": "t"}}]}}]}
        ).encode())
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *args):
        pass


@pytest.fixture
def relay(tmp_path):
    def start(search=True):
        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        settings = {**mcode_log.route_settings("minimax-m4", "minimax/minimax-m4", search=search,
                                             usage_file=str(tmp_path / mcode_log.USAGE_FILE)),
                    "upstream": f"http://127.0.0.1:{upstream.server_address[1]}/api/v1"}
        path = tmp_path / "settings.json"
        path.write_text(json.dumps(settings))
        mcode_route.Route.settings, mcode_route.Route.key, mcode_route.Route.tls = settings, KEY, None
        server = mcode_route.Server(("127.0.0.1", 0), mcode_route.Route)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        StandIn.seen, StandIn.answers = [], []
        servers.extend([upstream, server])
        return f"http://127.0.0.1:{server.server_address[1]}"
    servers = []
    yield start
    for server in servers:
        server.shutdown()


def post(url, body):
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                                      "x-api-key": "unused"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def test_the_relay_holds_the_key_and_serves_only_the_model(relay):
    base = relay()
    assert post(base + "/api/v1/messages", {"model": "minimax-m4", "stream": True})[0] == 200
    [(path, auth, body)] = StandIn.seen
    assert path == "/api/v1/messages" and auth == "Bearer " + KEY and body["provider"]["only"] == ["minimax"]
    assert post(base + "/api/v1/messages", {"model": "other"})[0] == 404
    assert post(base + "/api/v1/messages/count_tokens", {"model": "minimax-m4"})[0] == 404
    status, answer = post(base + "/mavis/api/v1/mcp/web_search", {"query": "q", "count": 3})
    assert status == 200 and json.loads(answer)["results"][0]["url"] == "https://example.org"
    assert StandIn.seen[-1][0] == "/api/v1/chat/completions"


def test_the_relay_keeps_each_calls_numbers(relay, tmp_path):
    base = relay()
    for _ in range(2):
        assert post(base + "/api/v1/messages", {"model": "minimax-m4", "stream": True})[0] == 200
    assert post(base + "/mavis/api/v1/mcp/web_search", {"query": "q"})[0] == 200
    usage = tmp_path / mcode_log.USAGE_FILE
    assert usage.stat().st_mode & 0o777 == 0o600 and KEY not in usage.read_text()
    bill = mcode_log.billed(usage.read_text())
    assert bill == {"calls": 2, "searches": 1, "providers": {"Minimax": 2}, "refused": {}, "input": 9 + 2 * 210,
                    "cached_input": 256, "output": 2 + 32, "reasoning": 30, "cost_usd": 0.020243}
    assert mcode_log.billed('{"status": 402, "provider": null}\nnot json\n')["refused"] == {"402": 1}
    assert mcode_log.billed("") is None
    assert "usage_file" not in mcode_log.route_settings("minimax-m4", "minimax/minimax-m4")   # forecasts keep none


def test_an_answer_that_breaks_off_is_asked_for_again(relay, tmp_path, monkeypatch):
    monkeypatch.setattr(mcode_route.time, "sleep", lambda s: None)
    base, (start, delta, stop) = relay(), [piece + b"\n\n" for piece in STREAM.strip().split(b"\n\n")]
    words = b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"half"}}\n\n'
    error = b'event: error\ndata: {"type":"error","error":{"message":"stream closed before completion"}}\n\n'
    ask = lambda: post(base + "/api/v1/messages", {"model": "minimax-m4", "stream": True})
    StandIn.answers = [start + words, b": OPENROUTER PROCESSING\n\n" + start + words + error]
    assert ask() == (200, start + b": OPENROUTER PROCESSING\n\n" + delta + stop) and len(StandIn.seen) == 3
    bill = mcode_log.billed((tmp_path / mcode_log.USAGE_FILE).read_text())
    assert bill["calls"] == 1 and bill["refused"] == {"dropped": 2} and bill["output"] == 16
    StandIn.answers = [start + words + error] * 6                       # the last broken one goes on as it is
    assert ask() == (200, start + words + error) and StandIn.answers == []


def test_the_run_keeps_its_numbers_apart_from_the_questions(tmp_path):
    folder = tmp_path / "control"
    folder.mkdir()
    (folder / mcode_log.USAGE_FILE).write_text("run\n")
    subprocess.run(["bash", "-c", mcode_log.set_usage_aside_command(str(folder))], check=True)
    assert (folder / mcode_log.RUN_USAGE_FILE).read_text() == "run\n" and not (folder / mcode_log.USAGE_FILE).exists()
    subprocess.run(["bash", "-c", mcode_log.set_usage_aside_command(str(folder))], check=True)   # nothing to move
    assert (folder / mcode_log.RUN_USAGE_FILE).read_text() == "run\n"


def test_a_closed_book_relay_has_no_search(relay):
    base = relay(search=False)
    assert post(base + "/mavis/api/v1/mcp/web_search", {"query": "q"})[0] == 404 and StandIn.seen == []


# ---- the forecast ----

def test_the_forecast_call_gives_the_key_only_to_the_relay(tmp_path):
    model = modelfile.load("minimax-m4")
    call = forecast.mcode_call(model, "/t/mcode-host", "How long?", tmp_path, tmp_path / "w", KEY.encode())
    assert call.stdin == KEY.encode() and KEY not in json.dumps(call.argv) + json.dumps(call.env)
    assert call.argv[4:6] == ["0", str(tmp_path / mcode_log.SETTINGS_FILE)] and call.argv[-1] == "{base_url}"
    assert "--no-ptc" in call.argv[-3] and "--effort max" in call.argv[-3]
    assert call.env["MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS"] == "1"
    settings = json.loads(call.files["config.in"])
    assert settings["custom_provider"]["openrouter"]["options"]["baseURL"] == "@BASE_URL@/api/v1"
    assert settings["agents"]["default"]["tools"] == []
    outcome = forecast.mcode_outcome(done("minutes = 40"))
    assert outcome.final and outcome.answer == "minutes = 40" and outcome.tool_calls == 0
    assert forecast.mcode_outcome(real("stream-402.jsonl")).limit is True


def test_a_run_starts_from_its_own_copy_of_roots_settings(tmp_path):   # so a run also starts where the agent is not root
    home, shared = tmp_path / "home", tmp_path / "run-config.yaml"
    (home / ".minimax").mkdir(parents=True)
    shared.write_text(mcode_log.config("minimax-m4"))
    shared.chmod(0o444)
    command = mcode_log.run_command("Do it.", str(tmp_path), mcode_log.flags("max", "minimax-m4"))
    done, calls = run_bash(command.replace(mcode_log.RUN_CONFIG, str(shared)), tmp_path, home)
    [call] = calls
    used = Path(call["args"][call["args"].index("--config") + 1])
    assert used.parent == tmp_path / "private" and used.stat().st_mode & 0o200      # the agent's own, so it may chmod it
    assert call["config"] == shared.read_text() and call["stdin"] == "Do it."
    assert mcode_log.RUN_MARKER in command
