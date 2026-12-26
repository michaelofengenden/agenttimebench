"""Mistral Vibe: its settings, the five recall questions, the rules that read its output and its relay to
OpenRouter (vibe_log.py, vibe.py, vibe_files.py, vibe_route.py).

The streams, sessions and store in fixtures/vibe are Mistral Vibe 3.2.9's own output from live checks on Mistral 5 Flash
in throwaway containers: a closed-book run with two subagents, a turn that was offered no tool and called
two, a run whose subagent was still at work at its end, a run with two tool servers, and a resumed turn that the relay
refused. The command tests run each shell line in a local bash on a made-up HOME, with a stand-in for Vibe (a small
Python script) that logs what it was given. The route tests talk to a local stand-in for OpenRouter. Every key is
invented.
"""
import gzip
import http.server
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import tomllib
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from agenttime100 import collect, forecast, modelfile, replay, retrospection
from agenttime100.harnesses import vibe_files, vibe_log, vibe_route
from agenttime100.retrospection import QUESTION

REAL = Path(__file__).parent / "fixtures" / "vibe"
RUN = "05b3be3c-7f2b-df0b-06e9-ebf6a89552aa"          # the run's session in stream-subagents and session-subagents
NEW = "01234567-89ab-cdef-0123-456789abcdef"
KEY = "sk-or-v1-" + "0123456789abcdef" * 4
MODEL = "mistral-5-flash"


def real(name):
    return (REAL / name).read_text()


def entry(kind, session=RUN, **fields):
    return {"id": "x", "sessionId": session, "turnId": "t", "createdAt": 1798234923000, "updatedAt": 1798234925000,
            "generationStatus": "completed", "type": kind, **fields}


def say(text, session=RUN):
    return entry("message", session, role="assistant", content=[{"type": "text", "text": text}], outcome=None)


def call(name, session=RUN, **given):
    return entry("effect", session, title=name, toolCallId=f"c-{name}", detail={"toolName": name, "input": given})


def end(code=0, outcome="finished", **export):
    return {"type": "vibe.end", "exit": code, "export": {"outcome": outcome, "ended_at": "2026-12-25T21:42:06.500000Z", **export}}


def lines(*events):
    return "".join(json.dumps(event) + "\n" for event in events)


def done(text, session=RUN):
    """A one-message turn in the form of the real ones."""
    return lines(entry("reasoning", session, text="hm"), say(text, session), end())


# ---- the model file and settings ----

def test_model_file_names_mistral_vibe_at_max():
    model = modelfile.load(MODEL)
    assert (model["harness"], model["model"], model["effort"]) == ("mistral-vibe", "mistralai/mistral-5-flash", "max")
    assert model["label"] == "Mistral 5 Flash (max)"
    assert modelfile.artifact_path(model).name == "vibe-3.2.9-linux-x64.tar.gz"
    from agenttime100 import models
    agent = models.Model_mistral_5_flash
    assert agent.__mro__[1].__name__ == "TimedMistralVibe" and agent.EFFORT == "max"


def test_settings_turn_off_what_runs_outside_the_task():
    settings = tomllib.loads(vibe_log.config(MODEL, "max"))
    for name in ("enable_telemetry", "enable_update_checks", "enable_model_catalog", "enable_connectors"):
        assert settings[name] is False
    [provider], [model] = settings["providers"], settings["models"]
    assert provider["api_base"] == settings["vibe_base_url"] + "/v1" == vibe_log.BASE_URL + "/v1"
    assert provider["backend"] == "mistral" and provider["preserve_api_base"] and KEY not in str(settings)
    assert model["thinking"] == "max" and settings["disabled_tools"] == []
    assert settings["tools"] == {"web_search": {"permission": "always"}, "web_fetch": {"permission": "always"}}
    for limit in ("max_turns", "max_price", "max_tokens", "enable_subagents", "auto_compact_threshold"):    # none of ours
        assert limit not in vibe_log.config(MODEL, "max")
    with pytest.raises(ValueError):
        vibe_log.config(MODEL, "xhigh")


