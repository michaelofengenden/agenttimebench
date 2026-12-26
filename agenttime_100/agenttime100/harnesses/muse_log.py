"""Muse Code (`muse`, Meta's own agent) on an OpenRouter key: its settings, its commands and the rules that read its
output. muse.py runs it in a task container, forecast.py on the host.

What Muse Code 1.4.28 does (its help, its docs and live checks):
- `muse exec --json --prompt-file FILE` runs one task and prints one record per line; run.terminal.completed or
  run.terminal.failed comes last, and the exit code is 0 only after the first. The prompt file must be a plain file.
  In a git repository a session.workspace_branch.observed record can follow it.
- One static binary serves glibc and musl images.
- `--session-id ID` continues a session in place and there is no fork, so each question gets a copy of Muse's own
  folders through XDG_DATA_HOME and XDG_CONFIG_HOME, and the run's session is never written to.
- A session is sessions/YYYY/MM/DD/<id>/session.jsonl in Muse's data folder; a subagent's is in subagent/ beside it.
- Each time the agent wants to stop, Muse asks the same model, at high effort, whether something is left to do, and
  may send the agent on ("goal reminder"). A run's end is the end of that.
- When a background command is still running at the end, Muse waits about 10 s for it: if it finishes, the agent gets
  its output and one more turn, else Muse stops it and exits.
- A request that fails with HTTP 429 or 502 is tried 10 times, with waits that grow to a minute.

muse_route.py stands between Muse and OpenRouter and holds the key.

Pure Python: nothing from Harbor is imported here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import shlex

from ..retrospection import EXIT_MARK, ORACLE_SERVER, QUESTION, seconds_text, time_limited

ROUTE_FILE, SETTINGS_FILE, KEY_FILE, PID_FILE = "muse_route.py", "muse-route.json", "muse-route.key", "muse-route.pid"
PORT = 18793
BASE_URL = f"http://127.0.0.1:{PORT}/api/v1"
OPENROUTER = "https://openrouter.ai/api/v1"
PROVIDER = {"only": ["meta"], "allow_fallbacks": False}       # Meta's own servers; Google's serve the model too
MUSE = '"$HOME/.local/bin/muse"'
DATA, CONFIG = '"${XDG_DATA_HOME:-$HOME/.local/share}/muse"', '"${XDG_CONFIG_HOME:-$HOME/.config}/muse"'
PRIVATE_DIR = "/tmp/agenttime-muse"     # 0700: the run's prompt file and the questions' copies
STREAM_LOG, STDERR_LOG = "muse.txt", "muse-stderr.txt"
SESSIONS_DIR = "muse-sessions"          # the run's session files (its subagents' too) in the agent logs
# Muse must be given a key; the real one is the relay's. The unset keeps Harbor's copies of it (pinned.extra_env) out
# of the agent's shells.
ENV = {"META_API_KEY": "unused", "MUSE_NO_AUTO_UPDATE": "1"}
START = "unset ${!AGENTTIME_SECRET_@}; export " + " ".join(f"{k}={v}" for k, v in ENV.items()) + "; "
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
CONTEXT, MAX_OUTPUT = 1_007_997, 128_000
WEB_TOOLS = ("web_search", "web_fetch")
NOT_ASKED = "agenttime-question-not-asked"
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,32}")


def checked_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("not a Muse session id")
    return value


# ---- settings ----

def catalog(model: str) -> dict:
    """The model list Muse asks Meta for at its start, with the one model. Its form is the list Meta sends, its
    limits those of Muse Ember 1.0's entry; OpenRouter gives 1.1 the same."""
    return {"object": "list", "data": [{"id": model, "object": "model", "created": 1796741635, "owned_by": "meta", "metadata": {
        "muse-code": {
            "name": model, "family": "avocado", "release_date": "2026-12-08", "is_hidden": False, "attachment": True,
            "reasoning": True, "temperature": False, "tool_call": True,
            "modalities": {"input": ["text", "image"], "output": ["text"]},
            "limit": {"context": CONTEXT, "output": MAX_OUTPUT},
            "options": {"reasoningEffort": "high", "forceReasoning": True, "include": ["reasoning.encrypted_content"],
                        "temperature": 0.9, "top_p": 0.9},
            "description": None, "variants": {effort: {"reasoningEffort": effort} for effort in EFFORTS}}}}]}


