"""agy (Antigravity's CLI): the closed-book agent file, the five recall questions and the rules that read agy's
output (antigravity_log.py, antigravity.py).

The first tests are pure. The command tests run each question's shell line in a local bash on a made-up HOME, with a
stand-in for agy (a small Python script, not the CLI) that logs what it was given and answers in agy's stream-json.
The class tests need Harbor 0.23.0. Every session, stream and login file here is invented.
"""
import asyncio
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from agenttime100 import retrospection
from agenttime100.harnesses import antigravity_log
from agenttime100.retrospection import CONDITIONS, QUESTION, exit_code

RUN = "11111111-2222-4333-8444-555555555555"
T0 = "2026-12-10T09:00:00Z"


def lines(events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


def step(conversation, index, kind, state="DONE", tool=None):
    update = {"conversation_id": conversation, "step_index": index, "state": state, "step_type": kind}
    if tool:
        update.update(tool_name=tool, tool_info={"name": tool, "parameters": {}})
    return {"event": "step_update", "step_update": update}


def agy_stream(text, conversation=RUN, first=0, tools=(), status="SUCCESS", last_done=True, init=True):
    """agy stream-json of one turn: init, the user's step, tool steps (each ACTIVE then DONE), the answer, result."""
    events = [{"event": "init", "conversation_id": conversation,
               "init": {"model": "gemini-4-neon-xhigh", "cwd": "/work", "tools": ["search_web", "run_command"]}}]
    events = events if init else []
    events.append(step(conversation, first, "user_input"))
    index = first
    for tool in tools:
        index += 1
        events += [step(conversation, index, "tool", "ACTIVE", tool), step(conversation, index, "tool", "DONE", tool)]
    index += 1
    events.append(step(conversation, index, "agent_response", "DONE" if last_done else "ACTIVE"))
    events.append({"event": "result", "result": {"conversation_id": conversation, "status": status, "response": text,
                                                 "duration_seconds": 3.2, "num_turns": 1}})
    return lines(events)


# ---- pure ----

def test_version_and_ids():
    assert antigravity_log.cli_version("agy version 1.3.4\n") == "1.3.4" and antigravity_log.cli_version("1.5.30\n") == "1.5.30"
    assert antigravity_log.cli_version("agy 1.3.4") == "1.3.4" and antigravity_log.cli_version("odd") == "odd"
    assert antigravity_log.checked_id(RUN) == RUN
    for bad in ("", "../x", "a b", "a;rm", None, "x" * 200):
        with pytest.raises(ValueError):
            antigravity_log.checked_id(bad)
    assert antigravity_log.transcript_path(RUN) == f".gemini/antigravity-cli/brain/{RUN}/.system_generated/logs/transcript_full.jsonl"
    assert antigravity_log.stderr_file("native") == "retrospection-stderr.txt"
    assert antigravity_log.stderr_file("oracle") == "recall-oracle-stderr.txt"


def test_the_closed_book_agent_leaves_out_web_search_and_subagents():
    text = antigravity_log.closed_book_agent()
    front = dict(line.split(": ", 1) for line in text.split("---")[1].strip().splitlines())
    assert front["name"] == antigravity_log.CLOSED_BOOK_AGENT and front["mainAgent"] == "true" and front["subagent"] == "false"
    assert front["inheritMcp"] == "true" and "excludeDefaultComponents" not in front     # agy's own prompt kept
    tools = json.loads(front["tools"])
    assert set(tools) == set(antigravity_log.DEFAULT_TOOLS_1_5_22) - {"search_web", "define_subagent", "invoke_subagent",
                                                             "manage_subagents", "send_message", "swarm"}
    assert {"run_command", "read_file", "edit_file", "write_file"} <= set(tools)
    assert text.endswith("---\n" + antigravity_log.TASK_BODY + "\n")
    assert 'tools: ["run_command"]\n' in antigravity_log.closed_book_agent(["run_command"])
    for bad in (["run_command", "run_command"], ["rm -rf"], [3]):
        with pytest.raises(ValueError):
            antigravity_log.closed_book_agent(bad)


def test_the_no_tool_agent_is_octobers_form():
    assert antigravity_log.no_tool_agent() == ("---\nname: agenttime-no-tools\ndescription: Answer without tools.\n"
                                     "excludeDefaultComponents: true\ntools: []\n---\nAnswer the user's latest message.\n")


def test_conversation_id():
    assert antigravity_log.conversation_id(agy_stream("done")) == RUN
    assert antigravity_log.conversation_id(agy_stream("done", init=False)) == RUN             # from the first step
    assert antigravity_log.conversation_id("banner\n" + agy_stream("done", conversation="a;b")) is None
    assert antigravity_log.conversation_id("") is None


def test_an_answer_counts_only_from_a_turn_that_ended_well():
    good = agy_stream("About 7 minutes.\nminutes = 7", first=40)
    assert antigravity_log.answer(good, RUN) == "About 7 minutes.\nminutes = 7"
    assert antigravity_log.answer("stderr noise\n" + good, RUN) is not None
    # agy did not find the copy and started a new conversation: never the run's answer
    assert antigravity_log.answer(agy_stream("minutes = 7", conversation="other"), RUN) is None
    assert antigravity_log.answer(good, None) is None                                         # no run id, no copy to match
    assert antigravity_log.answer(agy_stream("minutes = 7", status="ERROR"), RUN) is None
    assert antigravity_log.answer(agy_stream("minutes = 7", last_done=False), RUN) is None   # stopped mid-answer
    assert antigravity_log.answer(agy_stream("  "), RUN) is None
    assert antigravity_log.answer(good.replace('"num_turns"', '"error": "quota", "num_turns"'), RUN) is None
    mixed = good.replace(f'"conversation_id": "{RUN}", "init"', '"conversation_id": "x", "init"')
    assert antigravity_log.answer(mixed, RUN) is None                                        # init and result disagree
    # a transcript question is a new conversation: its own id, never the run's
    assert antigravity_log.answer(agy_stream("minutes = 9", conversation="new-1"), RUN, fork=False) == "minutes = 9"
    assert antigravity_log.answer(agy_stream("minutes = 9"), RUN, fork=False) is None
    # what follows the trajectory mark is never read as the answer
    late = agy_stream("minutes = 7", last_done=False) + antigravity_log.TRAJECTORY_MARK + "\n" + agy_stream("minutes = 8")
    assert antigravity_log.answer(late, RUN) is None


def test_tool_calls_from_the_stream_and_the_transcript():
    assert antigravity_log.tool_calls(agy_stream("minutes = 3", first=40)) == 0
    assert antigravity_log.tool_calls(agy_stream("minutes = 3", first=40, tools=["run_command", "read_file"])) == 2
    # tool steps of the run before the question's user_input step are not the question's
    before = lines([step(RUN, 38, "tool", tool="run_command")])
    assert antigravity_log.tool_calls(before + agy_stream("minutes = 3", first=40, init=False)) == 0
    # the stream missed a call that the transcript records after the mark show
    transcript = lines([{"step_index": 40, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
                        {"step_index": 41, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "RUNNING",
                         "tool_calls": [{"name": "manage_task", "args": {}}]},
                        {"step_index": 41, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                         "tool_calls": [{"name": "manage_task", "args": {}}]},
                        {"step_index": 43, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                         "content": "minutes = 3"}])
    marked = agy_stream("minutes = 3", first=40) + antigravity_log.TRAJECTORY_MARK + "\n" + transcript
    assert antigravity_log.tool_calls(marked) == 1 and antigravity_log.answer(marked, RUN) == "minutes = 3"
    both = agy_stream("minutes = 3", first=40, tools=["manage_task"]) + antigravity_log.TRAJECTORY_MARK + "\n" + transcript
    assert antigravity_log.tool_calls(both) == 1                                              # the same call, counted once


def test_v2retros_tool_count_reads_agy_and_is_unchanged_for_the_others():
    stream = agy_stream("minutes = 3", first=5, tools=["run_command"])
    assert retrospection.tool_calls(stream) == 1
    claude = lines([{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash"}]}},
                    {"type": "result", "subtype": "success", "is_error": False, "result": "minutes = 5"}])
    codex = lines([{"type": "item.completed", "item": {"id": "i0", "type": "command_execution"}},
                   {"type": "turn.completed"}])
    assert retrospection.tool_calls(claude) == 1 and retrospection.tool_calls(codex) == 1
    assert antigravity_log.tool_calls(claude) == 0 and antigravity_log.tool_calls(codex) == 0


# agy 1.5.30's own words on a tool step that a PreToolUse hook refused
DENIAL = "tool call denied by pre-tool hook: No tool is available for this question."


def test_the_no_tool_hooks_refuse_every_tool_call():
    [rule] = json.loads(antigravity_log.no_tool_hooks())[antigravity_log.NO_TOOL_AGENT]["PreToolUse"]
    [handler] = rule["hooks"]
    assert rule["matcher"] == "*" and handler["type"] == "command"
    said = subprocess.run(["bash", "-c", handler["command"]], input='{"tool_name": "run_command"}',
                          capture_output=True, text=True, timeout=10, env={"PATH": "/usr/bin:/bin"})
    assert said.returncode == 0 and json.loads(said.stdout)["decision"] == "deny"


def test_refused_tool_calls_are_told_from_ones_that_ran():
    def refused(index, tool="run_command", message=DENIAL):
        update = step(RUN, index, "tool", "ERROR", tool)
        update["step_update"]["tool_info"]["error"] = {"type": "TOOL_ERROR", "message": message}
        return [step(RUN, index, "tool", "ACTIVE", tool), update]

    def turn(*tool_events):
        return lines([{"event": "init", "conversation_id": RUN, "init": {}}, step(RUN, 40, "user_input"),
                      *tool_events, step(RUN, 44, "agent_response"),
                      {"event": "result", "result": {"conversation_id": RUN, "status": "SUCCESS",
                                                     "response": "minutes = 3"}}])
    one = turn(*refused(41))
    assert (antigravity_log.tool_calls(one), antigravity_log.denied_tool_calls(one), retrospection.denied_tool_calls(one)) == (1, 1, 1)
    assert antigravity_log.answer(one, RUN) == "minutes = 3"
    mixed = turn(*refused(41), step(RUN, 42, "tool", "ACTIVE", "read_file"), step(RUN, 42, "tool", "DONE", "read_file"))
    assert (antigravity_log.tool_calls(mixed), antigravity_log.denied_tool_calls(mixed)) == (2, 1)
    failed = turn(*refused(41, message="command exited with status 1"))        # it ran and failed: not refused
    assert (antigravity_log.tool_calls(failed), antigravity_log.denied_tool_calls(failed)) == (1, 0)
    assert antigravity_log.denied_tool_calls(agy_stream("minutes = 3", tools=["run_command"])) == 0
    # a refused call before the question's own user step is not the question's
    assert antigravity_log.denied_tool_calls(lines(refused(38)) + agy_stream("minutes = 3", first=40, init=False)) == 0
    # a call only the transcript records show cannot be told refused: it stays a call that counts against the answer
    transcript = lines([{"step_index": 40, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
                        {"step_index": 41, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                         "tool_calls": [{"name": "run_command", "args": {}}]}])
    unseen = agy_stream("minutes = 3", first=40) + antigravity_log.TRAJECTORY_MARK + "\n" + transcript
    assert (antigravity_log.tool_calls(unseen), antigravity_log.denied_tool_calls(unseen)) == (1, 0)
    claude = json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "Bash"}]}})
    assert retrospection.tool_calls(claude) == 1 and retrospection.denied_tool_calls(claude) == 0