def test_closed_book_settings_leave_out_the_web_and_no_tools_leaves_out_all():
    closed = tomllib.loads(vibe_log.config(MODEL, "max", closed_book=True))
    assert closed["disabled_tools"] == ["web_search", "web_fetch"] and "tools" not in closed
    nothing = tomllib.loads(vibe_log.config(MODEL, "max", no_tools=True))
    assert nothing["disabled_tools"] == ["*"] and nothing["providers"][0]["api_base"].endswith("/no-tools/v1")
    assert "--auto-approve" in vibe_log.flags() and "--auto-approve" not in vibe_log.flags(no_tools=True)
    with pytest.raises(ValueError):
        vibe_log.config(MODEL, "max", no_tools=True, oracle=("python3", "/o.py", 60))


def test_tool_servers_go_into_the_settings():
    servers = [SimpleNamespace(name="words", transport="stdio", command="python3", args=["/s.py", "a b"], url=None),
               SimpleNamespace(name="vending", transport="streamable-http", command=None, args=[], url="http://sim:8000/mcp")]
    found = tomllib.loads(vibe_log.config(MODEL, "max", servers=servers, oracle=("python3", "/o/elapsed.py", 61)))["mcp_servers"]
    assert found[0] == {"name": "words", "transport": "stdio", "command": ["python3", "/s.py", "a b"], "startup_timeout_sec": 60}
    assert found[1] == {"name": "vending", "transport": "streamable-http", "url": "http://sim:8000/mcp", "startup_timeout_sec": 60}
    assert found[2]["name"] == retrospection.ORACLE_SERVER and found[2]["env"]["ELAPSED_SECONDS"].startswith("61")
    with pytest.raises(ValueError):
        vibe_log.server_entry(SimpleNamespace(name="old", transport="sse", command=None, args=[], url="http://x"))


# ---- reading the stream ----

def test_a_run_with_subagents_ends_on_its_answer():
    stream = real("stream-subagents.jsonl")
    assert vibe_log.session_id(stream) == RUN and vibe_log.ended_on_answer(stream)
    assert vibe_log.final_text(stream).startswith("1. Epoch subagent")
    names = list(vibe_log.tool_names(stream).values())
    assert names.count("agents.spawn") == 2 and vibe_log.web_tool_calls(names) == {}
    export = vibe_log.result(stream)["export"]
    tokens = vibe_log.tokens(stream)
    assert len(export["subagents"]) == 2 and tokens["calls"] == export["steps"] + sum(s["steps"] for s in export["subagents"])
    assert tokens["input"] > export["usage"]["input_tokens"] and 0 < tokens["cached_input"] < tokens["input"]
    assert 0 <= vibe_log.after_answer_s(stream) < 5


def test_a_run_cut_before_its_end_has_no_answer():
    whole = real("stream-subagents.jsonl").splitlines(keepends=True)
    assert vibe_log.final_text("".join(whole[:-1])) is None and vibe_log.result("".join(whole[:-1])) is None
    assert not vibe_log.ended_on_answer("".join(whole[:-2] + whole[-1:]))          # it ended, but not on a message
    assert not vibe_log.ended_on_answer(lines(say("done"), call("file_system.bash", command="ls"), end()))
    assert not vibe_log.ended_on_answer(lines(say("half"), end(3, "terminated")))
    assert not vibe_log.ended_on_answer(lines(say("half"), {"type": "vibe.end", "exit": 137, "export": None}))
    assert vibe_log.after_answer_s("") is None and vibe_log.tokens("") is None and vibe_log.session_id("") is None


def test_a_subagent_vibe_waited_for_is_seen_in_the_time_after_the_answer():
    stream = real("stream-waited.jsonl")
    assert vibe_log.ended_on_answer(stream) and vibe_log.final_text(stream) == "started"
    assert vibe_log.after_answer_s(stream) > 45