def route_settings(cli_model: str, model: str) -> dict:
    """What muse_route.py is told: Muse's and OpenRouter's names for the model, who serves it, and Muse's model list."""
    return {"models": {cli_model: model}, "provider": PROVIDER, "catalog": catalog(cli_model), "upstream": OPENROUTER}


def server_flag(name: str, config: dict) -> str:
    """One tool server. One that does not start ends the run at once (no work done, so the runner tries again)."""
    if not _SERVER.fullmatch(name):
        raise ValueError(f"Muse cannot name a tool server {name!r}")
    return f"mcpServers.{name}=" + json.dumps({**config, "mode": "required"})


def server_flags(servers) -> list[str]:
    """The task's own tool servers."""
    found = []
    for server in servers or []:
        if server.transport == "stdio":
            config = {"transport": "stdio", "command": server.command, "args": list(server.args or [])}
        elif server.transport == "streamable-http":
            config = {"transport": "streamable_http", "url": server.url}
        else:
            raise ValueError(f"Muse does not speak {server.transport!r} to a tool server")
        found.append(server_flag(server.name, config))
    return found


def oracle_flag(python: str, tool_path: str, seconds: float) -> str:
    """v1.1's elapsed server, for the oracle question. Muse takes no plain value in a server's env, so env(1) sets it."""
    return server_flag(ORACLE_SERVER, {"transport": "stdio", "command": "env", "args": [
        f"ELAPSED_SECONDS={seconds_text(seconds)}", python, tool_path]})


def flags(model: str, effort: str, base_url: str = BASE_URL, closed_book: bool = False, servers=(), oracle=None,
          no_tools: bool = False) -> list[str]:
    """Everything after `muse` but the session and the prompt file. closed_book: no web search or fetch, for the agent
    and its subagents alike. no_tools: no tool at all, so no tool server either."""
    if effort not in EFFORTS:
        raise ValueError(f"Muse has no effort {effort!r}")
    settings = ["telemetry.enabled=false"]
    if no_tools:
        settings.append("run.toolset=[]")
    else:
        settings += server_flags(servers) + ([oracle_flag(*oracle)] if oracle is not None else [])
    return ["exec", "--json", "--yolo", "--user-input-auto-resolve", "--model", model, "--reasoning-effort", effort,
            "--base-url", base_url, *(["--disable-web-tools"] if closed_book else []),
            *(part for setting in settings for part in ("-c", setting))]


# ---- commands ----

RUN_MARKER = f"{MUSE} exec --json "


def run_command(instruction: str, logs: str, options: list[str]) -> str:
    prompt = f"{PRIVATE_DIR}/prompt.txt"
    return (f"{START}mkdir -p {PRIVATE_DIR} && chmod 700 {PRIVATE_DIR} && printf %s {shlex.quote(instruction)} > {prompt} && "
            f"{MUSE} {shlex.join(options)} --prompt-file {prompt} </dev/null 2>{logs}/{STDERR_LOG} | tee {logs}/{STREAM_LOG}")