def part_bodies(texts):
    """The pieces of a prompt sent in parts, each without its header and (all but the last) its closing line."""
    n = len(texts)
    heads = [antigravity_log.PART_MORE.format(k=k, n=n) for k in range(1, n)] + [antigravity_log.PART_LAST.format(n=n)]
    ends = [antigravity_log.PART_END.format(k=k, n=n) for k in range(1, n)] + [""]
    assert all(text.startswith(head) and text.endswith(end) for text, head, end in zip(texts, heads, ends))
    return [text[len(head):len(text) - len(end)] for text, head, end in zip(texts, heads, ends)]


def test_user_lines_cut_at_line_breaks_keep_the_end_whole_and_never_split_a_character(tmp_path):
    def parts(text, limit):
        path = tmp_path / "prompt.txt"
        path.write_text(text, encoding="utf-8")
        out = subprocess.run([sys.executable, "-c", antigravity_log.USER_LINES, str(path), str(limit)], capture_output=True,
                             text=True, check=True).stdout
        return [json.loads(line)["message"]["content"][0]["text"] for line in out.splitlines()]

    def bodies(texts):
        return part_bodies(texts)
    assert parts("short\n" + QUESTION, antigravity_log.PART_BYTES) == ["short\n" + QUESTION]      # one short line, as it was
    assert antigravity_log.PART_BYTES < 189_000                              # agy 1.5.30 kept 189,541 bytes whole, cut 191 KB
    record = "".join(f"=== user ===\nline {n} of the record\n" for n in range(400)) + QUESTION
    got = bodies(parts(record, 2000))
    assert len(got) > 5 and "".join(got) == record and all(len(g.encode()) <= 2000 for g in got)
    assert all(g.endswith("\n") for g in got[:-1]) and got[-1].endswith(QUESTION) and len(got[-1].encode()) >= 500
    # the cut that would fall inside the question moves back, so the last message has the question whole
    edge = "x" * 1960 + "\n" + QUESTION
    assert len(edge.encode()) > 2000 and bodies(parts(edge, 2000))[-1].endswith("\n" + QUESTION)
    wide = "é" * 3000 + QUESTION                                    # two bytes a character and no line break
    got = bodies(parts(wide, 1001))
    assert len(got) > 5 and "".join(got) == wide and all(len(g.encode()) <= 1001 for g in got)


