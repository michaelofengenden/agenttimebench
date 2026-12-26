"""Mistral Vibe (`vibe`, mistral-vibe, Mistral's own agent) on an OpenRouter key: its settings, its commands and the rules
that read its output. vibe.py runs it in a task container, forecast.py on the host.

What Mistral Vibe 3.2.9 does (its source, its docs and live checks on Mistral 5 Flash):
- `vibe --prompt-file F --auto-approve --trust --output streaming --output-dir D` runs one task and prints a JSON line for
  every finished entry: message, reasoning, effect (a tool call), agent_result (a subagent's report), checkpoint (a
  compaction). There is no final record: how the run ended is in D/export.json, and the run command here adds it to the
  log as a last line of its own, vibe.end (vibe_files.py). Exit codes: 0 finished, 1 could not start, 2 the model's
  service failed after Vibe's own retries, 3 stopped (SIGTERM, an answer cut at the token limit, a refusal), 4 aborted.
- It talks to Mistral's own API; vibe_route.py stands in for it, holds the key and passes the calls to OpenRouter.
  thinking = "max" reaches the model as reasoning effort max, for subagents too.
- The model is given a few tools (bash, read_file, write_file, edit, skill, search_tool_functions, run_typescript) and
  finds the rest by searching (subagents, background processes, the to-do list, the web, tool servers), which it calls
  from run_typescript. Calls made there are entries of their own; run_typescript itself is only in the saved session.
- A subagent that still works when the agent has given its final answer is waited for, and that wait is part of the run
  (vibe_after_answer_s in the run record). A background process goes on after Vibe has ended.
- Everything else is in ~/.vibe (VIBE_HOME): config.toml, and each session under logs/session/unified/<id>/, subagents'
  as child-<id>. `--resume ID` continues a session in place; there is no fork, so each question gets a copy of the
  folder. A copy must keep the run's settings for subagents and background processes, or Vibe refuses to resume it.
- A failed or broken-off model call is tried again for api_retry_max_elapsed_time after it began, waiting up to 30 s
  between tries. The default is 5 minutes; here it is 30, so a short outage does not cost a whole run. The time counts.

Pure Python: nothing from Harbor is imported here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import shlex

from .mcode_log import DIGEST_MARK, billed, changed, digests     # noqa: F401 (vibe.py takes them from here)
from ..retrospection import EXIT_MARK, ORACLE_SERVER, QUESTION, seconds_text, time_limited

ROOT = "/opt/vibe"                      # the package, which only works at this path: root's, read-only to the agent
CLI = f"{ROOT}/bin/vibe"
PYTHON = f"{ROOT}/bin/python3.13 -I -B"
FILES = "vibe_files.py"                 # put beside the package; reads the export and the sessions
ROUTE_FILE, SETTINGS_FILE, KEY_FILE, PID_FILE = "vibe_route.py", "vibe-route.json", "vibe-route.key", "vibe-route.pid"
USAGE_FILE = "vibe-usage.jsonl"                     # the relay's numbers for each call (root's)
RUN_USAGE_FILE = "vibe-usage-run.jsonl"             # the same for the run alone, set aside before its questions
PORT = 18795
BASE_URL = f"http://127.0.0.1:{PORT}"
OPENROUTER = "https://openrouter.ai/api/v1"
PROVIDER = {"only": ["mistral"], "allow_fallbacks": False}     # Mistral's own servers: OpenRouter's only ones for it
MAX_OUTPUT = 262_144                    # the model's own limit; without one OpenRouter would set 131,072
DATA = '"$HOME/.vibe"'                  # Vibe's default data folder
STORE = "logs/session/unified"
PRIVATE_DIR = "/tmp/agenttime-vibe"     # 0700: the prompt, Vibe's export, the questions' copies
STREAM_LOG, STDERR_LOG = "vibe.txt", "vibe-stderr.txt"
SESSIONS_DIR = "vibe-sessions"          # the run's sessions (its subagents' too) in the agent logs
# The key is a dummy: the relay holds the real one. VIBE_STRICT_CONFIG stops a run whose settings Vibe cannot read.
ENV = {"MISTRAL_API_KEY": "unused", "VIBE_STRICT_CONFIG": "1"}
EFFORTS = ("off", "low", "medium", "high", "max")
WEB_TOOLS = ("web_search", "web_fetch")
RETRY_SEC, SERVER_START_SEC = 1800, 60  # Vibe's own: 300 and 10
NOT_OFFERED = "not_offered_"            # vibe_route.py's name for a tool called in a turn that is offered none
NOT_ASKED = "agenttime-question-not-asked"
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,64}")


def checked_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("not a Mistral Vibe session id")
    return value


# ---- settings ----

def route_settings(cli_model: str, model: str, search: bool = True, usage_file: str | None = None) -> dict:
    """What vibe_route.py is told: Vibe's and OpenRouter's names for the model, who serves it, whether the web search is
    served (not for a closed-book run), and where each call's numbers go, if anywhere."""
    settings = {"models": {cli_model: model}, "provider": PROVIDER, "upstream": OPENROUTER, "max_tokens": MAX_OUTPUT,
                "search": search}
    return {**settings, "usage_file": usage_file} if usage_file else settings