def question_command(stream: str, stderr: str, limit: int, options: list[str], session: str | None = None,
                     prompt_path: str | None = None) -> str:
    """One question in a folder of its own ($T, deleted after it), which holds everything Muse writes. With a session: a
    copy of the run's Muse folders, from the run's working folder, asked only when the copy holds that session. With a
    prompt_path: a new session in an empty folder that reads its prompt from that file."""
    if (session is None) == (prompt_path is None):
        raise ValueError("a question continues a session or reads a prompt file, never both or neither")
    setup = [f"mkdir -p {PRIVATE_DIR}", f"chmod 700 {PRIVATE_DIR}", f"T=$(mktemp -d {PRIVATE_DIR}/question-XXXXXX)",
             'mkdir "$T/data" "$T/config" "$T/work"']
    if session is not None:
        setup += [f'cp -a {DATA} "$T/data/muse"', f'{{ [ ! -d {CONFIG} ] || cp -a {CONFIG} "$T/config/muse"; }}',
                  f'[ -s "$T"/data/muse/sessions/*/*/*/{checked_id(session)}/session.jsonl ]',
                  f'printf %s {shlex.quote(QUESTION)} > "$T/prompt.txt"']
        prompt, resume = '"$T/prompt.txt"', f"--session-id {session} "
    else:
        setup.append('cd "$T/work"')
        prompt, resume = shlex.quote(prompt_path), ""
    folders = " ".join(f'XDG_{name}_HOME="$T/{name.lower()}"' for name in ("DATA", "CONFIG", "STATE", "CACHE"))
    return (f'{START}T=; ok=; {" && ".join([*setup, "ok=1"])}; if [ "$ok" = 1 ]; then {folders} {time_limited(limit)}{MUSE} '
            f"{shlex.join(options)} {resume}--prompt-file {prompt} </dev/null 2>{shlex.quote(stderr)} | tee "
            f"{shlex.quote(stream)}; echo {EXIT_MARK}${{PIPESTATUS[0]}}; else echo {NOT_ASKED}; fi; "
            'cd /; [ -n "$T" ] && rm -rf "$T"; true')


def relay_command(folder: str, python: str) -> str:
    """Root's: start the relay from folder and wait until it answers. The key file is its stdin and is gone before the
    agent starts. The relay ignores the ordinary stop signals, so an agent that ends its own programs by name does not
    end it too. python: a command, already quoted."""
    route, settings, key, pid = (f"{folder}/{name}" for name in (ROUTE_FILE, SETTINGS_FILE, KEY_FILE, PID_FILE))
    return (f'unset ${{!AGENTTIME_SECRET_@}}; (trap "" TERM HUP INT; exec {python} -I -B {route} {PORT} {settings} '
            f"<{key} >/dev/null 2>&1) & echo $! > {pid}; up=1; for i in $(seq 100); do "
            f"(exec 3<>/dev/tcp/127.0.0.1/{PORT}) 2>/dev/null && up=0 && break; sleep 0.2; done; rm -f {key}; exit $up")


def stop_relay_command(folder: str) -> str:
    return f"[ ! -s {folder}/{PID_FILE} ] || kill -9 $(cat {folder}/{PID_FILE}); rm -f {folder}/{PID_FILE} {folder}/{KEY_FILE}"


def find_session(session: str, mark: str) -> str:
    """Print the path of one session file after mark."""
    return (f"for s in {DATA}/sessions/*/*/*/{checked_id(session)}/session.jsonl; do "
            f'[ -s "$s" ] && echo {mark}"$s"; done; true')


def save_sessions(logs: str) -> str:
    """Every session file of the run, its subagents' too, in the agent logs under its own id."""
    return (f"mkdir -p {logs}/{SESSIONS_DIR}; shopt -s globstar nullglob; for s in {DATA}/sessions/**/session.jsonl; do "
            f'cp "$s" {logs}/{SESSIONS_DIR}/"$(basename "$(dirname "$s")")".jsonl; done; rm -rf {PRIVATE_DIR}; true')


# ---- reading the stream ----

def events(stream: str) -> list[dict]:
    """Muse's records among a log's lines; none in another CLI's log."""
    found = []
    for line in (stream or "").split("\n"):
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("payload_type"), str) and isinstance(event.get("payload"), dict):
                found.append(event)
    return found


