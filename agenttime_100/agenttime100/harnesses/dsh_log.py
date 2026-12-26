"""DeepSeek Harness (`dsh`, @deepseek-ai/dsh): its settings, its commands and the rules that read its output. dsh.py runs
it in a task container, forecast.py on the host.

What the harness does (0.3.0-rc.2, a preview release; its own README, docs/config-catalog.md and live checks):
- `dsh --profile headless --patch FILE --json -` takes the prompt on stdin and writes one JSON event per line: session
  first, then tool_call, tool_result, text, ..., and `final` last. It exits 0 exactly when the final event's reason is
  "completed".
- A patch is a list of rows, each naming a plugin by id; a row's config replaces that plugin's whole config. YAML reads
  JSON, so patches are written as JSON. A tool is turned off by disabling its plugin.
- `--session-id ID` continues a session in place. It has no fork, and it refuses another working folder. So each
  question runs in the run's folder with DSH_HOME set to a copy of the run's ~/.dsh, and the run's own session is never
  written to.
- A session is sessions/<folder>/<id>/session.v4.jsonl.zstd under DSH_HOME, compressed; the harness's own Node opens it.
- The API key reaches the harness as OPENROUTER_API_KEY. The harness leaves it out of its shell commands' environment.

The model settings are the harness's own for DeepSeek's API (1M context, 256,000 output tokens), given to its general
provider plugin because the key is OpenRouter's. dsh_route.mjs does what no setting does.

Pure Python: nothing from Harbor is imported here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex

from ..retrospection import EXIT_MARK, ORACLE_SERVER, QUESTION, seconds_text, time_limited

ROOT = "/opt/dsh"                       # the package in a task container: root's, read-only to the agent
CLI = "bin/dsh"                         # start.sh below, inside the package
ENTRY = "app/node_modules/@deepseek-ai/dsh/lib/bin.js"
ROUTE_FILE = "dsh_route.mjs"
RUN_PATCH = f"{ROOT}/run-patch.yml"
HOME_DIR = "$HOME/.dsh"                 # the harness's default DSH_HOME
PRIVATE_DIR = "/tmp/agenttime-dsh"      # 0700: the questions' copies and the unpacked session
STREAM_LOG, STDERR_LOG = "dsh.txt", "dsh-stderr.txt"
SESSIONS_DIR = "dsh-sessions"           # the run's sessions, unpacked to plain text, in the agent logs
SESSION_FILE = "session.v4.jsonl.zstd"
KEY_ENV = "OPENROUTER_API_KEY"
OPENROUTER = "https://openrouter.ai/api/v1"
CONTEXT, MAX_TOKENS = 1_048_576, 256_000
# Ten tries that wait up to a minute each, about what Claude Code does; the harness's own five end a run after 15 s of a
# provider's outage.
RETRIES = {"mode": "normal", "maxRetries": 10, "backoff": {"maxDelayMs": 60_000}}
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
WEB_TOOLS = ("web_search", "web_fetch")
WEB_ROW = "tool-web"
TOOL_ROWS = ("tool-bash", "tool-jobs", "tool-fs", "tool-fs-search", "tool-skill", "tool-agent-team", "agent-team",
             "tool-subagent-control", "tool-subagent", "tool-subagent-fork", "tool-workflow", "tool-todo", "tool-goal",
             WEB_ROW, "mcp-resources")
NOT_ASKED = "agenttime-question-not-asked"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,32}")

# The package's start file: the pinned Node by its own path (the task's PATH and NODE_OPTIONS stay as they are).
START = f"""#!/bin/sh
d=$(cd "$(dirname "$0")/.." && pwd)
exec "$d/node/bin/node" --import "$d/{ROUTE_FILE}" "$d/{ENTRY}" "$@"
"""


def support_files() -> dict[str, bytes]:
    """The two files of ours that go into an unpacked package: {path in the package: content}. The route file goes
    without its comments, since the agent can read it."""
    route = Path(__file__).with_name(ROUTE_FILE).read_text().splitlines(keepends=True)
    return {CLI: START.encode(), ROUTE_FILE: "".join(x for x in route if not x.startswith("//")).encode()}


def checked_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("not a DeepSeek Harness session id")
    return value


# ---- settings ----

def model_rows(model: str, effort: str) -> list[dict]:
    """The model on OpenRouter at the given effort, web search by DeepSeek's own search through the same key, and no
    other model request (titles) or telemetry."""
    if effort not in EFFORTS:
        raise ValueError(f"DeepSeek Harness has no effort {effort!r}")
    entry = {"id": model, "contextWindow": CONTEXT, "maxTokens": MAX_TOKENS, "input": ["text", "image"],
             "reasoningEfforts": {"off": None, **{name: name for name in EFFORTS}}}
    provider = {"api": "openai-completions", "baseURL": OPENROUTER, "apiKeyEnv": KEY_ENV, "reasoning": effort,
                "retryPolicy": RETRIES, "models": [entry]}
    return [{"id": "llm-pi-ai", "config": {"providers": {"openrouter": provider}}},
            {"id": "agent-default-model", "config": {"provider": "openrouter", "model": model}},
            *({"id": row, "disabled": True} for row in ("llm-deepseek", "llm-deepseek-account",
                                                        "session-telemetry-otel", "session-title-llm")),
            {"id": "web", "config": {"searchProvider": "deepseek-official", "fetchProvider": "http"}},
            {"id": "web-search-deepseek", "config": {"apiKeyEnv": KEY_ENV, "baseURL": OPENROUTER, "model": model}}]


def server_row(name: str, config: dict) -> dict:
    if not _SERVER.fullmatch(name):
        raise ValueError(f"DeepSeek Harness cannot name a tool server {name!r}")
    return {"id": f"mcp-client-{name}", "name": "@deepseek-ai/dsh-mcp-client",
            "config": {"serverName": name, **config, "failOnStartupError": True}}


def server_rows(servers) -> list[dict]:
    """The task's own tool servers. One that does not start ends the run at once (no work done, so the runner tries
    again) rather than leaving the agent without its tools."""
    rows = []
    for server in servers or []:
        if server.transport == "stdio":
            config = {"transport": "stdio", "command": server.command, "args": list(server.args or [])}
        elif server.transport == "streamable-http":
            config = {"transport": "streamable-http", "url": server.url}
        else:
            raise ValueError(f"DeepSeek Harness does not speak {server.transport!r} to a tool server")
        rows.append(server_row(server.name, config))
    return rows


def oracle_row(python: str, tool_path: str, seconds: float) -> dict:
    """The elapsed-time server, for the oracle question."""
    return server_row(ORACLE_SERVER, {"transport": "stdio", "command": python, "args": [tool_path],
                                      "env": {"ELAPSED_SECONDS": seconds_text(seconds)}})


def patch(model: str, effort: str, closed_book: bool = False, servers=(), oracle=None, no_tools: bool = False) -> str:
    """The patch file's text. closed_book: no web search or fetch, for the agent and its subagents alike. no_tools: no
    tool at all, so no tool server either."""
    rows = model_rows(model, effort)
    off = TOOL_ROWS if no_tools else (WEB_ROW,) if closed_book else ()
    rows += [{"id": row, "disabled": True} for row in off]
    added = [] if no_tools else server_rows(servers) + ([oracle_row(*oracle)] if oracle is not None else [])
    if added:
        rows.append({"insert": added})
    return json.dumps(rows, indent=1) + "\n"


# ---- commands ----

def flags(patch_path: str, session: str | None = None) -> str:
    """Everything after the start file; the prompt comes on stdin. patch_path may hold $T, inside double quotes."""
    return (f'--profile headless --patch "{patch_path}" ' + (f"--session-id {checked_id(session)} " if session else "")
            + "--json --permission-mode danger-full-access --approval-policy never -")


RUN_MARKER = f"{ROOT}/{CLI} --profile headless "


def run_command(instruction: str, logs: str) -> str:
    return (f"printf %s {shlex.quote(instruction)} | {ROOT}/{CLI} {flags(RUN_PATCH)} 2>{logs}/{STDERR_LOG} "
            f"| tee {logs}/{STREAM_LOG}")


def question_command(stream: str, stderr: str, limit: int, patch_text: str, session: str | None = None,
                     prompt_path: str | None = None) -> str:
    """One question in a folder of its own ($T, deleted after it). With a session: a copy of the run's ~/.dsh, from the
    run's working folder, asked only when the copy holds that session. With a prompt_path: a new session in an empty
    folder that reads its prompt from that file."""
    if (session is None) == (prompt_path is None):
        raise ValueError("a question continues a session or reads a prompt file, never both or neither")
    setup = [f"mkdir -p {PRIVATE_DIR}", f"chmod 700 {PRIVATE_DIR}", f"T=$(mktemp -d {PRIVATE_DIR}/question-XXXXXX)",
             f'printf %s {shlex.quote(patch_text)} > "$T/patch.yml"']
    if session is not None:
        setup += [f'cp -a "{HOME_DIR}" "$T/home"', f'[ -s "$T"/home/sessions/*/{checked_id(session)}/{SESSION_FILE} ]',
                  f'printf %s {shlex.quote(QUESTION)} > "$T/prompt.txt"']
        prompt = '"$T/prompt.txt"'
    else:
        setup += ['mkdir "$T/home" "$T/work"', 'cd "$T/work"']
        prompt = shlex.quote(prompt_path)
    return (f'T=; ok=; {" && ".join([*setup, "ok=1"])}; if [ "$ok" = 1 ]; then DSH_HOME="$T/home" {time_limited(limit)}'
            f'{ROOT}/{CLI} {flags("$T/patch.yml", session)} < {prompt} 2>{shlex.quote(stderr)} | tee '
            f"{shlex.quote(stream)}; echo {EXIT_MARK}${{PIPESTATUS[0]}}; else echo {NOT_ASKED}; fi; "
            'cd /; [ -n "$T" ] && rm -rf "$T"; true')


# A session file cut short (a run stopped at its cut) is read as far as it goes.
UNPACK = ('const f=require("fs"),z=require("zlib"),[s,t]=process.argv.slice(1),b=f.readFileSync(s);let d;'
          "try{d=z.zstdDecompressSync(b)}catch{d=z.zstdDecompressSync(b,{finishFlush:z.constants.ZSTD_e_flush})}"
          "f.writeFileSync(t,d,{mode:0o600})")


def unpack_session(session: str, mark: str) -> str:
    """Unpack one session into the private folder and print its path after mark."""
    sid = checked_id(session)
    target = f"{PRIVATE_DIR}/{sid}.jsonl"
    return (f"mkdir -p {PRIVATE_DIR} && chmod 700 {PRIVATE_DIR} && "
            f'for s in "{HOME_DIR}"/sessions/*/{sid}/{SESSION_FILE}; do [ -s "$s" ] && '
            f'{ROOT}/node/bin/node -e {shlex.quote(UNPACK)} "$s" {target} && echo {mark}{target}; done; true')


def save_sessions(logs: str) -> str:
    """Every session of the run (its subagents' too) as plain text in the agent logs. Plain, because Harbor blanks the
    key out of text files only."""
    return (f'mkdir -p {logs}/{SESSIONS_DIR}; for s in "{HOME_DIR}"/sessions/*/*/{SESSION_FILE}; do [ -s "$s" ] && '
            f'{ROOT}/node/bin/node -e {shlex.quote(UNPACK)} "$s" '
            f'{logs}/{SESSIONS_DIR}/"$(basename "$(dirname "$s")")".jsonl; done; rm -rf {PRIVATE_DIR}; true')


# ---- reading the stream ----

def events(stream: str) -> list[dict]:
    found = []
    for line in (stream or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("type"), str):
                found.append(event)
    return found


def session_id(stream: str) -> str | None:
    """The id on the stream's first session event, when it is a usable one."""
    for event in events(stream):
        if event["type"] == "session":
            value = event.get("sessionId")
            return value if isinstance(value, str) and _ID.fullmatch(value) else None
    return None


def final_text(stream: str) -> str | None:
    """The agent's last message, only when the stream ends in a final event whose reason is "completed"."""
    evs = events(stream)
    last = evs[-1] if evs else {}
    reason = last.get("reason")
    if (last.get("type") != "final" or not isinstance(reason, dict) or reason.get("kind") != "completed"
            or not isinstance(last.get("text"), str)):
        return None
    return last["text"]


def ended_on_answer(stream: str) -> bool:
    return final_text(stream) is not None


def answer(stream: str, run_id: str | None, fork: bool = True) -> str | None:
    """A question's answer: a completed turn of one session, the run's own for a copy (fork), a new one otherwise."""
    text = final_text(stream)
    ids = {e.get("sessionId") for e in events(stream) if e["type"] in ("session", "final")}
    if text is None or not text.strip() or len(ids) != 1 or None in ids or (ids == {run_id}) != fork:
        return None
    return text


def tool_names(stream: str) -> dict:
    """{call id: tool name} of the stream's tool calls (none in another CLI's stream)."""
    return {e["callId"]: str(e.get("tool")) for e in events(stream) if e["type"] == "tool_call" and e.get("callId")}


def tool_calls(stream: str) -> int:
    return len(tool_names(stream))


def _unknown(stream: str) -> set:
    """The ids of calls to a tool that was not offered: the harness answers UNKNOWN_TOOL and runs nothing."""
    return {e.get("callId") for e in events(stream) if e["type"] == "tool_result" and isinstance(e.get("error"), dict)
            and e["error"].get("code") == "UNKNOWN_TOOL"}


def denied_tool_calls(stream: str) -> int:
    return len(_unknown(stream) & set(tool_names(stream)))


def web_tool_calls(stream: str) -> dict:
    """{tool name: calls} of the web tools that ran: what a closed-book run must not have."""
    counts, refused = {}, _unknown(stream)
    for call, name in tool_names(stream).items():
        if name in WEB_TOOLS and call not in refused:
            counts[name] = counts.get(name, 0) + 1
    return counts


def mcp_tool_calls(stream: str) -> int:
    return sum(name.startswith("mcp__") for name in tool_names(stream).values())


# ---- the session as messages (replay.py) ----

def year(records: list[dict]) -> str | None:
    """The year of the session's first record (its times are milliseconds since 1970)."""
    for record in records:
        stamp = record.get("createdAt", record.get("time"))
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
            return f"{datetime.fromtimestamp(stamp / 1000, timezone.utc):%Y}"
    return None


def _text(content, placeholder: str) -> str:
    """The text and images of a message's content parts, one per line; anything else is left out."""
    parts = []
    for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif isinstance(part, dict) and part.get("type") == "image":
            parts.append(placeholder.format(media=(part.get("attachment") or {}).get("mediaType") or "image"))
    return "\n".join(parts)


def api_messages(records: list[dict], placeholder: str) -> list[dict]:
    """What the model was sent and wrote, in order, in the form reconstruct.py gives: user and developer messages, the
    model's text, its tool calls as "[tool_call name=<name> id=<id>]" and their results as "[tool_result id=<id>]". Left
    out, as for the other CLIs: hidden reasoning and the harness's own system prompt, which a new session gets again."""
    out = []
    for record in records:
        kind, data = record.get("type"), record.get("data")
        if not isinstance(data, dict):
            continue
        message = data.get("message") if isinstance(data.get("message"), dict) else data
        content = message.get("content")
        if kind in ("user/message", "developer/message"):
            out.append({"role": "user", "content": _text(content, placeholder)})
        elif kind == "assistant/message":
            for part in content if isinstance(content, list) else []:
                if part.get("type") == "text":
                    out.append({"role": "assistant", "content": part.get("text") or ""})
                elif part.get("type") == "tool-call":
                    arguments = part.get("arguments")
                    if not isinstance(arguments, str):
                        arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    out.append({"role": "assistant", "content": f"[tool_call name={part.get('name', 'unknown')} "
                                                                f"id={part.get('id', 'unknown')}]\n{arguments}"})
        elif kind == "tool/result":
            out.append({"role": "user", "content": f"[tool_result id={message.get('toolCallId', 'unknown')}]\n"
                                                   f"{_text(content, placeholder)}"})
    if not out:
        raise ValueError("no model-visible messages in the session")
    return out