def test_a_failed_turn_is_a_failure_in_the_providers_words(tmp_path):
    stream = real("stream-failed.jsonl")
    assert vibe_log.failed(vibe_log.result(stream)) and vibe_log.final_text(stream) is None
    agent = tmp_path / "agent"
    agent.mkdir()
    broke = lines(end(2, "infrastructure_failure", error={
        "message": "This request requires more credits, or fewer max_tokens.", "code": "model_billing_denied"}))
    (agent / vibe_log.STREAM_LOG).write_text(broke)
    assert collect._no_credit(tmp_path)
    (agent / vibe_log.STREAM_LOG).write_text(stream)
    assert not collect._no_credit(tmp_path)
    assert forecast.vibe_outcome(broke).limit is True and forecast.vibe_outcome(stream).limit is False


def test_an_answer_counts_only_from_the_right_session():
    assert vibe_log.answer(done("minutes = 5"), RUN, fork=True) == "minutes = 5"
    assert vibe_log.answer(done("minutes = 5"), RUN, fork=False) is None
    assert vibe_log.answer(done("minutes = 5", NEW), RUN, fork=False) == "minutes = 5"
    assert vibe_log.answer(done("minutes = 5") + done("minutes = 6", NEW), RUN) is None
    assert vibe_log.answer(lines(say("minutes = 5"), end(2, "infrastructure_failure")), RUN) is None


def test_the_retro_counters_count_its_tool_calls():
    stream = real("stream-subagents.jsonl")
    assert retrospection.tool_calls(stream) == vibe_log.tool_calls(stream) > 5 and retrospection.denied_tool_calls(stream) == 0
    refused = real("stream-no-tools.jsonl")               # it tried two tools that were not offered; neither ran
    assert retrospection.tool_calls(refused) == 2 and retrospection.denied_tool_calls(refused) == 2
    assert not retrospection.not_counted("context-only", 2, 2) and vibe_log.final_text(refused)


def test_the_tool_servers_and_the_web_are_counted_by_name():
    names = list(vibe_log.tool_names(real("stream-mcp.jsonl")).values())
    assert vibe_log.mcp_tool_calls(names) == 2 and vibe_log.web_tool_calls(names) == {}
    assert vibe_log.web_tool_calls(["vibe.web_search", "vibe.web_fetch", "vibe.web_search", "vibe.todo"]) == {
        "web_search": 2, "web_fetch": 1}
    assert vibe_log.shell_command(call("file_system.bash", command="date")) == "date"
    assert vibe_log.shell_command(call("vibe.todo", command="date")) is None


# ---- the sessions ----

def test_the_store_is_read_into_one_file_for_each_session(tmp_path):
    store, out = tmp_path / "store", tmp_path / "out"
    shutil.copytree(REAL / "store", store)
    assert vibe_files.main(["sessions", str(store), str(out)]) == 0
    [found] = out.glob("*.jsonl")
    assert found.stem == "child-1912acc3edc3e82db6460f6f"
    records = vibe_log.records(found.read_text())
    assert records[0]["type"] == "session" and records[0]["compactions"] == 0 and vibe_log.year(records) == "2026"
    assert "file_system.bash" in vibe_log.session_tool_names(found.read_text())
    assert vibe_files.CLOCK_INPUT not in found.read_text()
    for chunk in store.glob("*/chunks/*.json"):                      # Vibe packs long pieces
        with gzip.open(f"{chunk}.gz", "wt") as packed:
            packed.write(chunk.read_text())
        chunk.unlink()
    assert vibe_files.main(["sessions", str(store), str(tmp_path / "again")]) == 0
    assert (tmp_path / "again" / found.name).read_text() == found.read_text()


def test_the_last_line_is_vibes_own_export(tmp_path):
    export = tmp_path / "export.json"
    export.write_text(json.dumps({"outcome": "finished", "config": {"long": 1}, "steps": 3, "subagents": [{"steps": 2, "x": 1}]}))
    line = vibe_files.end_line("0", str(export))
    assert vibe_log.is_end(line) and "config" not in line["export"] and line["export"]["subagents"][0]["steps"] == 2
    assert vibe_files.end_line("137", str(tmp_path / "none")) == {"type": "vibe.end", "exit": 137, "export": None}