def set_usage_aside_command(folder: str) -> str:
    """Root's, between the run and its questions: the run's calls keep their own file, the questions start a new one."""
    return f"[ ! -e {folder}/{USAGE_FILE} ] || mv -f {folder}/{USAGE_FILE} {folder}/{RUN_USAGE_FILE}"


def _toml(value) -> str:
    """A setting as TOML; JSON's strings, numbers and lists of strings are TOML's too."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


def _table(name: str, settings: dict) -> str:
    return "\n".join([name, *(f"{key} = {_toml(value)}" for key, value in settings.items())]) + "\n"


def server_entry(server) -> dict:
    if not _SERVER.fullmatch(server.name):
        raise ValueError(f"Mistral Vibe cannot name a tool server {server.name!r}")
    if server.transport == "stdio":
        entry = {"command": [server.command, *(server.args or [])]}
    elif server.transport == "streamable-http":
        entry = {"url": server.url}
    else:
        raise ValueError(f"Mistral Vibe does not speak {server.transport!r} to a tool server")
    return {"name": server.name, "transport": server.transport, **entry, "startup_timeout_sec": SERVER_START_SEC}


def config(cli_model: str, effort: str, base_url: str = BASE_URL, closed_book: bool = False, no_tools: bool = False,
           servers=(), oracle=None) -> str:
    """Vibe's config.toml. Off: telemetry, update checks, the online model list, Mistral's account connectors, desktop
    notifications; vibe_base_url sends its one other question (managed settings) to the relay, which has none. Questions
    to a person are off in a headless run already. closed_book: no web search or fetch, for the agent and its subagents.
    no_tools: no tool at all; Vibe describes some all the same, so the relay's /no-tools/ address leaves them out of
    each request (vibe_route.py, 5). servers: the task's tool servers; oracle (python, tool path, seconds): the
    elapsed-time server for the oracle question. The rest is as Vibe ships it."""
    if effort not in EFFORTS:
        raise ValueError(f"Mistral Vibe has no thinking level {effort!r}")
    if no_tools and (servers or oracle is not None):
        raise ValueError("a turn with no tools has no tool servers")
    off = ["*"] if no_tools else list(WEB_TOOLS) if closed_book else []
    tables = [
        _table("", {"active_model": cli_model, "vibe_base_url": base_url, "disabled_tools": off,
                    "enable_telemetry": False, "enable_update_checks": False, "enable_model_catalog": False,
                    "enable_builtin_models": False, "enable_connectors": False, "enable_notifications": False,
                    "api_retry_max_elapsed_time": float(RETRY_SEC)}).lstrip("\n"),
        _table("[[providers]]", {"name": "mistral", "api_base": f"{base_url}{'/no-tools' if no_tools else ''}/v1",
                                 "api_key_env_var": "MISTRAL_API_KEY", "backend": "mistral", "preserve_api_base": True}),
        _table("[[models]]", {"name": cli_model, "provider": "mistral", "alias": cli_model, "thinking": effort})]
    if not off:       # Vibe offers its web tools to a headless run only when they need no approval
        tables += [_table(f"[tools.{name}]", {"permission": "always"}) for name in WEB_TOOLS]
    entries = [server_entry(server) for server in servers or ()]
    if oracle is not None:
        python, tool_path, seconds = oracle
        entries.append({"name": ORACLE_SERVER, "transport": "stdio", "command": [python, tool_path],
                        "env": {"ELAPSED_SECONDS": seconds_text(seconds)}, "startup_timeout_sec": SERVER_START_SEC})
    return "\n".join([*tables, *(_table("[[mcp_servers]]", entry) for entry in entries)])


def flags(no_tools: bool = False) -> list[str]:
    """What follows `vibe` besides the prompt file, the export's folder and the session."""
    return [*([] if no_tools else ["--auto-approve"]), "--trust", "--output", "streaming"]