def session_ids(stream: str) -> set:
    return {e["stream"].get("id") for e in events(stream) if (e.get("stream") or {}).get("kind") == "session"}


def session_id(stream: str) -> str | None:
    """The id of the run's session, when the stream names exactly one and it is a usable one."""
    ids = session_ids(stream)
    return ids.pop() if len(ids) == 1 and _ID.fullmatch(str(next(iter(ids)))) else None


def failed(event: dict) -> bool:
    """The record of a run that Muse gave up on; its reason holds the provider's own words."""
    return event.get("payload_type") == "run.terminal.failed"


def final_text(stream: str) -> str | None:
    """The agent's last message, only when the stream ends in run.terminal.completed (a session.* record after it is
    Muse's own note about the workspace, not more work). That record's text holds every
    message since the prompt with nothing between them (a goal reminder makes the agent write a second one), so the
    message is put together from its own pieces: those of the last request to the model that wrote any."""
    found = events(stream)
    while found and found[-1]["payload_type"].startswith("session."):
        found.pop()
    if not found or found[-1]["payload_type"] != "run.terminal.completed":
        return None
    whole, pieces, fresh = "", [], False
    for event in found:
        kind, payload = event["payload_type"], event["payload"]
        if kind == "run.output.delta":
            pieces = [] if fresh else pieces
            pieces.append(str(payload.get("text") or ""))
            fresh = False
        elif kind == "task.lifecycle.proposed" and str((payload.get("event") or {}).get("task_kind")).startswith("model."):
            fresh = True
        elif kind == "run.terminal.completed" and (payload.get("text") or "").strip():
            whole = payload["text"]
    message = "".join(pieces)
    return message if message.strip() and whole.endswith(message) else whole


def ended_on_answer(stream: str) -> bool:
    return final_text(stream) is not None


def answer(stream: str, run_id: str | None, fork: bool = True) -> str | None:
    """A question's answer: a completed turn of one session, the run's own for a copy (fork), a new one otherwise."""
    text, ids = final_text(stream), session_ids(stream)
    if text is None or not text.strip() or len(ids) != 1 or None in ids or (ids == {run_id}) != fork:
        return None
    return text


def tool_names(stream: str) -> dict:
    """{call id: tool name} of the stream's tool calls (none in another CLI's stream); "" for a tool that was not
    offered, which Muse does not name."""
    return {e["payload"]["call_id"]: str((e["payload"].get("correlation_facts") or {}).get("tool_name") or "")
            for e in events(stream) if e["payload_type"] == "tool.result" and e["payload"].get("call_id")}


def tool_calls(stream: str) -> int:
    return len(tool_names(stream))


def denied_tool_calls(stream: str) -> int:
    """Calls to a tool that was not offered: Muse rejects them and runs nothing."""
    refused = set()
    for event in events(stream):
        task = event["payload"].get("event") or {}
        if event["payload_type"] == "task.lifecycle.rejected" and (task.get("failure_kind") or {}).get("bad_args_kind") == "unknown_tool":
            refused.add((task.get("origin") or {}).get("tool_call_id"))
    return len(refused & set(tool_names(stream)))


def web_tool_calls(stream: str) -> dict:
    """{tool name: calls} of the web tools that ran: what a closed-book run must not have."""
    names = list(tool_names(stream).values())
    return {name: names.count(name) for name in WEB_TOOLS if name in names}


def mcp_tool_calls(stream: str) -> int:
    return sum(name.startswith("mcp__") for name in tool_names(stream).values())


def shell_command(event: dict) -> str | None:
    """The command of a shell call, which Muse repeats in its result; the stream holds no other tool input."""
    payload = event.get("payload")
    if event.get("payload_type") != "tool.result" or not isinstance(payload, dict):
        return None
    try:
        command = json.loads(payload.get("text") or "").get("command")
    except (ValueError, AttributeError):
        return None
    return command if isinstance(command, str) else None


