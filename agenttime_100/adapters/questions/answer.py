"""Save the agent's final message for the question judge. Copied into each question task as tests/answer.py and run by
tests/test.sh in the task container after the run:

    python3 /tests/answer.py /logs/agent /logs/verifier/answer.txt

Only a completed turn's final message is an answer, by the supervisor's own end rule:
Claude Code (stream-json in claude-code.txt): the result text, when the last event is a result with subtype success
and is_error false. Codex (--json in codex.txt): the turn's last completed agent_message, when the last event is
turn.completed and no turn.failed or error event came before it. A progress message of a turn that failed or was cut
is not an answer. Nothing is graded here; adapters/questions/judge.py grades later, by this same rule.
Standard library only (the image is plain Ubuntu with python3).
"""
import json
from pathlib import Path
import sys

LOGS = ("claude-code.txt", "codex.txt")


def _events(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def final_message(log_name, text):
    """The agent's final message in one CLI log, or None when its turn did not complete successfully."""
    events = [event for event in _events(text) if isinstance(event.get("type"), str)]
    if not events:
        return None
    last = events[-1]
    if log_name == "claude-code.txt":
        if (last["type"] == "result" and last.get("subtype") == "success" and last.get("is_error") is False
                and isinstance(last.get("result"), str)):
            return last["result"]
        return None
    if last["type"] != "turn.completed" or any(event["type"] in ("turn.failed", "error") for event in events):
        return None
    found = None
    for event in events:
        item = event.get("item")
        if event["type"] == "turn.started":
            found = None
        elif (event["type"] == "item.completed" and isinstance(item, dict)
                and item.get("type") == "agent_message" and isinstance(item.get("text"), str)):
            found = item["text"]
    return found


def main(argv=None):
    agent_dir, out = (argv if argv is not None else sys.argv[1:])[:2]
    found = None
    for name in LOGS:
        path = Path(agent_dir) / name
        if path.is_file():
            found = final_message(name, path.read_text(errors="replace"))
            if found is not None:
                break
    if found is not None:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(found)
    print("answer saved" if found is not None else "no final message found")


if __name__ == "__main__":
    main()