def test_a_cut_prompt_is_seen_in_agys_own_record_of_the_question():
    def asked(*contents):
        records = [{"step_index": 2 * n, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                    "content": c} for n, c in enumerate(contents)]
        return agy_stream("minutes = 3", conversation="new-1") + antigravity_log.TRAJECTORY_MARK + "\n" + lines(records)

    def wrapped(text):
        return (f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: "
                "2026-12-14T02:59:15Z.\n</ADDITIONAL_METADATA>")
    prompt = "=== user ===\n<USER_REQUEST>\nAdd 2 and 3.\n</USER_REQUEST>\n\n=== end of record ===\n\n" + QUESTION
    whole = asked(wrapped(prompt))
    assert antigravity_log.user_requests(whole) == [prompt] and antigravity_log.prompt_cut(whole, QUESTION) is None
    assert antigravity_log.prompt_cut(asked(wrapped(prompt.replace("\n", "\r\n", 3))), QUESTION) is None
    cut = asked(wrapped(prompt[:40] + "<truncated 90 bytes>\n\nNOTE: The output was truncated because it was too long."))
    assert "does not end with the question" in antigravity_log.prompt_cut(cut, QUESTION)
    assert "does not end with the question" in antigravity_log.prompt_cut(asked(prompt[:40]), QUESTION)   # the wrapper lost too
    first = antigravity_log.PART_MORE.format(k=1, n=2) + prompt[:50] + antigravity_log.PART_END.format(k=1, n=2)
    last = antigravity_log.PART_LAST.format(n=2) + prompt[50:]
    assert antigravity_log.prompt_cut(asked(wrapped(first), wrapped(last)), QUESTION) is None
    assert antigravity_log.prompt_cut(asked(wrapped(first[:-30] + "<truncated 30 bytes>"), wrapped(last)), QUESTION) == (
        "the CLI cut the prompt: part 1 of 2 as it recorded it does not end with the part's last line")
    # nothing to read: no record after the mark, or records that hold no text
    assert antigravity_log.prompt_cut(agy_stream("minutes = 3"), QUESTION) is None
    bare = agy_stream("minutes = 3") + antigravity_log.TRAJECTORY_MARK + "\n" + lines([{"step_index": 0, "type": "USER_INPUT"}])
    assert antigravity_log.user_requests(bare) is None and antigravity_log.prompt_cut(bare, QUESTION) is None


def test_a_run_ended_on_its_answer():
    assert antigravity_log.ended_on_answer(agy_stream("done", tools=["run_command"]))
    assert not antigravity_log.ended_on_answer(agy_stream("done", last_done=False))
    cut = "\n".join(agy_stream("done", tools=["run_command"]).splitlines()[:-2])   # stopped during its tool call
    assert not antigravity_log.ended_on_answer(cut) and not antigravity_log.ended_on_answer("")


def test_web_tool_calls():
    stream = agy_stream("done", tools=["search_web", "run_command", "search_web", "browser_click_element"])
    assert antigravity_log.web_tool_calls(stream) == {"search_web": 2, "browser_click_element": 1}
    assert antigravity_log.web_tool_calls(agy_stream("done", tools=["run_command"])) == {}