# ---- commands ----

START = "unset ${!AGENTTIME_SECRET_@}; export " + " ".join(f"{k}={v}" for k, v in ENV.items()) + "; "
PRIVATE = f"mkdir -p {PRIVATE_DIR} && chmod 700 {PRIVATE_DIR}"
RUN_MARKER = f"{CLI} --prompt-file {PRIVATE_DIR}/prompt.txt "


def run_command(instruction: str, logs: str, config_text: str) -> str:
    """The run: Vibe's settings, the prompt from a private file, and Vibe's export as the log's last line. The export is
    gone before any question is asked (it says when the run began and ended). An agent that edits its settings still
    gets no web on a closed-book run: the relay serves no search and the task's network reaches no page."""
    out = f"{PRIVATE_DIR}/out"
    return (f"{START}{PRIVATE} && rm -rf {out} && mkdir -p {DATA} && "
            f"printf %s {shlex.quote(config_text)} > {DATA}/config.toml && "
            f"printf %s {shlex.quote(instruction)} > {PRIVATE_DIR}/prompt.txt && "
            f"( {RUN_MARKER}{shlex.join(flags())} --output-dir {out} "
            f"</dev/null 2>{logs}/{STDERR_LOG}; e=$?; "
            f"{PYTHON} {ROOT}/{FILES} end $e {out}/export.json; rm -rf {out} {PRIVATE_DIR}/prompt.txt; exit $e ) "
            f"| tee {logs}/{STREAM_LOG}")


def question_command(stream: str, stderr: str, limit: int, config_text: str, session: str | None = None,
                     prompt_path: str | None = None, no_tools: bool = False) -> str:
    """One question in a folder of its own ($T, deleted after it). With a session: a copy of the run's data folder with
    config_text as its settings, from the run's working folder, asked only when the copy holds that session. With a
    prompt_path: a new session in an empty folder that reads its prompt from that file."""
    if (session is None) == (prompt_path is None):
        raise ValueError("a question continues a session or reads a prompt file, never both or neither")
    setup = [PRIVATE, f"T=$(mktemp -d {PRIVATE_DIR}/question-XXXXXX)"]
    if session is not None:
        sid = checked_id(session)
        setup += [f'cp -a {DATA} "$T/data"', f'[ -s "$T/data/{STORE}/{sid}/CURRENT" ]',
                  f'printf %s {shlex.quote(QUESTION)} > "$T/prompt.txt"']
        prompt, resume = '"$T/prompt.txt"', f"--resume {sid} "
    else:
        setup += ['mkdir "$T/data" "$T/work"', 'cd "$T/work"']
        prompt, resume = shlex.quote(prompt_path), ""
    setup.append(f'printf %s {shlex.quote(config_text)} > "$T/data/config.toml"')
    return (f'{START}T=; ok=; {" && ".join([*setup, "ok=1"])}; if [ "$ok" = 1 ]; then ( VIBE_HOME="$T/data" '
            f'{time_limited(limit)}{CLI} --prompt-file {prompt} {shlex.join(flags(no_tools))} --output-dir "$T/out" {resume}'
            f"</dev/null 2>{shlex.quote(stderr)}; e=$?; {PYTHON} {ROOT}/{FILES} end $e \"$T/out/export.json\"; exit $e ) "
            f"| tee {shlex.quote(stream)}; echo {EXIT_MARK}${{PIPESTATUS[0]}}; "
            f'else echo {NOT_ASKED}; fi; cd /; [ -n "$T" ] && rm -rf "$T"; true')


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