def tokens(stream: str) -> dict:
    """The run's own model calls and their tokens (Muse leaves its subagents' and the goal reminder's out)."""
    total = {"calls": 0, "input": 0, "cached_input": 0, "output": 0, "reasoning": 0}
    for event in events(stream):
        for row in (event["payload"].get("models") or []) if event["payload_type"] == "run.usage" else []:
            for name, key in (("calls", "calls"), ("input", "input_tokens"), ("cached_input", "cached_tokens"),
                              ("output", "output_tokens"), ("reasoning", "reasoning_tokens")):
                total[name] += row.get(key) or 0
    return total


# ---- the session as messages (replay.py) ----

def records(session_text: str) -> list[dict]:
    """A session file's records in order; some lines hold several."""
    found = []
    for line in session_text.split("\n"):
        if line.strip():
            record = json.loads(line)
            found += ([json.loads(child["record_json"]) for child in record["children"]] if "children" in record else [record])
    return found


def session_events(found: list[dict]):
    for record in found:
        event = (record.get("payload") or {}).get("event")
        if isinstance(event, dict):
            yield event.get("kind"), event


def tool_inputs(session_text: str):
    """(call id, arguments as text) of every tool call in a session file."""
    for kind, event in session_events(records(session_text)):
        for call in event["tool_calls"] if kind == "assistant_tool_calls_committed" else []:
            yield call["call_id"], call["args"]


def year(found: list[dict]) -> str | None:
    """The year of the session's first record (its times are microseconds since 1970)."""
    stamp = next((r["recorded_at"] for r in found if isinstance(r.get("recorded_at"), int)), None)
    return f"{datetime.fromtimestamp(stamp / 1e6, timezone.utc):%Y}" if stamp else None


def api_messages(found: list[dict], placeholder: str) -> list[dict]:
    """What the model was sent and wrote, in order, in the form reconstruct.py gives: the task, the model's text, its
    tool calls as "[tool_call name=<name> id=<id>]" and their results as "[tool_result id=<id>]". Muse's own developer
    messages (its context at the start, once; a goal reminder; a background command's end) go in as "system". Left out,
    as for the other CLIs: hidden reasoning and the system prompt, which a new session gets again."""
    out, results, context = [], {}, False
    for kind, event in session_events(found):
        if kind == "model_request_configured" and not context:
            context = True
            out[:0] = [{"role": "system", "content": m["text"]} for m in event.get("run_context_messages") or []]
        elif kind == "started" and event.get("prompt"):
            out.append({"role": "user", "content": event["prompt"]})
        elif kind == "assistant_message_committed":
            out.append({"role": "assistant", "content": event.get("text") or ""})
        elif kind == "assistant_tool_calls_committed":
            out += [{"role": "assistant", "content": f"[tool_call name={call['name']} id={call['call_id']}]\n{call['args']}"}
                    for call in event["tool_calls"]]
        elif kind == "tool_result_batch_committed":
            for result in event["results"]:
                results[result["tool_call_id"]] = message = {
                    "role": "user", "content": f"[tool_result id={result['tool_call_id']}]\n{result.get('text') or ''}"}
                out.append(message)
        elif kind == "tool_result_model_visible_content" and event.get("call_id") in results:
            for part in event.get("content") or []:
                if part.get("kind") == "image":
                    results[event["call_id"]]["content"] += "\n" + placeholder.format(media=part.get("media_type") or "image")
        elif kind == "reminder_installed":
            out.append({"role": "system", "content": event.get("rendered_text") or ""})
        elif kind == "inbox_item_drained" and event.get("delivery_snapshot"):
            out.append({"role": "system", "content": event["delivery_snapshot"].get("body") or ""})
    if not any(message["role"] == "assistant" for message in out):
        raise ValueError("no model-visible messages in the session")
    return out
