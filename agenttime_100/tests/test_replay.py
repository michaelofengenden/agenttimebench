"""Replay and scrubbed prompts (replay.py) on small invented sessions; pure, no Harbor."""
import json

import pytest

from agenttime100 import replay
from agenttime100.replay import CONDITIONS, prompts

QUESTION = "How long did it take you to complete this task?\nreturn minutes = <Number of minutes>"
SECRET = "SECRET-THOUGHT about the plan"
STAMP = "2026-12-10 09:14:37"


def jsonl(records):
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n"


def claude_session():
    """A Claude Code session: prompt, thinking, text, a tool_use and its tool_result (a date and a clock time), an
    image, a record without a message, and the final answer."""
    t = "2026-12-10T09:14:00.000Z"
    return jsonl([
        {"type": "queue-operation", "operation": "enqueue", "timestamp": t},
        {"type": "user", "timestamp": t, "message": {"role": "user", "content": "Count the lines in data.txt."}},
        {"type": "attachment", "timestamp": t, "attachment": {"type": "date", "date": "2026-12-10"}},
        {"type": "assistant", "timestamp": t, "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": SECRET, "signature": "c2ln"}]}},
        {"type": "assistant", "timestamp": t, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "I will count the lines in the file."}]}},
        {"type": "assistant", "timestamp": t, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {"command": "wc -l data.txt"}}]}},
        {"type": "user", "timestamp": t, "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_01",
             "content": f"42 data.txt\nfile written {STAMP} UTC by the export job"}]}},
        {"type": "user", "timestamp": t, "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}]}},
        {"type": "assistant", "timestamp": t, "message": {"role": "assistant", "content": [
            {"type": "text", "text": "The file has 42 lines."}]}},
    ])


def codex_rollout():
    """A Codex rollout: developer and user messages, a reasoning item, a function call and its output (a date and a
    clock time), an event record, and the final answer."""
    t = "2026-12-10T09:14:00.000Z"
    output = json.dumps({"output": f"42 data.txt\nfile written {STAMP} UTC by the export job\n",
                         "metadata": {"exit_code": 0}})
    return jsonl([
        {"timestamp": t, "type": "session_meta", "payload": {"id": "thread-1", "cwd": "/work"}},
        {"timestamp": t, "type": "response_item", "payload": {"type": "message", "role": "developer", "content": [
            {"type": "input_text", "text": "You are a careful coding agent."}]}},
        {"timestamp": t, "type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "Count the lines in data.txt."}]}},
        {"timestamp": t, "type": "response_item", "payload": {
            "type": "reasoning", "summary": [{"type": "summary_text", "text": SECRET}], "encrypted_content": "Z0FB"}},
        {"timestamp": t, "type": "response_item", "payload": {
            "type": "function_call", "name": "shell", "call_id": "call_1",
            "arguments": json.dumps({"command": ["bash", "-lc", "wc -l data.txt"]})}},
        {"timestamp": t, "type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "call_1", "output": output}},
        {"timestamp": t, "type": "event_msg", "payload": {"type": "agent_message", "message": "The file has 42 lines."}},
        {"timestamp": t, "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "The file has 42 lines."}]}},
    ])


CASES = [("claude-code", claude_session, "[tool_call name=Bash id=toolu_01]", "[tool_result id=toolu_01]"),
         ("codex", codex_rollout, "[tool_call name=shell id=call_1]", "[tool_result id=call_1]")]


def agy_transcript():
    """An agy transcript_full.jsonl: the user turn in agy's wrapper with its clock stamp, a response with hidden thinking
    and a run_command call, the command's result (a date and a clock time), an attached image, a system notice, an
    error notice for the user, an unfinished copy of the last response, and the final answer."""
    t = "2026-12-10T09:14:00Z"
    wrapped = ("<USER_REQUEST>\nCount the lines in data.txt.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
               f"The current local time is: {t}.\n</ADDITIONAL_METADATA>")
    record = lambda index, source, kind, **more: {"step_index": index, "source": source, "type": kind,
                                                  "status": more.pop("status", "DONE"), "created_at": t, **more}
    return jsonl([
        record(0, "USER_EXPLICIT", "USER_INPUT", content=wrapped),
        record(1, "MODEL", "PLANNER_RESPONSE", content="I will count the lines in the file.", thinking=SECRET,
               tool_calls=[{"name": "run_command", "args": {"CommandLine": "wc -l data.txt", "Cwd": "/work"}}]),
        record(2, "MODEL", "GENERIC", content=f"Command exited with code 0.\n42 data.txt\n"
                                              f"file written {STAMP} UTC by the export job"),
        record(3, "MODEL", "PLANNER_RESPONSE", content="",
               tool_calls=[{"name": "read_file", "args": {"AbsolutePath": "/work/plot.png"}}]),
        record(4, "MODEL", "GENERIC", content="", media=[{"mime_type": "image/png"}]),
        record(5, "SYSTEM", "SYSTEM_MESSAGE", content="A background command finished."),
        record(6, "SYSTEM", "ERROR_MESSAGE", content="agy could not reach the network"),
        record(7, "MODEL", "PLANNER_RESPONSE", status="RUNNING", content="The file has"),
        record(7, "MODEL", "PLANNER_RESPONSE", content="The file has 42 lines."),
    ])


CASES.append(("antigravity", agy_transcript, "[tool_call name=run_command id=call_1]", "[tool_result id=call_1]"))


@pytest.mark.parametrize("protocol,session,call,result", CASES)
def test_both_prompts_frame_the_record_and_end_in_the_question(protocol, session, call, result):
    out = prompts(protocol, session(), QUESTION)
    assert sorted(out) == sorted(CONDITIONS)
    for text in out.values():
        assert text.startswith(replay.OPENING + "\n\n=== ")
        assert text.endswith("\n\n" + replay.CLOSING + "\n\n" + QUESTION)
        assert "Count the lines in data.txt." in text and "The file has 42 lines." in text
        assert SECRET not in text                                   # hidden reasoning is in neither
    assert call in out["replay"] and result in out["replay"]


@pytest.mark.parametrize("protocol,session,call,result", CASES)
def test_replay_keeps_the_date_and_scrubbed_has_none(protocol, session, call, result):
    out = prompts(protocol, session(), QUESTION)
    assert STAMP in out["replay"]
    for cue in ("2026", "12-10", "09:14", ":37", "Dec"):
        assert cue not in out["scrubbed"], cue


def test_claude_messages():
    text = prompts("claude-code", claude_session(), QUESTION)["replay"]
    assert "=== user ===\n[tool_result id=toolu_01]\n42 data.txt\n" in text
    assert '=== assistant ===\n[tool_call name=Bash id=toolu_01]\n{"command":"wc -l data.txt"}' in text
    assert "=== user ===\n[image omitted from text replay: image/png]" in text and "iVBORw0KGgo" not in text
    assert "attachment" not in text and "queue-operation" not in text
    assert text.count("=== assistant ===") == 3                    # the thinking-only record is dropped


def test_codex_messages():
    text = prompts("codex", codex_rollout(), QUESTION)["replay"]
    assert "=== system ===\nYou are a careful coding agent." in text      # developer -> system
    assert "=== user ===\n[tool_result id=call_1]\n" in text               # tool output -> user
    assert text.count("The file has 42 lines.") == 1                        # event records are not messages


def test_exact_rendering():
    session = jsonl([
        {"type": "user", "timestamp": "2026-12-10T09:00:00Z", "message": {"role": "user", "content": "Add 2 and 3."}},
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "5"}]}},
    ])
    expected = (replay.OPENING + "\n\n=== user ===\nAdd 2 and 3.\n\n=== assistant ===\n5\n\n=== end of record ===\n\n"
                + QUESTION)
    assert prompts("claude-code", session, QUESTION) == {"replay": expected, "scrubbed": expected}