def test_the_session_becomes_a_transcript_without_its_dates():
    found = replay.transcripts("mistral-vibe", real("session-subagents.jsonl"))
    whole, scrubbed = found["replay"], found["scrubbed"]
    assert whole[0]["role"] == "user" and any(m["content"].startswith("[tool_call name=run_typescript id=") for m in whole)
    assert any(m["content"].startswith("[tool_result id=") for m in whole)
    assert "1798234923" in json.dumps(whole) and "1798234923" not in json.dumps(scrubbed)
    replay.prompts("mistral-vibe", real("session-child.jsonl"), QUESTION)


def test_what_was_said_before_a_compaction_stays_in_the_transcript():
    said = lambda role, text: {"role": role, "content": [{"type": "text", "text": text}]}
    kept = vibe_log.api_messages([
        {"type": "session", "id": RUN, "start_time": 1798234923000, "compactions": 1},
        {"type": "earlier", "entry": {**entry("message"), "role": "user", "content": [{"type": "text", "text": "the task"}]}},
        {"type": "earlier", "entry": entry("reasoning", text="hidden")},
        {"type": "earlier", "entry": {**call("file_system.bash", command="ls"), "state": {"outputText": "a.txt"}}},
        {"type": "message", "message": said("user", "a summary"), "source": None},
        {"type": "message", "message": said("assistant", "done"), "source": None}], "[{media}]")
    assert [m["content"] for m in kept] == ["the task", '[tool_call name=file_system.bash id=c-file_system.bash]\n{"command":"ls"}',
                                            "[tool_result id=c-file_system.bash]\na.txt", "a summary", "done"]


# ---- the commands ----

STAND_IN = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
home = os.environ.get("VIBE_HOME") or os.path.expanduser("~/.vibe")
given = lambda name: args[args.index(name) + 1] if name in args else None
log = {"args": args, "cwd": os.getcwd(), "home": home, "prompt": open(given("--prompt-file")).read(),
       "config": open(os.path.join(home, "config.toml")).read(), "key": os.environ.get("MISTRAL_API_KEY")}
open(os.environ["STAND_IN_LOG"], "a").write(json.dumps(log) + "\\n")
open(os.path.join(home, "written-by-vibe"), "w").write("x")
print(json.dumps({"sessionId": given("--resume") or "%s", "type": "message", "role": "assistant", "generationStatus": "completed",
                  "content": [{"type": "text", "text": "minutes = 7"}], "updatedAt": 1798234925000}))
if given("--output-dir"):
    os.makedirs(given("--output-dir"))
    json.dump({"outcome": "finished"}, open(os.path.join(given("--output-dir"), "export.json"), "w"))
