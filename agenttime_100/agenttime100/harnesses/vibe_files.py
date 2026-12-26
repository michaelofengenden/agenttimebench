"""Reads what Mistral Vibe 3.2.9 leaves on disk, in the task container, with the package's own Python.

    python3.13 -I vibe_files.py end EXIT_CODE EXPORT_JSON      the run's last log line, from Vibe's own export
    python3.13 -I vibe_files.py sessions STORE OUT             every session in STORE as OUT/<session id>.jsonl

Vibe keeps a session as a folder: CURRENT names a generation, its manifest names pieces of two lists. The "checkpoint"
is what the model is sent (after a compaction only the summary and what follows it), the "projection" is every entry
since the start (what --output streaming prints, a subagent's own calls in the subagent's session). A session file here
has one line per item, in order:
  {"type": "session", "id", "start_time", "compactions"}
  {"type": "call", "id", "name", "input"}           every tool call, also those made inside run_typescript
  {"type": "earlier", "entry"}                      of a compacted session, each entry before its last compaction
  {"type": "message", "message", "source"}          the conversation as the model has it
"""
import glob
import gzip
import json
import os
import sys

EXPORT = ("outcome", "stop_reason", "error", "session_id", "usage", "steps", "started_at", "ended_at", "exit_code", "warnings")
SUBAGENT = ("session_id", "agent_name", "status", "usage", "steps")
CLOCK_INPUT = "deadline_unix_ms"            # Vibe's own addition to a wait: the model neither wrote it nor sees it


def end_line(exit_code, path):
    try:
        with open(path) as handle:
            export = json.load(handle)
        kept = {name: export.get(name) for name in EXPORT}
        kept["subagents"] = [{name: one.get(name) for name in SUBAGENT} for one in export.get("subagents") or []]
    except (OSError, ValueError, AttributeError):
        kept = None                         # Vibe could not start, or was killed
    return {"type": "vibe.end", "exit": int(exit_code), "export": kept}


def read(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    with gzip.open(path + ".gz", "rt", encoding="utf-8") as handle:
        return handle.read()


def manifest(folder):
    generation = json.loads(read(f"{folder}/CURRENT"))["generation"]
    return generation, json.loads(read(f"{folder}/generations/{generation}/manifest.json"))


def items(folder, part):
    """The list kept in a manifest's part: the pieces joined, each one or more JSON arrays."""
    text = "".join(read(f"{folder}/chunks/{name}.json") for name in part["chunks"]).strip()
    decoder, found, at = json.JSONDecoder(), [], 0
    while at < len(text):
        value, at = decoder.raw_decode(text, at)
        found += value if isinstance(value, list) else [value]
        while at < len(text) and text[at].isspace():
            at += 1
    return found


def session(folder):
    """The lines of one session's file."""
    generation, parts = manifest(folder)
    head = json.loads(read(f"{folder}/generations/{generation}/{parts['checkpoint']['path']}"))
    entries, messages = items(folder, parts["projection_state"]), items(folder, parts["checkpoint"])
    start = min((e["createdAt"] for e in entries if isinstance(e.get("createdAt"), int)), default=None)
    lines = [{"type": "session", "id": parts["session_id"], "start_time": start,
              "compactions": head.get("compaction_count") or 0}]
    for entry in entries:
        detail = entry.get("detail")
        if entry.get("type") == "effect" and isinstance(detail, dict):
            if isinstance(detail.get("input"), dict):
                detail["input"].pop(CLOCK_INPUT, None)
            lines.append({"type": "call", "id": entry.get("toolCallId") or entry.get("id"), "name": detail.get("toolName"),
                          "input": detail.get("input")})
    compacted = [n for n, e in enumerate(entries) if e.get("type") == "checkpoint" and e.get("kind") == "compaction"]
    if compacted and lines[0]["compactions"]:
        lines += [{"type": "earlier", "entry": entry} for entry in entries[:compacted[-1]]]
    lines += [{"type": "message", "message": one["message"], "source": one.get("source")} for one in messages]
    return lines


def main(argv):
    if argv[0] == "end":
        print(json.dumps(end_line(argv[1], argv[2]), ensure_ascii=False))
        return 0
    folders = sorted(path[:-len("/CURRENT")] for path in glob.glob(glob.escape(argv[1]) + "/*/CURRENT"))
    os.makedirs(argv[2], exist_ok=True)
    for folder in folders:
        try:
            lines = session(folder)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"{os.path.basename(folder)}: {type(error).__name__}", file=sys.stderr)
            continue
        with open(f"{argv[2]}/{lines[0]['id']}.jsonl", "w", encoding="utf-8") as handle:
            handle.writelines(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