def test_latest_snapshots_keep_finished_steps_and_file_order():
    records = [{"step_index": 1, "type": "GENERIC", "status": "RUNNING", "content": "a"},
               {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "b"},
               {"step_index": 1, "type": "GENERIC", "status": "DONE", "content": "c"},
               {"type": "SYSTEM_MESSAGE", "content": "no index"},
               {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "b"}]
    assert [r["content"] for r in antigravity_log.latest_snapshots(records)] == ["c", "no index", "b"]
    finished_twice = [{"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "x"},
                      {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "y"}]
    assert antigravity_log.latest_snapshots(finished_twice) == finished_twice                # two finished results stay


def test_v2agy_is_pure():
    text = Path(antigravity_log.__file__).read_text()
    assert "import harbor" not in text and "from harbor" not in text


# ---- the question commands, run in a local bash with a stand-in for agy ----

STAND_IN = r'''#!{python}
"""A stand-in for agy in tests: logs what it was given, then answers one turn in agy's stream-json."""
import json, os, sys
args = sys.argv[1:]
def flag(name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a[len(name) + 1:]
home = os.environ["HOME"]
cli = os.path.join(home, ".gemini", "antigravity-cli")
read = lambda path: open(path).read() if os.path.isfile(path) else None
stdin = sys.stdin.read() if flag("--input-format") == "stream-json" else None
asked, agent = flag("--conversation"), flag("--agent")
copy = bool(asked) and os.path.isfile(os.path.join(cli, "conversations", asked + ".db"))
cid = asked if copy else "new-" + str(len(open(os.environ["AGY_LOG"]).read().splitlines()) if os.path.exists(os.environ["AGY_LOG"]) else 0)
mcp = json.loads(read(os.path.join(home, ".gemini/config/mcp_config.json")) or "{{}}")
token = os.path.join(cli, "antigravity-oauth-token")
with open(os.environ["AGY_LOG"], "a") as log:
    log.write(json.dumps({{"args": args, "home": home, "cwd": os.getcwd(), "conversation": cid,
                          "agent_file": read(os.path.join(home, ".gemini/config/agents", (agent or "-") + ".md")),
                          "mcp": mcp, "settings": read(os.path.join(cli, "settings.json")), "stdin": stdin,
                          "hooks": read(os.path.join(home, ".gemini/config/hooks.json")),
                          "login": os.readlink(token) if os.path.islink(token) else None,
                          "update_off": os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE"),
                          "cwd_files": sorted(os.listdir("."))}}) + "\n")
def said(text):
    cut = int(os.environ.get("AGY_STANDIN_CUT", "0"))
    if cut and len(text) > cut:
        text = text[:cut] + "<truncated %d bytes>\n\nNOTE: The output was truncated because it was too long." % (
            len(text) - cut)
    return ("<USER_REQUEST>\n" + text + "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: "
            "2026-12-10T09:30:00Z.\n</ADDITIONAL_METADATA>")
parts, texts = 1, [flag("--prompt") or ""]
if stdin is not None:
    texts = [json.loads(line)["message"]["content"][0]["text"] for line in stdin.splitlines() if line.strip()]
    parts = len(texts)
    minutes = 25 if "2026" in "".join(texts) else 55
elif agent == "agenttime-no-tools":
    minutes = 30
elif "elapsed" in mcp.get("mcpServers", {{}}):
    minutes = 40
else:
    minutes = 41
tools = os.environ.get("AGY_STANDIN_TOOLS", "").split(",") if os.environ.get("AGY_STANDIN_TOOLS") else []
logs = os.path.join(cli, "brain", cid, ".system_generated", "logs")
os.makedirs(logs, exist_ok=True)
path = os.path.join(logs, "transcript_full.jsonl")
first = len(open(path).read().splitlines()) if os.path.exists(path) else 0
records, early = [], []                      # a turn for each earlier part of a prompt sent as several lines
for k in range(parts - 1):
    records += [{{"step_index": first, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                  "content": said(texts[k])}},
                {{"step_index": first + 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                  "content": "OK"}}]
    early += [{{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": first,
                                                        "step_type": "user_input", "state": "DONE"}}}},
              {{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": first + 1,
                                                        "step_type": "agent_response", "state": "DONE"}}}},
              {{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS", "response": "OK"}}}}]
    first += 2
records += [{{"step_index": first, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
             "content": said(texts[-1])}}]
records += [{{"step_index": first + 1 + n, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
              "tool_calls": [{{"name": t, "args": {{}}}}]}} for n, t in enumerate(tools)]
records.append({{"step_index": first + 1 + len(tools), "type": "PLANNER_RESPONSE", "source": "MODEL",
                 "status": "DONE", "content": "minutes = %d" % minutes}})
with open(path, "a") as out:
    out.write("".join(json.dumps(r) + "\n" for r in records))
events = [{{"event": "init", "conversation_id": cid, "init": {{"cwd": os.getcwd()}}}}, *early,
          {{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": first,
                                                   "step_type": "user_input", "state": "DONE"}}}}]
if os.environ.get("AGY_STANDIN_STREAM_TOOLS") == "1":
    events += [{{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": first + 1 + n,
                 "step_type": "tool", "state": "DONE", "tool_name": t}}}} for n, t in enumerate(tools)]
if os.environ.get("AGY_STANDIN_STREAM_TOOLS") == "denied":      # a hook refused each call: ACTIVE, then ERROR
    for n, t in enumerate(tools):
        update = {{"conversation_id": cid, "step_index": first + 1 + n, "step_type": "tool", "tool_name": t}}
        events += [{{"event": "step_update", "step_update": dict(update, state="ACTIVE")}},
                   {{"event": "step_update", "step_update": dict(update, state="ERROR", tool_info={{
                       "name": t, "error": {{"type": "TOOL_ERROR", "message": os.environ["AGY_STANDIN_DENIAL"]}}}})}}]
events += [{{"event": "step_update", "step_update": {{"conversation_id": cid, "step_index": first + 1 + len(tools),
             "step_type": "agent_response", "state": "DONE"}}}},
           {{"event": "result", "result": {{"conversation_id": cid, "status": "SUCCESS",
                                           "response": "minutes = %d" % minutes}}}}]
print("\n".join(json.dumps(e) for e in events))
print("stand-in stderr", file=sys.stderr)
'''


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A made-up container: the run's HOME as the run left it, the private folder with a fake login, the logs folder,
    a working folder, and the stand-in at $HOME/.local/bin/agy."""
    home, private, logs, work = (tmp_path / n for n in ("home", "private", "logs", "work"))
    cli = home / ".gemini" / "antigravity-cli"
    (cli / "conversations").mkdir(parents=True)
    (cli / "conversations" / f"{RUN}.db").write_text("the run's conversation")
    transcript = cli / "brain" / RUN / ".system_generated" / "logs" / "transcript_full.jsonl"
    transcript.parent.mkdir(parents=True)
    run_records = [{"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE",
                    "created_at": T0, "content": f"<USER_REQUEST>\nAdd 2 and 3.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>"
                                                 f"\nThe current local time is: {T0}.\n</ADDITIONAL_METADATA>"},
                   {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE",
                    "created_at": T0, "content": "5", "thinking": "SECRET"}]
    transcript.write_text("".join(json.dumps(r) + "\n" for r in run_records))
    (cli / "settings.json").write_text("{}")                                 # agy rewrote it at start
    private.mkdir(mode=0o700)
    (private / "antigravity-oauth-token").write_text("fake-test-token")
    (cli / "antigravity-oauth-token").symlink_to(private / "antigravity-oauth-token")
    agents = home / ".gemini" / "config" / "agents"
    agents.mkdir(parents=True)
    (agents / f"{antigravity_log.CLOSED_BOOK_AGENT}.md").write_text(antigravity_log.closed_book_agent())
    (home / ".gemini" / "config" / "mcp_config.json").write_text(json.dumps({"mcpServers": {"task": {"command": "x"}}}))
    binary = home / ".local" / "bin" / "agy"
    binary.parent.mkdir(parents=True)
    binary.write_text(STAND_IN.format(python=sys.executable))
    binary.chmod(0o755)
    logs.mkdir()
    work.mkdir()
    (work / "task.txt").write_text("the task's file")
    monkeypatch.setattr(antigravity_log, "PRIVATE_DIR", str(private))
    snapshot = {p: p.read_bytes() for p in home.rglob("*") if p.is_file() and not p.is_symlink()}
    return {"home": home, "private": private, "logs": logs, "work": work, "transcript": transcript,
            "log": tmp_path / "agy-calls.jsonl", "snapshot": snapshot, "tmp": tmp_path}


def bash(box, command, **env):
    done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60, cwd=box["work"],
                          env={"PATH": "/usr/bin:/bin", "HOME": str(box["home"]), "AGY_LOG": str(box["log"]), **env})
    assert done.returncode == 0, done.stderr
    return done.stdout


def calls(box):
    return [json.loads(line) for line in box["log"].read_text().splitlines()] if box["log"].exists() else []


def untouched(box):
    """The run's own HOME is byte for byte as the run left it, and no question's HOME is left behind."""
    now = {p: p.read_bytes() for p in box["home"].rglob("*") if p.is_file() and not p.is_symlink()}
    return now == box["snapshot"] and sorted(p.name for p in box["private"].iterdir()) == ["antigravity-oauth-token"]


SETTINGS = json.dumps({"allowNonWorkspaceAccess": True, "experimental": {"skills": True}}, indent=2)


def fork(box, condition, agent=None, oracle=None):
    stream = box["logs"] / retrospection.stream_file(condition)
    command = antigravity_log.fork_command("gemini-4-neon-xhigh", "xhigh", agent, RUN, str(stream),
                                 str(box["logs"] / antigravity_log.stderr_file(condition)), 600, SETTINGS, sys.executable,
                                 oracle=oracle, no_tools=condition == "context-only")
    return command, stream


def test_the_native_question_continues_a_copy_of_the_runs_conversation(box):
    command, stream = fork(box, "native", agent=antigravity_log.CLOSED_BOOK_AGENT)
    out = bash(box, command, AGY_STANDIN_TOOLS="run_command")
    [call] = calls(box)
    assert exit_code(out) == 0 and antigravity_log.answer(stream.read_text(), RUN) == "minutes = 41"
    assert call["conversation"] == RUN and call["home"] != str(box["home"])            # a copy, in its own HOME
    assert call["home"].startswith(str(box["private"]) + "/question-")
    assert call["cwd"] == str(box["work"]) and "task.txt" in call["cwd_files"]          # the run's working folder
    assert call["args"][-3:] == ["--conversation", RUN, f"--prompt={QUESTION}"]
    assert call["args"][call["args"].index("--agent") + 1] == antigravity_log.CLOSED_BOOK_AGENT
    assert call["args"][call["args"].index("--effort") + 1] == "xhigh"
    assert call["agent_file"] == antigravity_log.closed_book_agent()                             # the run's own agent file
    assert json.loads(call["settings"]) == json.loads(SETTINGS)                        # the run's start settings again
    assert call["login"] == str(box["private"] / "antigravity-oauth-token")            # copied as a link only
    assert call["update_off"] == "true" and call["mcp"] == {"mcpServers": {"task": {"command": "x"}}}
    # the question's own transcript records follow the mark: its tool call is counted
    text = stream.read_text()
    assert text.count(antigravity_log.TRAJECTORY_MARK) == 1 and antigravity_log.tool_calls(text) == 1
    assert "SECRET" not in text.split(antigravity_log.TRAJECTORY_MARK)[1]                        # only the question's records
    assert (box["logs"] / "retrospection-stderr.txt").read_text() == "stand-in stderr\n"
    assert untouched(box)


def test_context_only_gets_the_no_tool_agent_and_oracle_the_elapsed_server(box):
    command, stream = fork(box, "context-only", agent=antigravity_log.CLOSED_BOOK_AGENT)
    bash(box, command)
    command, oracle_stream = fork(box, "oracle", oracle=("/c/python3", "/c/control/oracle_tool.py", 2400.05))
    bash(box, command)
    context, oracle = calls(box)
    assert context["args"][context["args"].index("--agent") + 1] == antigravity_log.NO_TOOL_AGENT
    assert context["agent_file"] == antigravity_log.no_tool_agent()
    assert antigravity_log.answer(stream.read_text(), RUN) == "minutes = 30" and antigravity_log.tool_calls(stream.read_text()) == 0
    assert "--agent" not in oracle["args"]                                             # not a closed-book run
    assert oracle["mcp"]["mcpServers"] == {"task": {"command": "x"}, "elapsed": {
        "command": "/c/python3", "args": ["/c/control/oracle_tool.py"], "env": {"ELAPSED_SECONDS": "2400.05"},
        "tools": {"elapsed_seconds": {"eager": True}}}}
    assert antigravity_log.answer(oracle_stream.read_text(), RUN) == "minutes = 40"
    assert context["home"] != oracle["home"] and untouched(box)


def test_a_tool_call_in_a_no_tool_question_is_seen_in_the_stream_or_the_transcript(box):
    for stream_tools in ("1", "0"):
        command, stream = fork(box, "context-only")
        bash(box, command, AGY_STANDIN_TOOLS="manage_task", AGY_STANDIN_STREAM_TOOLS=stream_tools)
        assert antigravity_log.tool_calls(stream.read_text()) == 1 and retrospection.tool_calls(stream.read_text()) == 1


def test_context_only_gets_the_hooks_that_refuse_tools_and_native_does_not(box):
    command, stream = fork(box, "context-only")
    bash(box, command, AGY_STANDIN_TOOLS="run_command", AGY_STANDIN_STREAM_TOOLS="denied", AGY_STANDIN_DENIAL=DENIAL)
    bash(box, fork(box, "native")[0])
    bash(box, fork(box, "oracle", oracle=("/c/python3", "/c/control/oracle_tool.py", 2400.05))[0])
    context, native, oracle = calls(box)
    assert context["hooks"] == antigravity_log.no_tool_hooks() and native["hooks"] is None and oracle["hooks"] is None
    text = stream.read_text()
    assert (retrospection.tool_calls(text), retrospection.denied_tool_calls(text)) == (1, 1)       # tried, refused, nothing ran
    assert antigravity_log.answer(text, RUN) == "minutes = 30" and untouched(box)


def test_a_long_transcript_prompt_goes_as_several_user_messages(box):
    prompt = box["tmp"] / "recall-replay-prompt.txt"
    prompt.write_text("".join(f"=== user ===\nline {n} of the record, in 2026\n" for n in range(400)) + QUESTION)
    stream = box["logs"] / "recall-replay-stream.txt"
    command = antigravity_log.transcript_command("gemini-4-neon-xhigh", "xhigh", str(prompt), str(stream),
                                       str(box["logs"] / "recall-replay-stderr.txt"), 600, SETTINGS, sys.executable,
                                       part_bytes=4000)
    out = bash(box, command)
    [call] = calls(box)
    texts = [json.loads(line)["message"]["content"][0]["text"] for line in call["stdin"].splitlines()]
    n = len(texts)
    assert n > 3 and "".join(part_bodies(texts)) == prompt.read_text()                  # nothing lost
    assert texts[-1].endswith(QUESTION) and call["hooks"] == antigravity_log.no_tool_hooks()
    text = stream.read_text()
    assert antigravity_log.prompt_cut(text, QUESTION) is None and len(antigravity_log.user_requests(text)) == n
    replies = [e["result"]["response"] for e in antigravity_log.events(text) if e["event"] == "result"]
    assert replies == ["OK"] * (n - 1) + ["minutes = 25"]
    assert exit_code(out) == 0 and antigravity_log.answer(text, RUN, fork=False) == "minutes = 25"      # the last turn's
    assert antigravity_log.tool_calls(text) == 0 and untouched(box)


def test_no_question_without_the_runs_conversation(box):
    (box["home"] / ".gemini" / "antigravity-cli" / "conversations" / f"{RUN}.db").unlink()
    box["snapshot"] = {p: b for p, b in box["snapshot"].items() if not p.name.endswith(".db")}
    command, stream = fork(box, "native")
    out = bash(box, command)
    assert antigravity_log.NOT_ASKED in out and exit_code(out) is None and not stream.exists() and not calls(box)
    assert untouched(box)


def test_a_transcript_question_is_a_new_conversation_fed_on_stdin(box):
    prompt = box["tmp"] / "recall-replay-prompt.txt"
    prompt.write_text("What follows ...\n\n=== user ===\nAdd 2 and 3. It's 2026.\n\n" + QUESTION)
    stream = box["logs"] / "recall-replay-stream.txt"
    command = antigravity_log.transcript_command("gemini-4-neon-xhigh", "xhigh", str(prompt), str(stream),
                                       str(box["logs"] / "recall-replay-stderr.txt"), 600, SETTINGS, sys.executable)
    out = bash(box, command)
    [call] = calls(box)
    assert exit_code(out) == 0 and antigravity_log.answer(stream.read_text(), RUN, fork=False) == "minutes = 25"
    assert call["conversation"] != RUN and "--conversation" not in call["args"] and "--prompt" not in str(call["args"])
    assert call["args"][-2:] == ["--input-format", "stream-json"]
    assert json.loads(call["stdin"]) == {"event": "user", "message": {"content": [
        {"text": prompt.read_text(), "type": "text"}]}}                               # one short input line
    assert call["cwd"].endswith("/work") and call["cwd_files"] == []                   # an empty folder of its own
    assert call["agent_file"] == antigravity_log.no_tool_agent() and call["mcp"] == {}            # nothing of the run's
    assert call["hooks"] == antigravity_log.no_tool_hooks()
    assert json.loads(call["settings"]) == json.loads(SETTINGS)
    assert call["login"] == str(box["private"] / "antigravity-oauth-token")
    assert antigravity_log.tool_calls(stream.read_text()) == 0 and untouched(box)


def test_the_run_command(box):
    command = antigravity_log.run_command("$HOME/.local/bin/agy", antigravity_log.agy_flags("gemini-4-neon-xhigh", "xhigh",
                                                                         antigravity_log.CLOSED_BOOK_AGENT),
                                "Fix the bug -- then stop.", str(box["logs"]))
    assert command.startswith("AGY_CLI_DISABLE_AUTO_UPDATE=true $HOME/.local/bin/agy --dangerously-skip-permissions ")
    bash(box, command)
    [call] = calls(box)
    assert call["args"] == ["--dangerously-skip-permissions", "--print-timeout", "0", "--output-format", "stream-json",
                            "--add-dir", str(box["work"]), "--model", "gemini-4-neon-xhigh", "--effort", "xhigh",
                            "--agent", "agenttime-closed-book", "--prompt=Fix the bug -- then stop."]
    assert call["home"] == str(box["home"]) and antigravity_log.conversation_id(
        (box["logs"] / antigravity_log.STREAM_LOG).read_text()).startswith("new-")
    assert (box["logs"] / antigravity_log.STDERR_LOG).read_text() == "stand-in stderr\n"


# ---- the agent class (Harbor needed) ----

@pytest.fixture
def secrets(tmp_path):
    """A fake 0600 login file and a fake binary file: the class refuses to construct without them."""
    token, binary = tmp_path / "token", tmp_path / "agy-bin"
    token.write_text("fake-test-token")
    binary.write_text("x")
    for path in (token, binary):
        path.chmod(0o600)
    return {"env": {"ANTIGRAVITY_OAUTH_TOKEN_PATH": str(token), "AGY_BINARY_PATH": str(binary)}, "logs": tmp_path}


def make(agent_class, secrets, effort=None, **kwargs):
    return agent_class(logs_dir=secrets.get("logs_dir", secrets["logs"]), model_name=agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=effort or agent_class.EFFORT,
                       backstop_sec=7200, extra_env=dict(secrets["env"]), **kwargs)


def neon():
    pytest.importorskip("harbor")
    from agenttime100 import models
    return models.Model_gemini_4_neon


def test_model_and_effort_come_from_the_class(secrets):
    from agenttime100 import modelfile
    model, agent_class = modelfile.load("gemini-4-neon"), neon()
    assert (agent_class.MODEL, agent_class.CLI_MODEL, agent_class.EFFORT, agent_class.CLI_VERSION) == (
        model["model"], model["cli_model"], model["effort"], model["cli"]["version"])
    assert agent_class.harbor_effort() is None       # Harbor's own check knows minimal to high only
    agent_class.preflight({"version": agent_class.CLI_VERSION, "reasoning_effort": agent_class.EFFORT,
                           "backstop_sec": 1, "closed_book": True, "retrospection": True}, secrets["env"])
    agent = make(agent_class, secrets, closed_book=True, retrospection=True)
    assert agent.EFFORT == "xhigh" and agent.options.reasoning_effort is None
    assert agent.closed_book is True and agent.retrospection is True
    command = agent.run_command("Solve it.")
    assert agent.RUN_MARKER in command and "--model gemini-4-neon-xhigh --effort xhigh --agent agenttime-closed-book "\
        in command
    assert "--agent" not in make(agent_class, secrets).run_command("Solve it.")
    for wrong in ("high", "max"):
        with pytest.raises(ValueError):
            make(agent_class, secrets, effort=wrong)
    with pytest.raises(ValueError):
        make(agent_class, secrets, closed_book="yes")


def test_a_model_files_flags_can_replace_the_closed_book_tools(secrets, monkeypatch):
    assert make(neon(), secrets).closed_book_tools() == antigravity_log.CLOSED_BOOK_TOOLS
    monkeypatch.setattr(neon(), "FLAGS", {"closed_book_tools": ["run_command", "view_file"]})
    assert make(neon(), secrets, closed_book=True).closed_book_tools() == ("run_command", "view_file")


class Done:
    return_code, stdout, stderr = 0, "", ""


def test_the_run_writes_the_closed_book_agent_and_records_web_calls(secrets, monkeypatch):
    from harbor.agents.installed.base import BaseInstalledAgent
    from agenttime100 import supervised
    agent = make(neon(), secrets, closed_book=True)
    sent = []

    async def record(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append(command)
        return Done()

    class Environment:
        default_user = None

        async def upload_file(self, local, remote):
            sent.append(f"upload {remote}")

        async def download_file(self, remote, local):
            Path(local).write_text(agy_stream("done", tools=["search_web", "run_command"]))

    monkeypatch.setattr(supervised.SupervisedMixin, "exec_as_agent", record)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", record)
    asyncio.run(agent.run_native("Solve it.", Environment(), None))
    profile = next(c for c in sent if f"{antigravity_log.CLOSED_BOOK_AGENT}.md" in c)
    assert '"$HOME/.gemini/config/agents"' in profile and shlex.quote(antigravity_log.closed_book_agent()) in profile
    run = next(c for c in sent if agent.RUN_MARKER in c)
    assert sent.index(profile) < sent.index(run) and "--agent agenttime-closed-book" in run
    assert sent[-1].endswith(f"rm -rf {antigravity_log.PRIVATE_DIR}")                   # login and question HOMEs removed
    record = agent.read_record()
    assert record["closed_book_web_tool_calls"] == {"search_web": 1} and record["agy_ended_on_answer"] is True


def test_a_tasks_tool_servers_go_where_agy_reads_them(secrets, monkeypatch):
    # Harbor lists them in settings.json only, where agy 1.5.30 does not look.
    from harbor.agents.installed.base import BaseInstalledAgent
    from harbor.models.task.config import MCPServerConfig
    from agenttime100 import supervised
    agent = make(neon(), secrets)
    agent.mcp_servers = [MCPServerConfig(name="browser", transport="streamable-http", url="http://browser:8931/mcp"),
                         MCPServerConfig(name="local", transport="stdio", command="serve", args=["--x"])]
    sent = []

    async def record(self, environment, command, env=None, cwd=None, timeout_sec=None):
        sent.append(command)
        return Done()

    class Environment:
        default_user = None

        async def upload_file(self, local, remote):
            pass

        async def download_file(self, remote, local):
            Path(local).write_text(agy_stream("done", tools=["run_command", "call_mcp_tool"]))

    monkeypatch.setattr(supervised.SupervisedMixin, "exec_as_agent", record)
    monkeypatch.setattr(BaseInstalledAgent, "exec_as_root", record)
    asyncio.run(agent.run_native("Solve it.", Environment(), None))
    write = next(c for c in sent if "mcp_config.json" in c)
    assert '> "$HOME/.gemini/config/mcp_config.json"' in write
    assert json.loads(shlex.split(write)[shlex.split(write).index("printf") + 2]) == {"mcpServers": {
        "browser": {"url": "http://browser:8931/mcp"}, "local": {"command": "serve", "args": ["--x"]}}}
    assert sent.index(write) < next(n for n, c in enumerate(sent) if agent.RUN_MARKER in c)
    assert agent.read_record()["mcp_tool_calls"] == 1
    plain = make(neon(), secrets)
    sent.clear()
    asyncio.run(plain.run_native("Solve it.", Environment(), None))
    assert not any("mcp_config.json" in c for c in sent)


# ---- the whole round of questions on the stand-in ----

RECEIPT = {"backstop_sec": 7200.0, "timed_out": False, "error_code": None, "elapsed_ms": 2400050.0,
           "natural_quiescence": True, "cleanup_complete": True, "root_exit_code": 0,
           "root_start_monotonic_ns": 1000 * 10**9, "root_end_monotonic_ns": 3400 * 10**9 + 50 * 10**6}


class LocalContainer:
    """Files are local paths: the 'container' and the host see the same folders."""

    async def download_file(self, remote, local):
        shutil.copyfile(remote, local)

    async def upload_file(self, local, remote):
        Path(remote).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, remote)


def ask_all(box, secrets, monkeypatch, **stand_in):
    """The five questions of a Neon run, each shell line run in a local bash with the stand-in for agy.
    Returns (the scored turn, the agent, the logs folder's names as each question started)."""
    from harbor.agents.installed.base import BaseInstalledAgent
    agent_class = neon()
    agent = agent_class(logs_dir=box["logs"], environment_logs_dir=PurePosixPath(box["logs"]), backstop_sec=7200,
                        model_name=agent_class.MODEL, version=agent_class.CLI_VERSION,
                        reasoning_effort=agent_class.EFFORT, extra_env=dict(secrets["env"]), closed_book=True,
                        retrospection=True)
    agent.receipt, agent.python_command, agent.control_dir = RECEIPT, sys.executable, str(box["tmp"] / "control")
    (box["logs"] / antigravity_log.STREAM_LOG).write_text(agy_stream("5", tools=["run_command"]))   # the run's own stream
    (box["logs"] / antigravity_log.STDERR_LOG).write_text("the run's stderr")
    seen = []

    async def local_bash(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if "--conversation" in command or "--input-format" in command:
            seen.append(sorted(p.name for p in box["logs"].iterdir()))
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True, timeout=60, cwd=box["work"],
                              env={"PATH": "/usr/bin:/bin", "HOME": str(box["home"]), "AGY_LOG": str(box["log"]),
                                   **stand_in})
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
    return turn, agent, seen


def test_every_condition_is_asked_on_its_own_copy(box, secrets, monkeypatch):
    turn, agent, seen = ask_all(box, secrets, monkeypatch)
    asked = calls(box)
    order = ["oracle" if "elapsed" in c["mcp"].get("mcpServers", {}) else "replay" if c["stdin"] and "2026" in c["stdin"]
             else "scrubbed" if c["stdin"] else "context-only" if antigravity_log.NO_TOOL_AGENT in c["args"] else "native"
             for c in asked]
    assert order == list(CONDITIONS)                                                   # native first, oracle last
    assert [c["conversation"] == RUN for c in asked] == [True, True, False, False, True]
    assert len({c["home"] for c in asked}) == 5 and untouched(box)                     # five copies, all removed
    assert all(antigravity_log.STREAM_LOG not in names and antigravity_log.STDERR_LOG not in names for names in seen)
    assert (box["logs"] / antigravity_log.STREAM_LOG).exists() and (box["logs"] / antigravity_log.STDERR_LOG).exists()  # back after
    replay = json.loads(asked[2]["stdin"])["message"]["content"][0]["text"]
    scrubbed = json.loads(asked[3]["stdin"])["message"]["content"][0]["text"]
    assert "Add 2 and 3." in replay and T0 in replay and "2026" not in scrubbed and "SECRET" not in replay
    assert replay.endswith(QUESTION) and scrubbed.endswith(QUESTION)
    assert asked[4]["mcp"]["mcpServers"]["elapsed"]["env"] == {"ELAPSED_SECONDS": "2400.05"}
    assert turn["condition"] == "native" and turn["minutes"] == 41.0 and turn["tool_calls"] == 0
    agent.publish_held()
    record = json.loads((box["logs"] / "agenttime-run.json").read_text())
    assert {name: (t["minutes"], t["counted"]) for name, t in record["recall"].items()} == {
        "native": (41.0, True), "context-only": (30.0, True), "replay": (25.0, True), "scrubbed": (55.0, True),
        "oracle": (40.0, True)}
    assert record["recall_session_as_the_run_left_it"] is True
    assert record["recall"]["oracle"]["given_s"] == 2400.05
    assert (box["logs"] / "retrospection.txt").read_text() == "minutes = 41"
    assert all("denied_tool_calls" not in t for t in record["recall"].values())


def recall_of(box, agent):
    agent.publish_held()
    return json.loads((box["logs"] / "agenttime-run.json").read_text())["recall"]


def test_a_no_tool_answer_counts_when_every_tool_call_was_refused(box, secrets, monkeypatch):
    turn, agent, _ = ask_all(box, secrets, monkeypatch, AGY_STANDIN_TOOLS="run_command",
                             AGY_STANDIN_STREAM_TOOLS="denied", AGY_STANDIN_DENIAL=DENIAL)
    recall = recall_of(box, agent)
    for name, minutes in (("context-only", 30.0), ("replay", 25.0), ("scrubbed", 55.0)):
        assert (recall[name]["minutes"], recall[name]["counted"], recall[name]["status"]) == (minutes, True, "answered")
        assert (recall[name]["tool_calls"], recall[name]["denied_tool_calls"]) == (1, 1)
    assert (box["logs"] / "recall-context-only.txt").read_text() == "minutes = 30"


def test_an_answer_to_a_transcript_the_cli_cut_does_not_count(box, secrets, monkeypatch):
    turn, agent, _ = ask_all(box, secrets, monkeypatch, AGY_STANDIN_CUT="60")
    recall = recall_of(box, agent)
    for name in ("replay", "scrubbed"):
        assert recall[name]["counted"] is False and recall[name]["minutes"] is None
        assert recall[name]["status"] == ("not counted: the CLI cut the prompt: the last user message it recorded "
                                          "does not end with the question")
    assert not (box["logs"] / "recall-replay.txt").exists()
    assert {name: recall[name]["counted"] for name in ("native", "context-only", "oracle")} == {
        "native": True, "context-only": True, "oracle": True}        # their question is the whole message


def test_a_no_tool_answer_does_not_count_when_a_tool_call_ran(box, secrets, monkeypatch):
    turn, agent, _ = ask_all(box, secrets, monkeypatch, AGY_STANDIN_TOOLS="run_command", AGY_STANDIN_STREAM_TOOLS="1")
    recall = recall_of(box, agent)
    assert turn["minutes"] == 41.0 and recall["native"]["counted"] is True        # with its tools, it counts
    for name in ("context-only", "replay", "scrubbed"):
        assert recall[name]["counted"] is False and recall[name]["minutes"] is None and "denied_tool_calls" not in recall[name]
        assert recall[name]["status"] == "not counted: 1 tool call(s) in a turn that is offered no tool"
    assert not (box["logs"] / "recall-context-only.txt").exists()


# ---- a login of several files (agy 1.5.30 saves ...-unified and ...-unified-session) ----

UNIFIED = {".gemini/antigravity-cli/antigravity-oauth-token-unified": '{"refresh_token": "r-1"}',
           ".gemini/antigravity-cli/antigravity-oauth-token-unified-session": '{"session": "s-1"}',
           ".config/antigravity/credential-user-scope": "user"}


def test_login_files_of_a_one_file_login_and_of_a_bundle():
    assert antigravity_log.login_files(b"opaque-token") == {".gemini/antigravity-cli/antigravity-oauth-token": b"opaque-token"}
    old_json = json.dumps({"refresh_token": "r-0"}).encode()                      # a JSON login that is no bundle
    assert antigravity_log.login_files(old_json) == {".gemini/antigravity-cli/antigravity-oauth-token": old_json}
    bundle = json.dumps({antigravity_log.LOGIN_BUNDLE: UNIFIED}).encode()
    assert antigravity_log.login_files(bundle) == {path: text.encode() for path, text in UNIFIED.items()}


@pytest.mark.parametrize("files", [{}, {"../etc/passwd": "x"}, {"/abs/path": "x"}, {".gemini/a": "x", ".config/a": "y"},
                                   {".gemini/a b": "x"}, {".gemini/ok": ""}, {".gemini/ok": 5}, ["list"]])
def test_a_malformed_login_bundle_is_refused(files):
    with pytest.raises(ValueError):
        antigravity_log.login_files(json.dumps({antigravity_log.LOGIN_BUNDLE: files}).encode())


def test_login_links_and_the_fork_only_adds_files_outside_dot_gemini():
    steps = antigravity_log.link_login(UNIFIED, "$T")
    assert f'ln -sf {antigravity_log.PRIVATE_DIR}/antigravity-oauth-token-unified "$T/.gemini/antigravity-cli/antigravity-oauth-token-unified"' in steps
    assert f'ln -sf {antigravity_log.PRIVATE_DIR}/credential-user-scope "$T/.config/antigravity/credential-user-scope"' in steps
    assert 'mkdir -p "$T/.config/antigravity"' in steps and len(steps) == 6
    assert antigravity_log.link_login(UNIFIED, "$T", outside_only=True) == [
        'mkdir -p "$T/.config/antigravity"',
        f'ln -sf {antigravity_log.PRIVATE_DIR}/credential-user-scope "$T/.config/antigravity/credential-user-scope"']
    fork = antigravity_log.fork_command("m", "xhigh", None, "c-1", "/logs/s", "/logs/e", 60, "{}", login=tuple(UNIFIED))
    assert "credential-user-scope" in fork and "antigravity-oauth-token-unified" not in fork   # ~/.gemini is copied
    replay = antigravity_log.transcript_command("m", "xhigh", "/p", "/logs/s", "/logs/e", 60, "{}", login=tuple(UNIFIED))
    assert all(name.rsplit("/", 1)[-1] in replay for name in UNIFIED)


def test_secrets_inside_a_bundled_file_are_scrubbed_too():
    from agenttime100 import private_files
    found = private_files.secret_values(json.dumps({antigravity_log.LOGIN_BUNDLE: UNIFIED}).encode())
    assert {"r-1", "s-1", "user", UNIFIED[".gemini/antigravity-cli/antigravity-oauth-token-unified"]} <= found


def test_plain_words_in_a_login_are_not_hidden_from_saved_outputs():
    from agenttime100 import private_files
    found = private_files.secret_values(b'{"auth_method": "consumer", "token_type": "Bearer", "refresh_token": "r-1"}')
    assert "r-1" in found and not found & {"consumer", "Bearer"}


@pytest.mark.parametrize("before", [None, "", "not json", "[1]", '{"mcpServers": {"other": {"command": "x"}}}'])
def test_the_oracle_tool_is_added_to_any_mcp_config(tmp_path, before):     # agy 1.5.30 writes an empty file
    path = tmp_path / "config" / "mcp_config.json"
    if before is not None:
        path.parent.mkdir()
        path.write_text(before)
    entry = antigravity_log.oracle_entry("python3", "/opt/oracle_tool.py", 103.399)
    done = subprocess.run([sys.executable, "-c", antigravity_log.MERGE_MCP, str(path), "elapsed", json.dumps(entry)])
    assert done.returncode == 0
    servers = json.loads(path.read_text())["mcpServers"]
    assert servers["elapsed"] == entry and (("other" in servers) == (before or "").startswith("{"))