def digest_command() -> str:
    """Every file of the data folder with its sha256, one line each after DIGEST_MARK: taken before and after the
    questions, which work on copies and must change none of them."""
    return (f"cd {DATA} 2>/dev/null || exit 0; find . -type f -print | LC_ALL=C sort | "
            f'while IFS= read -r f; do printf "{DIGEST_MARK}%s\\n" "$(sha256sum "$f")"; done')


def find_session(session: str, mark: str) -> str:
    """Write the run's sessions as text into the private folder and print the path of this one after mark."""
    out = f"{PRIVATE_DIR}/sessions"
    path = f"{out}/{checked_id(session)}.jsonl"
    return (f"{PRIVATE}; {PYTHON} {ROOT}/{FILES} sessions {DATA}/{STORE} {out} 2>/dev/null; "
            f"[ -s {path} ] && echo {mark}{path}; true")


def save_sessions(logs: str) -> str:
    """Every session of the run (its subagents' too) in the agent logs, one JSONL file each (vibe_files.py)."""
    return (f"{PYTHON} {ROOT}/{FILES} sessions {DATA}/{STORE} {logs}/{SESSIONS_DIR} 2>>{logs}/{STDERR_LOG}; "
            f"rm -rf {PRIVATE_DIR}; true")


# ---- reading the stream ----

def is_event(event) -> bool:
    return (isinstance(event, dict) and isinstance(event.get("sessionId"), str) and isinstance(event.get("type"), str)
            and isinstance(event.get("generationStatus"), str))


def is_end(event) -> bool:
    return isinstance(event, dict) and event.get("type") == "vibe.end" and isinstance(event.get("exit"), int)


def _lines(stream: str):
    for line in (stream or "").split("\n"):
        if line.startswith("{"):
            try:
                yield json.loads(line)
            except ValueError:
                continue


def events(stream: str) -> list[dict]:
    """Vibe's entries and the run command's vibe.end lines among a log's lines; none in another CLI's log."""
    return [event for event in _lines(stream) if is_event(event) or is_end(event)]


def session_ids(stream: str) -> set:
    return {e["sessionId"] for e in events(stream) if is_event(e)}


def session_id(stream: str) -> str | None:
    """The id of the run's session, when the stream names exactly one and it is a usable one."""
    ids = session_ids(stream)
    return ids.pop() if len(ids) == 1 and _ID.fullmatch(next(iter(ids))) else None


def result(stream: str) -> dict | None:
    """The log's last vibe.end line, when nothing of Vibe's comes after it."""
    found = events(stream)
    return found[-1] if found and is_end(found[-1]) else None


def failed(event: dict) -> bool:
    """The end of a run that Vibe gave up on or was stopped in; its export's error holds the provider's own words."""
    return is_end(event) and (event["exit"] != 0 or (event.get("export") or {}).get("outcome") != "finished")


def _last_message(stream: str) -> dict | None:
    """The agent's final message: its last entry is a message of its own. What may follow it are reports of subagents
    that Vibe waited for, never a tool call or more thinking."""
    for event in reversed(events(stream)):
        if is_end(event) or event["type"] in ("agent_result", "checkpoint"):
            continue
        discarded = (event.get("outcome") or {}).get("type") == "discarded"
        return event if event["type"] == "message" and event.get("role") == "assistant" and not discarded else None
    return None