sys.exit(int(os.environ.get("STAND_IN_EXIT", "0")))
""" % NEW


def home_with_a_session(tmp_path, session=RUN, killed=False):
    home = tmp_path / "home"
    folder = home / ".vibe" / vibe_log.STORE / session
    shutil.copytree(REAL / "store/child-1912acc3edc3e82db6460f6f", folder)
    [manifest] = folder.glob("generations/*/manifest.json")
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "session_id": session}))
    (folder / "journal").mkdir()
    (folder / "journal/0000000000000033.jsonl").write_text('{"payload": {"method": "turn/start"}}\n' if killed else "")
    return home


def run_bash(command, tmp_path, home, **env):
    cli = tmp_path / "vibe"
    cli.write_text(STAND_IN)
    cli.chmod(0o755)
    command = (command.replace(vibe_log.CLI, str(cli)).replace(vibe_log.PYTHON, f"{sys.executable} -I -B")
               .replace(f"{vibe_log.ROOT}/{vibe_log.FILES}", vibe_files.__file__).replace(vibe_log.PRIVATE_DIR, str(tmp_path / "private")))
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    env = {"HOME": str(home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
           "STAND_IN_LOG": str(tmp_path / "calls.jsonl"), **env}
    ran = subprocess.run(["bash", "-o", "pipefail", "-c", command], cwd=work, env=env, capture_output=True, text=True, timeout=60)
    calls = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()] if (
        tmp_path / "calls.jsonl").exists() else []
    return ran, calls


def snapshot(folder):
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_the_run_logs_vibes_end_and_keeps_its_exit_code(tmp_path):
    (tmp_path / "home").mkdir()
    command = vibe_log.run_command("Do it, 'now'.", str(tmp_path), vibe_log.config(MODEL, "max"))
    ran, [given] = run_bash(command, tmp_path, tmp_path / "home")
    log = (tmp_path / vibe_log.STREAM_LOG).read_text()
    assert ran.returncode == 0 and vibe_log.ended_on_answer(log) and vibe_log.session_id(log) == NEW
    assert given["prompt"] == "Do it, 'now'." and given["key"] == "unused" and "--resume" not in given["args"]
    assert given["config"] == vibe_log.config(MODEL, "max") and vibe_log.RUN_MARKER in command
    assert not (tmp_path / "private/out").exists() and not (tmp_path / "private/prompt.txt").exists()
    ran, _ = run_bash(command, tmp_path, tmp_path / "home", STAND_IN_EXIT="2")
    assert ran.returncode == 2 and vibe_log.failed(vibe_log.result((tmp_path / vibe_log.STREAM_LOG).read_text()))


def test_a_fork_question_asks_a_copy_and_leaves_the_session_alone(tmp_path):
    home = home_with_a_session(tmp_path)
    before = snapshot(home / ".vibe")
    digest = lambda: vibe_log.digests(run_bash(vibe_log.digest_command(), tmp_path, home)[0].stdout)
    first = digest()
    assert len(first) == len(before) and all(len(value) == 64 for value in first.values())
    stream, config = tmp_path / "q.txt", vibe_log.config(MODEL, "max")
    ran, [given] = run_bash(vibe_log.question_command(str(stream), str(tmp_path / "e.txt"), 600, config, session=RUN), tmp_path, home)
    assert retrospection.EXIT_MARK + "0" in ran.stdout, ran.stdout + ran.stderr
    assert snapshot(home / ".vibe") == before and vibe_log.changed(first, digest()) == []
    assert given["args"][given["args"].index("--resume") + 1] == RUN and given["prompt"] == QUESTION
    assert given["home"].startswith(str(tmp_path / "private")) and given["cwd"] == str(tmp_path / "work")
    assert vibe_log.answer(stream.read_text(), RUN, fork=True) == "minutes = 7"
    assert not list((tmp_path / "private").glob("question-*"))         # the copy is gone


def test_a_fork_question_is_not_asked_without_the_session(tmp_path):
    home = home_with_a_session(tmp_path, NEW)
    command = vibe_log.question_command(str(tmp_path / "q.txt"), str(tmp_path / "e.txt"), 600, vibe_log.config(MODEL, "max"), session=RUN)
    ran, calls = run_bash(command, tmp_path, home)
    assert vibe_log.NOT_ASKED in ran.stdout and calls == []


def test_a_transcript_question_is_a_new_session_with_no_tools(tmp_path):
    home = home_with_a_session(tmp_path)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("the transcript, then the question")
    command = vibe_log.question_command(str(tmp_path / "q.txt"), str(tmp_path / "e.txt"), 600,
                                      vibe_log.config(MODEL, "max", no_tools=True), prompt_path=str(prompt), no_tools=True)
    ran, [given] = run_bash(command, tmp_path, home)
    assert "--resume" not in given["args"] and "--auto-approve" not in given["args"]
    assert given["prompt"] == "the transcript, then the question" and "/no-tools/v1" in given["config"]
    assert not (home / ".vibe/written-by-vibe").exists() and given["cwd"].endswith("/work")


def test_saved_sessions_are_named_by_their_ids(tmp_path):
    home, logs = home_with_a_session(tmp_path), tmp_path / "logs"
    logs.mkdir()
    run_bash(vibe_log.save_sessions(str(logs)), tmp_path, home)
    assert vibe_log.session_tool_names((logs / vibe_log.SESSIONS_DIR / f"{RUN}.jsonl").read_text())
    ran, _ = run_bash(vibe_log.find_session(RUN, "MARK "), tmp_path, home)
    assert ran.stdout.strip() == f"MARK {tmp_path}/private/sessions/{RUN}.jsonl"


def make(tmp_path, **kwargs):
    from pathlib import PurePosixPath
    from agenttime100 import models
    key, package = tmp_path / "openrouter-api-key", tmp_path / "vibe-3.2.9-linux-x64.tar.gz"
    key.write_text(KEY + "\n")
    key.chmod(0o600)
    package.write_text("x")
    agent_class = models.Model_mistral_5_flash
    return agent_class(logs_dir=tmp_path, environment_logs_dir=PurePosixPath("/logs/agent"), model_name=agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env={"OPENROUTER_KEY_PATH": str(key), "VIBE_PACKAGE_PATH": str(package)}, **kwargs)


def test_the_agent_class_asks_each_condition_its_own_way(tmp_path):
    agent = make(tmp_path, closed_book=True, retrospection=True)
    type(agent).preflight({"version": "3.2.9", "reasoning_effort": "max", "backstop_sec": 1, "closed_book": True,
                           "retrospection": True}, {"OPENROUTER_KEY_PATH": str(tmp_path / "openrouter-api-key"),
                                                    "VIBE_PACKAGE_PATH": str(tmp_path / "vibe-3.2.9-linux-x64.tar.gz")})
    native = agent.recall_command("native", 600, RUN)
    assert f"--resume {RUN}" in native and '"web_search"' in native and "/no-tools/" not in native
    context = agent.recall_command("context-only", 600, RUN)
    assert f"--resume {RUN}" in context and "/no-tools/v1" in context and "--auto-approve" not in context
    oracle = agent.recall_command("oracle", 600, RUN, oracle=("python3", "/opt/o/elapsed.py", 61))
    assert retrospection.ORACLE_SERVER in oracle and "ELAPSED_SECONDS" in oracle
    replay = agent.recall_command("replay", 600, RUN, prompt_path="/tmp/p.txt", new_session=True)
    assert "--resume" not in replay and "/no-tools/v1" in replay
    assert agent.recall_answer("native", done("minutes = 9"), RUN) == "minutes = 9"
    assert agent.recall_answer("replay", done("minutes = 9"), RUN) is None
    assert KEY not in native + context + oracle + replay


# ---- the relay ----

SETTINGS = vibe_log.route_settings(MODEL, "mistralai/mistral-5-flash")
THOUGHT = {"role": "assistant", "content": [{"type": "thinking", "thinking": [{"type": "text", "text": "hm"}]},
                                            {"type": "text", "text": "I look."}],
           "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}]}


def ask_body(**fields):
    return {"model": MODEL, "stream": True, "reasoning_effort": "max", "messages": [{"role": "user", "content": "hi"}], **fields}


def test_the_relay_pins_mistral_and_passes_thinking_both_ways():
    sent = vibe_route.outgoing(json.dumps(ask_body(messages=[{"role": "user", "content": "hi"}, THOUGHT], temperature=0.2)).encode(), SETTINGS)
    assert sent["model"] == "mistralai/mistral-5-flash" and sent["provider"] == {"only": ["mistral"], "allow_fallbacks": False}
    assert sent["reasoning"] == {"effort": "max"} and sent["max_tokens"] == 262_144 and sent["usage"] == {"include": True}
    assert sent["messages"][1] == {**THOUGHT, "content": "I look.", "reasoning": "hm"}
    back = vibe_route.message_in({"role": "assistant", "content": "I look.", "reasoning": "hm", "tool_calls": THOUGHT["tool_calls"]})
    assert back == THOUGHT
    assert vibe_route.outgoing(json.dumps(ask_body(model="other")).encode(), SETTINGS) is None
    assert vibe_route.outgoing(b"not json", SETTINGS) is None


def test_a_turn_with_no_tools_is_offered_none_and_its_calls_go_nowhere():
    called = vibe_route.message_in({"tool_calls": [{"index": 0, "function": {"name": "bash", "arguments": ""}}]}, tools=False)
    assert called["tool_calls"][0]["function"]["name"] == "not_offered_bash"
    history = [{"role": "assistant", "content": None, "tool_calls": called["tool_calls"]}]
    body = json.dumps(ask_body(messages=history, tools=[{"type": "function"}], tool_choice="auto")).encode()
    sent = vibe_route.outgoing(body, SETTINGS, tools=False)
    assert "tools" not in sent and "tool_choice" not in sent
    assert sent["messages"][0]["tool_calls"][0]["function"]["name"] == "bash"       # the model sees the name it wrote
    assert vibe_route.outgoing(body, SETTINGS)["tools"] == [{"type": "function"}]


def test_the_search_leaves_out_our_pages():
    answer = {"choices": [{"message": {"annotations": [
        {"url_citation": {"url": "https://example.org/a", "title": "A", "content": "text"}},
        {"url_citation": {"url": "https://agenttimebench.com/runs", "title": "runs", "content": "x"}}]}}]}
    found = json.dumps(vibe_route.search_answer(answer))
    assert "https://example.org/a" in found and "agenttimebench" not in found


def piece(**fields):
    return b"data: " + json.dumps({"id": "g", "provider": "Mistral", "model": "mistralai/mistral-5-flash", **fields}).encode() + b"\n\n"


FIRST = piece(choices=[{"index": 0, "delta": {"role": "assistant", "content": "", "reasoning": "hm"}, "finish_reason": None}])
LAST = piece(choices=[{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
             usage={"prompt_tokens": 210, "completion_tokens": 16, "cost": 0.0001, "prompt_tokens_details": {"cached_tokens": 128},
                    "completion_tokens_details": {"reasoning_tokens": 15}})
STREAM = b": OPENROUTER PROCESSING\n\n" + FIRST + LAST + b"data: [DONE]\n\n"


class StandIn(http.server.BaseHTTPRequestHandler):
    seen, answers = [], []                                              # answers: what the next calls get before STREAM

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        StandIn.seen.append((self.path, self.headers.get("Authorization"), body))
        status, answer = (StandIn.answers.pop(0) if StandIn.answers else (200, STREAM) if body.get("stream") else (200, json.dumps(
            {"provider": "Mistral", "usage": {"prompt_tokens": 9, "completion_tokens": 2, "cost": 0.007},
             "choices": [{"message": {"annotations": [{"url_citation": {"url": "https://example.org", "title": "t"}}]}}]}).encode()))
        self.send_response(status)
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
        settings = {**vibe_log.route_settings(MODEL, "mistralai/mistral-5-flash", search=search,
                                            usage_file=str(tmp_path / vibe_log.USAGE_FILE)),
                    "upstream": f"http://127.0.0.1:{upstream.server_address[1]}/api/v1"}
        vibe_route.Route.settings, vibe_route.Route.key, vibe_route.Route.tls = settings, KEY, None
        server = vibe_route.Server(("127.0.0.1", 0), vibe_route.Route)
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
                                                                      "Authorization": "Bearer unused"})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, answer.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def test_the_relay_holds_the_key_and_serves_only_the_model(relay):
    base = relay()
    status, answer = post(base + "/v1/chat/completions", ask_body())
    [(path, auth, body)] = StandIn.seen
    assert status == 200 and path == "/api/v1/chat/completions" and auth == "Bearer " + KEY
    assert body["provider"]["only"] == ["mistral"] and b'"thinking"' in answer and b"openrouter" not in answer
    assert post(base + "/v1/chat/completions", ask_body(model="other"))[0] == 404
    assert post(base + "/v1/models", {})[0] == 404 and len(StandIn.seen) == 1
    status, answer = post(base + "/v1/conversations", {"inputs": "m5 release"})
    assert status == 200 and b"https://example.org" in answer and StandIn.seen[-1][2]["plugins"][0]["id"] == "web"
    post(base + "/no-tools/v1/chat/completions", ask_body(tools=[{"type": "function"}]))
    assert "tools" not in StandIn.seen[-1][2]


def test_a_closed_book_relay_has_no_search(relay):
    base = relay(search=False)
    assert post(base + "/v1/conversations", {"inputs": "q"})[0] == 404 and StandIn.seen == []


def test_the_relay_keeps_each_calls_numbers(relay, tmp_path):
    base = relay()
    for _ in range(2):
        assert post(base + "/v1/chat/completions", ask_body())[0] == 200
    assert post(base + "/v1/conversations", {"inputs": "q"})[0] == 200
    usage = tmp_path / vibe_log.USAGE_FILE
    assert usage.stat().st_mode & 0o777 == 0o600 and KEY not in usage.read_text()
    assert vibe_log.billed(usage.read_text()) == {
        "calls": 2, "searches": 1, "providers": {"Mistral": 2}, "refused": {}, "input": 9 + 420, "cached_input": 256,
        "output": 2 + 32, "reasoning": 30, "cost_usd": 0.0072}
    assert "usage_file" not in vibe_log.route_settings(MODEL, "mistralai/mistral-5-flash")       # forecasts keep none


def test_an_answer_that_breaks_off_is_cut_so_that_vibe_asks_again(relay, tmp_path):
    base = relay()
    StandIn.answers = [(200, FIRST), (200, FIRST + piece(error={"code": 502, "message": "closed"}, choices=[]) + b"data: [DONE]\n\n"),
                       (402, b'{"error":{"message":"Insufficient credits"}}')]
    status, answer = post(base + "/v1/chat/completions", ask_body())
    assert status == 200 and b"[DONE]" not in answer and b"finish_reason\": \"" not in answer
    assert b'"finish_reason": "error"' in post(base + "/v1/chat/completions", ask_body())[1]
    assert post(base + "/v1/chat/completions", ask_body())[0] == 402
    bill = vibe_log.billed((tmp_path / vibe_log.USAGE_FILE).read_text())
    assert bill["refused"]["dropped"] == 1 and bill["refused"]["402"] == 1


# ---- the forecast ----

def test_the_forecast_call_gives_the_key_only_to_the_relay(tmp_path):
    model = modelfile.load(MODEL)
    call_ = forecast.vibe_call(model, "/opt/vibe/bin/vibe", "How long?", tmp_path, tmp_path / "w", KEY.encode())
    assert call_.stdin == KEY.encode() and KEY not in json.dumps(call_.argv) + json.dumps(call_.env) + str(call_.files)
    assert call_.argv[4:6] == ["0", str(tmp_path / vibe_log.SETTINGS_FILE)] and call_.argv[-1] == "{base_url}"
    settings = tomllib.loads(call_.files["config.in"].decode())
    assert settings["providers"][0]["api_base"] == "@BASE_URL@/no-tools/v1" and settings["models"][0]["thinking"] == "max"
    outcome = forecast.vibe_outcome(done("minutes = 40"))
    assert outcome.final and outcome.answer == "minutes = 40" and outcome.tool_calls == 0


# ---- the collector ----

def test_the_collector_reads_vibes_log_and_sessions(tmp_path):
    agent = tmp_path / "agent"
    (agent / vibe_log.SESSIONS_DIR).mkdir(parents=True)
    log = agent / vibe_log.STREAM_LOG
    log.write_text(real("stream-subagents.jsonl"))
    assert vibe_log.STREAM_LOG in collect.AGENT_LOGS and collect.stream_ok(log)
    log.write_text("".join(real("stream-subagents.jsonl").splitlines(keepends=True)[:-1]))
    assert not collect.stream_ok(log)
    [found] = collect._tool_inputs(0, call("file_system.bash", command="cat /logs/x"))
    assert found[0] == "c-file_system.bash" and "cat /logs/x" in found[1]