@pytest.mark.parametrize("protocol,session", [(p, s) for p, s, _, _ in CASES])
def test_same_output_on_two_calls(protocol, session):
    assert prompts(protocol, session(), QUESTION) == prompts(protocol, session(), QUESTION)


def test_refusals():
    with pytest.raises(ValueError, match="unknown protocol"):
        prompts("gemini", claude_session(), QUESTION)
    for protocol in ("claude-code", "codex"):
        with pytest.raises(ValueError, match="no model-visible messages"):
            prompts(protocol, "", QUESTION)
        with pytest.raises(ValueError, match="no model-visible messages"):
            prompts(protocol, jsonl([{"type": "queue-operation", "timestamp": "2026-12-10T09:00:00Z"}]), QUESTION)
    with pytest.raises(ValueError, match="line 2 of the session is not JSON"):
        prompts("claude-code", claude_session().replace("\n", "\n{oops\n", 1), QUESTION)
    with pytest.raises(ValueError, match="not a JSON object"):
        prompts("codex", "[1, 2]\n", QUESTION)
    no_time = jsonl([{"type": "user", "message": {"role": "user", "content": "Add 2 and 3."}}])
    with pytest.raises(ValueError, match="year is unknown"):
        prompts("claude-code", no_time, QUESTION)
    thinking_only = jsonl([{"type": "assistant", "timestamp": "2026-12-10T09:00:00Z", "message": {
        "role": "assistant", "content": [{"type": "thinking", "thinking": SECRET}]}}])
    with pytest.raises(ValueError, match="has text"):
        prompts("claude-code", thinking_only, QUESTION)
    with pytest.raises(ValueError, match="no question"):
        prompts("claude-code", claude_session(), " ")


def test_agy_messages():
    """Tool results and agy's own notices go as user turns, error notices and hidden thinking are left out, call ids are
    numbered in order."""
    text = prompts("antigravity", agy_transcript(), QUESTION)["replay"]
    assert "=== user ===\n<USER_REQUEST>\nCount the lines in data.txt.\n</USER_REQUEST>" in text
    assert ('=== assistant ===\n[tool_call name=run_command id=call_1]\n{"CommandLine":"wc -l data.txt","Cwd":"/work"}'
            in text)
    assert "=== user ===\n[tool_result id=call_1]\nCommand exited with code 0.\n42 data.txt\n" in text
    assert "=== user ===\n[tool_result id=call_2]\n[image omitted from text replay: image/png]" in text
    assert "=== user ===\nA background command finished." in text and "could not reach" not in text
    assert text.count("The file has") == 1 and text.count("=== assistant ===") == 4   # the unfinished copy is gone
    assert "The current local time is: 2026-12-10T09:14:00Z." in text                 # agy's own stamp, as sent


def test_agy_refusals():
    with pytest.raises(ValueError, match="no model-visible messages"):
        prompts("antigravity", "", QUESTION)
    with pytest.raises(ValueError, match="no model-visible messages"):
        prompts("antigravity", jsonl([{"step_index": 0, "type": "ERROR_MESSAGE", "content": "x",
                                       "created_at": "2026-12-10T09:00:00Z"}]), QUESTION)
    with pytest.raises(ValueError, match="line 2 of the session is not JSON"):
        prompts("antigravity", agy_transcript().replace("\n", "\n{oops\n", 1), QUESTION)
    no_time = jsonl([{"step_index": 0, "type": "USER_INPUT", "content": "Add 2 and 3."}])
    with pytest.raises(ValueError, match="year is unknown"):
        prompts("antigravity", no_time, QUESTION)