def final_text(stream: str) -> str | None:
    """The agent's final answer, only when the run finished."""
    end, message = result(stream), _last_message(stream)
    if end is None or failed(end) or message is None:
        return None
    return "".join(part["text"] for part in message.get("content") or []
                   if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str))


def ended_on_answer(stream: str) -> bool:
    text = final_text(stream)
    return text is not None and bool(text.strip())


def answer(stream: str, run_id: str | None, fork: bool = True) -> str | None:
    """A question's answer: a finished turn of one session, the run's own for a copy (fork), a new one otherwise."""
    text, ids = final_text(stream), session_ids(stream)
    if text is None or not text.strip() or len(ids) != 1 or (ids == {run_id}) != fork:
        return None
    return text


def after_answer_s(stream: str) -> float | None:
    """Seconds between the agent's final message and Vibe's end: its shutdown, and the wait for subagents that still
    worked (the run goes on for them, and their reports no longer reach the agent)."""
    end, message = result(stream), _last_message(stream)
    try:
        ended = datetime.fromisoformat(end["export"]["ended_at"].replace("Z", "+00:00")).timestamp()
        return round(ended - message["updatedAt"] / 1000, 1)
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def tool_inputs(event: dict):
    """(call id, tool name, input as text) of an entry that is a tool call, else None."""
    detail = event.get("detail") if is_event(event) and event["type"] == "effect" else None
    if not isinstance(detail, dict):
        return None
    name = str(detail.get("toolName") or event.get("title"))
    return event.get("toolCallId") or event.get("id"), name, json.dumps(detail.get("input"))


def tool_names(stream: str) -> dict:
    """{call id: tool name} of the stream's tool calls (none in another CLI's stream). run_typescript is not among them,
    only the calls made inside it; a subagent's calls are in its own session (session_tool_names)."""
    return {found[0]: found[1] for found in map(tool_inputs, events(stream)) if found}


def tool_calls(stream: str) -> int:
    return len(tool_names(stream))


def denied_tool_calls(stream: str) -> int:
    """Calls that ran nothing, in a turn that is offered no tool: the relay gave each a name Vibe does not know, and Vibe
    refused it (vibe_route.py, 5)."""
    return sum(name.startswith(NOT_OFFERED) for name in tool_names(stream).values())


def web_tool_calls(names) -> dict:
    """{tool name: calls} of the web tools among tool names: what a closed-book run must not have."""
    names = [name.rsplit(".", 1)[-1] for name in names if name.startswith("vibe.")]
    return {name: names.count(name) for name in WEB_TOOLS if name in names}


def mcp_tool_calls(names) -> int:
    """Calls to a tool server: its tools are mcp_<server>.<tool>."""
    return sum(name.startswith("mcp_") for name in names)


def shell_command(event: dict) -> str | None:
    """The command of a shell call (bash, inside run_typescript or not)."""
    found = tool_inputs(event)
    if not found or found[1] != "file_system.bash":
        return None
    command = (event["detail"].get("input") or {}).get("command")
    return command if isinstance(command, str) else None


def tokens(stream: str) -> dict | None:
    """The run's model calls and their tokens from Vibe's export, its subagents' too. input counts cached input too;
    thinking tokens are counted in output (Vibe keeps no number of their own)."""
    export = (result(stream) or {}).get("export")
    if not export:
        return None
    total = {"calls": 0, "input": 0, "cached_input": 0, "output": 0}
    for one in [export, *(export.get("subagents") or [])]:
        usage = one.get("usage") or {}
        total["calls"] += one.get("steps") or 0
        total["input"] += usage.get("input_tokens") or 0
        total["cached_input"] += usage.get("cached_input_tokens") or 0
        total["output"] += usage.get("output_tokens") or 0
    return total


# ---- the saved sessions (vibe_files.py's lines) ----

def records(session_text: str) -> list[dict]:
    """A session file's lines in order."""
    return [json.loads(line) for line in session_text.split("\n") if line.strip()]


