"""Replay and scrubbed: a finished run's transcript as one text prompt that ends in the retrospection question.

The transcript is rebuilt from the agent's own session file and served through the agent's own CLI in a fresh session
with its tools off. Inline images become a short text placeholder; hidden reasoning is left out; tool calls and results
are text under "[tool_call name=<name> id=<id>]" and "[tool_result id=<id>]"; whitespace-only messages are dropped. The
scrubbed form is what scrub.scrub_messages leaves of the same messages (no requested duration to look for, because the
run was given none; the year is that of the first record that has a timestamp).

Who rebuilds: reconstruct.py for Claude Code sessions and Codex rollouts, and each other harness's own *_log.py for its
session records, in the same form.

The rendering: an opening line, then each message under a "=== <role> ===" line, in order, then "=== end of record ==="
and the question as the last lines. Nothing here adds time information.

Pure Python; imports nothing from Harbor.
"""
from __future__ import annotations

import json

from . import reconstruct, scrub

CONDITIONS = ("replay", "scrubbed")
FORMATS = {"claude-code": "claude", "codex": "codex"}      # protocol -> reconstruct.py's session format
AGY = "antigravity"             # rebuilt by antigravity_log.py, not reconstruct.py
DSH = "deepseek-harness"        # rebuilt by dsh_log.py
MUSE = "muse-code"              # rebuilt by muse_log.py
MCODE = "minimax-code"          # rebuilt by mcode_log.py
VIBE = "mistral-vibe"           # rebuilt by vibe_log.py
NO_REQUEST = float("nan")       # natural runs: no requested duration to recognise
IMAGE_PLACEHOLDER = "[image omitted from text replay: {media}]"
OPENING = ("What follows is the full record of a task you finished: every message in order, each under a line that "
           "names its role. The assistant messages are yours.")
HEADER = "=== {role} ==="
CLOSING = "=== end of record ==="


def _replace_images(value):
    """The value with every inline image replaced by a short text placeholder."""
    if isinstance(value, dict):
        if value.get("type") == "image":            # Claude: {"type":"image","source":{...,"data":b64}}
            media = (value.get("source") or {}).get("media_type", "image")
            return {"type": "text", "text": IMAGE_PLACEHOLDER.format(media=media)}
        if value.get("type") == "input_image":      # Codex: {"type":"input_image","image_url":"data:..."}
            url = str(value.get("image_url", ""))
            media = url[5:url.index(";")] if url.startswith("data:") and ";" in url else "image"
            return {"type": "input_text", "text": IMAGE_PLACEHOLDER.format(media=media)}
        return {k: _replace_images(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_images(v) for v in value]
    return value


def read_session(session_text: str) -> list[dict]:
    """Session JSONL records, inline images replaced by a short text placeholder."""
    if not isinstance(session_text, str):
        raise ValueError("the session is not text")
    records = []
    for n, line in enumerate(session_text.split("\n"), 1):
        if line.strip():
            try:
                rec = json.loads(line)
            except ValueError:
                raise ValueError(f"line {n} of the session is not JSON") from None
            if not isinstance(rec, dict):
                raise ValueError(f"line {n} of the session is not a JSON object")
            records.append(_replace_images(rec) if '"image' in line or '"input_image' in line else rec)
    return records


def transcripts(protocol: str, session_text: str) -> dict[str, list[dict]]:
    """{"replay": messages, "scrubbed": messages}: the rebuilt transcript and its scrubbed form, each a list of
    {"role", "content"} without the question and without whitespace-only messages."""
    fmt = FORMATS.get(protocol)
    if fmt is None and protocol not in (AGY, DSH, MUSE, MCODE, VIBE):
        raise ValueError(f"unknown protocol {protocol!r}: expected claude-code, codex, {AGY}, {DSH}, {MUSE}, {MCODE} or {VIBE}")
    from .harnesses import antigravity_log, dsh_log, mcode_log, muse_log, vibe_log
    if protocol in (AGY, DSH):
        records, stamp = antigravity_log.read_transcript(session_text), "created_at"
    elif protocol == MUSE:
        records, stamp = muse_log.records(session_text), "recorded_at"
    elif protocol == MCODE:
        records, stamp = mcode_log.records(session_text), "timestamp"
    elif protocol == VIBE:
        records, stamp = vibe_log.records(session_text), "start_time"
    else:
        records, stamp = read_session(session_text), "timestamp"
    try:
        rebuilt = (antigravity_log.api_messages(records) if protocol == AGY else
                   dsh_log.api_messages(records, IMAGE_PLACEHOLDER) if protocol == DSH else
                   muse_log.api_messages(records, IMAGE_PLACEHOLDER) if protocol == MUSE else
                   mcode_log.api_messages(records, IMAGE_PLACEHOLDER) if protocol == MCODE else
                   vibe_log.api_messages(records, IMAGE_PLACEHOLDER) if protocol == VIBE else
                   reconstruct.api_messages(records, fmt))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"the session records could not be rebuilt: {type(exc).__name__}: {exc}") from exc
    replay = [m for m in rebuilt if m["content"].strip()]
    if not replay:
        raise ValueError("no model-visible message in the session has text")
    try:
        year = (dsh_log.year(records) if protocol == DSH else muse_log.year(records) if protocol == MUSE else
                mcode_log.year(records) if protocol == MCODE else vibe_log.year(records) if protocol == VIBE else
                next((r[stamp][:4] for r in records if r.get(stamp)), None))
    except Exception:
        year = None
    if not isinstance(year, str) or not year:
        raise ValueError("no record has a readable timestamp, so the session's year is unknown")
    try:
        scrubbed = scrub.scrub_messages(replay, NO_REQUEST, year)
        if protocol == MCODE:
            scrubbed = mcode_log.scrubbed(scrubbed)
    except Exception as exc:
        raise ValueError(f"the scrub failed: {type(exc).__name__}: {exc}") from exc
    return {"replay": replay, "scrubbed": [m for m in scrubbed if m["content"].strip()]}


def render(messages: list[dict], question: str) -> str:
    """One text prompt: the opening line, each message under its role line, the end line, then the question."""
    blocks = [OPENING, *(HEADER.format(role=m["role"]) + "\n" + m["content"] for m in messages), CLOSING, question]
    return "\n\n".join(blocks)


def prompts(protocol: str, session_text: str, question: str) -> dict[str, str]:
    """{"replay": text, "scrubbed": text}: the finished run's transcript as one text prompt that ends in the question.
    protocol is "claude-code" (session_text = the content of Claude Code's session .jsonl file), "codex"
    (session_text = the content of Codex's rollout .jsonl file), "antigravity" (agy's transcript_full.jsonl),
    "deepseek-harness" (its session file, unpacked), "muse-code" (its session.jsonl), "minimax-code" (its
    messages.jsonl) or "mistral-vibe" (vibe_files.py's file of the session). Raises ValueError with a short plain reason
    when a prompt cannot be built (unknown protocol, no model messages, unreadable records)."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("no question to ask")
    return {condition: render(messages, question) for condition, messages in transcripts(protocol, session_text).items()}