def session_tool_calls(session_text: str):
    """(call id, tool name, input as text) of every tool call in a session file, run_typescript's own code too."""
    for record in records(session_text):
        if record.get("type") == "call":
            yield record.get("id"), str(record.get("name")), json.dumps(record.get("input"))
        message = record.get("message") if record.get("type") == "message" else None
        for part in (message or {}).get("content") or []:
            if part.get("type") == "tool_call" and part.get("name") == "run_typescript":
                yield part.get("id"), "run_typescript", str((part.get("arguments") or {}).get("raw"))


def session_tool_names(session_text: str) -> list[str]:
    return [name for _, name, _ in session_tool_calls(session_text)]


def year(found: list[dict]) -> str | None:
    """The year the session began (milliseconds since 1970)."""
    stamp = next((r.get("start_time") for r in found if r.get("type") == "session"), None)
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        return f"{datetime.fromtimestamp(stamp / 1000, timezone.utc):%Y}"
    return None


def _text(content, placeholder: str) -> str:
    """The text and images of a message's content parts, one per line; anything else is left out."""
    parts = []
    for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif isinstance(part, dict) and "image" in str(part.get("type")):
            media = next((part[k] for k in ("mime_type", "mimeType", "media_type") if isinstance(part.get(k), str)), "image")
            parts.append(placeholder.format(media=media))
    return "\n".join(parts)


def _call(name, call_id, arguments) -> dict:
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"role": "assistant", "content": f"[tool_call name={name or 'unknown'} id={call_id or 'unknown'}]\n{arguments}"}


def _result(call_id, text: str) -> dict:
    return {"role": "user", "content": f"[tool_result id={call_id or 'unknown'}]\n{text}"}


def _earlier(entry: dict, placeholder: str) -> list[dict]:
    """An entry from before a compaction, whose messages Vibe no longer keeps: a call made inside run_typescript shows as
    that call, since the code around it is gone."""
    if entry.get("type") == "message":
        role = "assistant" if entry.get("role") == "assistant" else "user"
        return [{"role": role, "content": _text(entry.get("content"), placeholder)}]
    if entry.get("type") == "agent_result":
        return [{"role": "user", "content": str(entry.get("output") or entry.get("message") or "")}]
    if entry.get("type") != "effect":
        return []
    detail, state = entry.get("detail") or {}, entry.get("state") or {}
    call_id, output = entry.get("toolCallId") or entry.get("id"), state.get("output")
    shown = state.get("outputText")
    if not shown and isinstance(output, dict):
        shown = (_text(output.get("content") or [], placeholder)
                 or json.dumps(output.get("structured_content") or output, ensure_ascii=False))
    return [_call(detail.get("toolName"), call_id, detail.get("input")), _result(call_id, str(shown or ""))]


def api_messages(found: list[dict], placeholder: str) -> list[dict]:
    """What the model was sent and wrote, in order, in the form reconstruct.py gives: user messages (Vibe's own notes
    are in them, as it sent them), the model's text, its tool calls as "[tool_call name=<name> id=<id>]" and their
    results as "[tool_result id=<id>]". Left out, as for the other CLIs: hidden reasoning and the system prompt, which a
    new session gets again. After a compaction the summary and what follows it come after everything from before."""
    out = []
    for record in found:
        if record.get("type") == "earlier":
            out += _earlier(record.get("entry") or {}, placeholder)
            continue
        message = record.get("message")
        if record.get("type") != "message" or not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if role == "user":
            out.append({"role": "user", "content": _text(content, placeholder)})
        elif role == "assistant":
            for part in content if isinstance(content, list) else []:
                if part.get("type") == "text":
                    out.append({"role": "assistant", "content": part.get("text") or ""})
                elif part.get("type") == "tool_call":
                    arguments = part.get("arguments") or {}
                    out.append(_call(part.get("name"), part.get("id"), arguments.get("raw") or arguments.get("value")))
        elif role == "tool":
            out.append(_result(message.get("tool_call_id"), _text(content, placeholder)))
    if not any(message["role"] == "assistant" for message in out):
        raise ValueError("no model-visible messages in the session")
    return out
