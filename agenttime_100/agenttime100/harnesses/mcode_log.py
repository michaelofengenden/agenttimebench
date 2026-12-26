"""MiniMax Code (`mcode`, @minimax-ai/code, MiniMax's own agent) on an OpenRouter key: its settings, its commands and the
rules that read its output. mcode.py runs it in a task container, forecast.py on the host.

What MiniMax Code 0.8.8 does (its bundled code, its help and local checks against a fake server):
- `mcode exec --output-format stream-json PROMPT` runs one task and prints one record per line. Every record has
  schemaVersion, sequence, runId, sessionId and type; `exec.completed` comes last, and its result has status
  ("succeeded" or "failed") and output (the final answer) or error. The exit code is 0 only after a success.
- A model from a custom provider is named custom_provider:<provider>/<model>. The provider here speaks Anthropic's
  Messages API, as MiniMax's own API does, to mcode_route.py, which holds the key. `--effort max` sends
  output_config.effort "max" with adaptive thinking. `--config FILE` reads the settings from a file of root's.
- The model gets run_code (JavaScript that calls the other tools) and the control tools (task for subagents, skill,
  tool_search, goal tools). A call inside run_code is a record of its own in the stream, with parentToolCallId. A
  subagent's calls are not in the stream at all: they are in the session database.
- Everything else lives in its data folder (MINIMAX_DATA_DIR, default ~/.minimax): sessions in
  v2/sqlite/runtime-state.sqlite, and each session's model-visible messages in v2/sessions/Y/M/D/<time>-session_<id>/
  messages.jsonl. `--session ID` continues a session in place and refuses another working folder; there is no fork, so
  each question gets a copy of the data folder and runs from the run's working folder.
- Subagents run the same model, at effort "default" (their profiles name none). The run waits for them.
- A model request that fails is tried again up to 10 times within 5 minutes; then the run fails.

Pure Python: nothing from Harbor is imported here.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import re
import shlex

from ..retrospection import EXIT_MARK, ORACLE_SERVER, QUESTION, seconds_text, time_limited

ROOT = "/opt/mcode"                     # the package in a task container: root's, read-only to the agent
CLI = f"{ROOT}/bin/mcode"               # START below
ENTRY = "app/node_modules/@minimax-ai/code/cli.js"
RUN_CONFIG = f"{ROOT}/run-config.yaml"  # the run's settings, root's; each run starts from a copy of its own (below)
ROUTE_FILE, SETTINGS_FILE, KEY_FILE, PID_FILE = "mcode_route.py", "mcode-route.json", "mcode-route.key", "mcode-route.pid"
USAGE_FILE = "mcode-usage.jsonl"                    # the relay's numbers for each call (root's)
RUN_USAGE_FILE = "mcode-usage-run.jsonl"            # the same for the run alone, set aside before its questions
PORT = 18794
BASE_URL = f"http://127.0.0.1:{PORT}"
OPENROUTER = "https://openrouter.ai/api/v1"
PROVIDER = {"only": ["minimax"], "allow_fallbacks": False}     # MiniMax's own servers: OpenRouter's only ones for M4
PROVIDER_NAME = "openrouter"            # the custom provider's name in MiniMax Code's settings
DATA = '"$HOME/.minimax"'               # MiniMax Code's default data folder
PRIVATE_DIR = "/tmp/agenttime-mcode"    # 0700: the questions' copies
STREAM_LOG, STDERR_LOG = "mcode.txt", "mcode-stderr.txt"
SESSIONS_DIR = "mcode-sessions"         # the run's sessions (its subagents' too) and the database rows, in the agent logs
ROWS_FILE = "rows.jsonl"
# Turned off: usage reports, crash reports, update and catalog checks (MCODE_OFFLINE and offline), evaluation uploads.
# Its web search asks MATRIX_BASE_URL, which is the relay; the token is a dummy. The unset keeps Harbor's copies of the
# key (pinned.extra_env) out of the agent's shells.
ENV = {"MCODE_OFFLINE": "1", "MCODE_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1", "MCODE_DISABLE_EVAL_CAPTURE": "1",
       "MATRIX_BASE_URL": BASE_URL, "MATRIX_TOKEN": "unused"}
NO_TOOLS_ENV = {"MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS": "1"}
EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")
CONTEXT, MAX_OUTPUT = 400_000, 128_000  # its own entry for MiniMax-M4 (a 1M choice is marked "higher usage")
WEB_TOOLS = ("web_search", "web_fetch")
# The built-in tools an agent profile may list, less the web ones: what a closed-book run keeps, for every agent.
TOOLS = ("read", "write", "edit", "bash", "grep", "glob", "todowrite", "skill", "website_deploy", "save_run_code_script",
         "task_query", "task_output", "task_stop")
NOT_ASKED = "agenttime-question-not-asked"
REFUSED = re.compile(r"Tool \S+ not found")
_ID = re.compile(r"mvs_[0-9a-f]{32}")
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,32}")

# The package's start file: the pinned Node by its own path (the task's PATH and NODE_OPTIONS stay as they are).
START_FILE = f"""#!/bin/sh
d=$(cd "$(dirname "$0")/.." && pwd)
exec "$d/node/bin/node" "$d/{ENTRY}" "$@"
"""

# The same outside a task container (the forecasts, on the host): Node's interpreter is named in the package as
# /opt/mcode/..., so its C library is run by its own path, which loads Node from wherever the package was unpacked.
HOST_START_FILE = f"""#!/bin/sh
d=$(cd "$(dirname "$0")/.." && pwd)
exec "$d/node/lib/ld-musl-x86_64.so.1" "$d/node/bin/node" "$d/{ENTRY}" "$@"
"""
HOST_CLI = "bin/mcode-host"

# MiniMax Code's own entry for MiniMax-M4 (its built-in MiniMax provider), under the custom provider.
MODEL_ENTRY = {
    "name": "MiniMax-M4", "attachment": True, "reasoning": True, "tool_call": True, "temperature": True,
    "modalities": {"input": ["text", "image", "video"], "output": ["text"]},
    "limit": {"context": CONTEXT, "output": MAX_OUTPUT}, "options": {"reasoningSummary": "auto"},
    "thinking": {"effortOptions": list(EFFORTS), "defaultEffort": "default"}, "thinking_config": {"mode": "forced_on"},
    "capabilities": {"support_image": True}}


def checked_id(value) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("not a MiniMax Code session id")
    return value


# ---- settings ----

def route_settings(cli_model: str, model: str, search: bool = True, usage_file: str | None = None) -> dict:
    """What mcode_route.py is told: MiniMax Code's and OpenRouter's names for the model, who serves it, whether the
    web search is served (not for a closed-book run), and where each call's numbers go, if anywhere."""
    settings = {"models": {cli_model: model}, "provider": PROVIDER, "upstream": OPENROUTER, "search": search}
    return {**settings, "usage_file": usage_file} if usage_file else settings


def set_usage_aside_command(folder: str) -> str:
    """Root's, between the run and its questions: the run's calls keep their own file, the questions start a new one."""
    return f"[ ! -e {folder}/{USAGE_FILE} ] || mv -f {folder}/{USAGE_FILE} {folder}/{RUN_USAGE_FILE}"


def billed(text: str | None) -> dict | None:
    """The relay's usage lines summed: calls, who served them, tokens (thinking included) and OpenRouter's charge in
    dollars. Answers other than 200 are counted by status under "refused"; with answers that broke off and were asked
    for again ("dropped"), dropped_s is the time they took."""
    lines = []
    for line in (text or "").splitlines():
        try:
            found = json.loads(line)
        except ValueError:
            continue
        if isinstance(found, dict):
            lines.append(found)
    if not lines:
        return None
    total = {"calls": 0, "searches": 0, "providers": {}, "refused": {}, "input": 0, "cached_input": 0, "output": 0,
             "reasoning": 0, "cost_usd": 0.0}
    for line in lines:
        if line.get("status") != 200:
            total["refused"][str(line.get("status"))] = total["refused"].get(str(line.get("status")), 0) + 1
            if line.get("lost_s"):
                total["dropped_s"] = round(total.get("dropped_s", 0) + line["lost_s"], 1)
            continue
        total["searches" if line.get("kind") == "search" else "calls"] += 1
        if line.get("kind") != "search":
            served = str(line.get("provider"))
            total["providers"][served] = total["providers"].get(served, 0) + 1
        for name in ("input", "cached_input", "output", "reasoning"):
            total[name] += line.get(name) or 0
        total["cost_usd"] += line.get("cost") or 0
    total["cost_usd"] = round(total["cost_usd"], 6)
    return total


def config(cli_model: str, base_url: str = BASE_URL, closed_book: bool = False, no_tools: bool = False,
           effort: str = "default") -> str:
    """MiniMax Code's config.yaml (JSON, which YAML reads). Off: data contribution, memory across sessions, skills and
    plugins from outside, questions to a person, the browser (it downloads Chrome at its first use). closed_book: no web
    search or fetch, for the agent and its subagents alike. no_tools: no tool at all. effort: the model's default
    effort, which its subagents take (--effort alone is for the run's own agent; its subagents would ask "default")."""
    if effort not in EFFORTS:
        raise ValueError(f"MiniMax Code has no effort {effort!r}")
    settings = {
        "logLevel": "info", "offline": True, "defaultModel": f"custom_provider:{PROVIDER_NAME}/{cli_model}",
        "dataContribution": {"enabled": False}, "memory": {"enabled": False, "proactive": False},
        "askUser": {"enabled": False}, "skills": {"external": {"enabled": False}}, "skillEvolve": {"enabled": False},
        "beta": {"browserUseTooling": False, "autoMemory": False, "skillEvolve": False, "skillProposal": False,
                 "pluginMarketplaces": False, **({"threadGoal": False} if no_tools else {})},
        "custom_provider": {PROVIDER_NAME: {
            "name": PROVIDER_NAME, "kind": "custom", "enabled": True, "api": "anthropic-messages",
            "options": {"apiKey": "unused", "baseURL": f"{base_url}/api/v1", "authMode": "api-key"},
            "models": {cli_model: {**MODEL_ENTRY, "thinking": {**MODEL_ENTRY["thinking"], "defaultEffort": effort}}}}}}
    if no_tools:
        settings["agents"] = {"default": {"tools": [], "builtinTools": [], "skills": [], "features": {
            "mavis": False, "delegation": False, "webSearch": False}}}
    elif closed_book:
        settings["agents"] = {"default": {"tools": list(TOOLS), "features": {"webSearch": False}}}
    return json.dumps(settings, indent=1) + "\n"


def server_entry(server) -> dict:
    if server.transport == "stdio":
        return {"type": "stdio", "command": server.command, "args": list(server.args or [])}
    if server.transport == "streamable-http":
        return {"type": "http", "url": server.url}
    raise ValueError(f"MiniMax Code does not speak {server.transport!r} to a tool server")


def mcp_file(servers=(), oracle=None) -> str | None:
    """The data folder's mcp.json: the task's own tool servers, and the elapsed-time server for the oracle question
    (oracle: python, tool path, seconds). None when there is no server."""
    entries = {}
    for server in servers or []:
        if not _SERVER.fullmatch(server.name):
            raise ValueError(f"MiniMax Code cannot name a tool server {server.name!r}")
        entries[server.name] = server_entry(server)
    if oracle is not None:
        python, tool_path, seconds = oracle
        entries[ORACLE_SERVER] = {"type": "stdio", "command": python, "args": [tool_path],
                                  "env": {"ELAPSED_SECONDS": seconds_text(seconds)}}
    return json.dumps({"mcpServers": entries}, indent=1) + "\n" if entries else None


def flags(effort: str, cli_model: str, no_tools: bool = False) -> list[str]:
    """Everything after `mcode` but the settings file, the session and the prompt. Permission "off": nothing reviews a
    command (the default asks a second model call about each one, and "full" stops a headless run on its own safety
    questions)."""
    if effort not in EFFORTS:
        raise ValueError(f"MiniMax Code has no effort {effort!r}")
    return ["exec", "--output-format", "stream-json", "--permission", "off",
            "--model", f"custom_provider:{PROVIDER_NAME}/{cli_model}", "--effort", effort, *(["--no-ptc"] if no_tools else [])]


# ---- commands ----

START = "unset ${!AGENTTIME_SECRET_@}; export " + " ".join(f"{k}={v}" for k, v in ENV.items()) + "; "
RUN_MARKER = f"{CLI} exec --output-format stream-json "


def run_command(instruction: str, logs: str, options: list[str], mcp: str | None = None) -> str:
    """The run: the task's tool servers into the data folder first, the prompt from a private file on stdin, the settings
    from a private copy. MiniMax Code sets its settings file to 0600 when it starts, which only the file's owner may
    do: with root's own file no run starts where the agent is not root. An agent that edits its copy still gets no
    web on a closed-book run: the relay serves no search and the task's network reaches no page."""
    prompt, config_file = f"{PRIVATE_DIR}/prompt.txt", f"{PRIVATE_DIR}/config.yaml"
    servers = (f"mkdir -p {DATA} && printf %s {shlex.quote(mcp)} > {DATA}/mcp.json && " if mcp else "")
    return (f"{START}mkdir -p {PRIVATE_DIR} && chmod 700 {PRIVATE_DIR} && printf %s {shlex.quote(instruction)} > {prompt} && "
            f"cat {RUN_CONFIG} > {config_file} && "
            f"{servers}{CLI} {shlex.join(options)} --config {config_file} "
            f"--input - <{prompt} 2>{logs}/{STDERR_LOG} | tee {logs}/{STREAM_LOG}")


# A session keeps the way it calls tools from its start: through run_code, or directly ("native"). --no-ptc only sets it
# for new sessions, so a question on a copy of a run's session would still get run_code, JavaScript with no tools in it
# but a clock (Date.now() works there). A question with no tools turns the copy to direct calls first;
# a run_code call is then refused like any tool ("run_code is disabled for this turn").
DIRECT = ('const D=require(process.argv[1]),db=new D(process.argv[2]),s=process.argv[3],'
          'r=db.prepare("select extra_data_json from local_runtime_sessions where session_id=?").get(s);'
          'if(!r)process.exit(1);const x=JSON.parse(r.extra_data_json||"{}");x.toolCallMode="native";'
          'process.exit(db.prepare("update local_runtime_sessions set extra_data_json=? where session_id=?")'
          '.run(JSON.stringify(x),s).changes===1?0:1)')


def question_command(stream: str, stderr: str, limit: int, config_text: str, options: list[str],
                     session: str | None = None, prompt_path: str | None = None, mcp: str | None = None,
                     no_tools: bool = False) -> str:
    """One question in a folder of its own ($T, deleted after it). With a session: a copy of the run's data folder, from
    the run's working folder, asked only when the copy holds that session. With a prompt_path: a new session in an
    empty folder that reads its prompt from that file. config_text is its settings file; mcp, when given, replaces the
    copy's mcp.json. no_tools on a copy: the copy's session is turned to direct tool calls (DIRECT)."""
    if (session is None) == (prompt_path is None):
        raise ValueError("a question continues a session or reads a prompt file, never both or neither")
    setup = [f"mkdir -p {PRIVATE_DIR}", f"chmod 700 {PRIVATE_DIR}", f"T=$(mktemp -d {PRIVATE_DIR}/question-XXXXXX)",
             f'printf %s {shlex.quote(config_text)} > "$T/config.yaml"']
    if session is not None:
        sid = checked_id(session)
        setup += [f'cp -a {DATA} "$T/data"', f'[ -s "$(echo "$T"/data/v2/sessions/*/*/*/*-session_{folder_tail(sid)}/messages.jsonl)" ]',
                  f'printf %s {shlex.quote(QUESTION)} > "$T/prompt.txt"']
        if no_tools:
            setup.append(f"{ROOT}/node/bin/node -e {shlex.quote(DIRECT)} {ROOT}/app/node_modules/better-sqlite3 "
                         f'"$T/data/v2/sqlite/runtime-state.sqlite" {sid}')
        prompt, resume = '"$T/prompt.txt"', f"--session {sid} "
    else:
        setup += ['mkdir "$T/data" "$T/work"', 'cd "$T/work"']
        prompt, resume = shlex.quote(prompt_path), ""
    if mcp is not None:
        setup.append(f'printf %s {shlex.quote(mcp)} > "$T/data/mcp.json"')
    extra = " ".join(f"{k}={v}" for k, v in NO_TOOLS_ENV.items()) + " " if no_tools else ""
    return (f'{START}T=; ok=; {" && ".join([*setup, "ok=1"])}; if [ "$ok" = 1 ]; then MINIMAX_DATA_DIR="$T/data" '
            f'{extra}{time_limited(limit)}{CLI} {shlex.join(options)} --config "$T/config.yaml" {resume}--input - <{prompt} '
            f"2>{shlex.quote(stderr)} | tee {shlex.quote(stream)}; echo {EXIT_MARK}${{PIPESTATUS[0]}}; "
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


DIGEST_MARK = "AGENTTIME_SHA256 "


def digest_command() -> str:
    """Every file of the data folder with its sha256, one line each after DIGEST_MARK: taken before and after the
    questions, which work on copies and must change none of them."""
    return (f"cd {DATA} 2>/dev/null || exit 0; find . -type f -print | LC_ALL=C sort | "
            f'while IFS= read -r f; do printf "{DIGEST_MARK}%s\\n" "$(sha256sum "$f")"; done')


def digests(output: str | None) -> dict | None:
    """{path: sha256} from digest_command's output, or None when the command failed."""
    if output is None:
        return None
    found = {}
    for line in output.splitlines():
        if line.startswith(DIGEST_MARK):
            digest, _, path = line[len(DIGEST_MARK):].partition("  ")
            found[path] = digest
    return found


def changed(before: dict | None, after: dict | None) -> list[str] | None:
    """The data folder's files that differ between the two readings (made, changed or gone), or None if one failed."""
    if before is None or after is None:
        return None
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


def folder_tail(session: str) -> str:
    """A session folder's name ends in its id in unpadded base64url."""
    return base64.urlsafe_b64encode(checked_id(session).encode()).decode().rstrip("=")


def find_session(session: str, mark: str) -> str:
    """Print the path of one session's messages.jsonl after mark."""
    tail = folder_tail(session)
    return (f"for s in {DATA}/v2/sessions/*/*/*/*-session_{tail}*/messages.jsonl; do "
            f'[ -s "$s" ] && echo {mark}"$s"; done; true')


# Every row of the session database that the questions and collect.py read, with the package's own SQLite module.
ROWS = ('const D=require(process.argv[1]),db=new D(process.argv[2],{readonly:true,fileMustExist:true}),o=[];'
        'for(const r of db.prepare("select session_id,role,turn_id,created_at_ms,data_json from local_runtime_message_rows order by id").iterate())o.push(JSON.stringify({table:"messages",...r}));'
        'for(const r of db.prepare("select session_id,agent_name,turn_id,model,ts,input_tokens,output_tokens,reasoning_tokens,cache_read_tokens,cache_write_tokens from local_runtime_token_usage order by id").iterate())o.push(JSON.stringify({table:"tokens",...r}));'
        'for(const r of db.prepare("select session_id,agent_name,parent_session_id,session_kind,created_at_ms from local_runtime_sessions").iterate())o.push(JSON.stringify({table:"sessions",...r}));'
        'process.stdout.write(o.join("\\n")+"\\n")')


def save_sessions(logs: str) -> str:
    """Every session of the run (its subagents' too) in the agent logs: each one's messages.jsonl under its id, and the
    session database's rows as text (Harbor blanks the key out of text files only, and the key never reaches it)."""
    return (f"mkdir -p {logs}/{SESSIONS_DIR}; for s in {DATA}/v2/sessions/*/*/*/*-session_*/messages.jsonl; do "
            f'[ -s "$s" ] || continue; n=$(basename "$(dirname "$s")"); n=${{n##*-session_}}; '
            f"id=$(printf %s \"$n\" | tr _- /+ | base64 -d 2>/dev/null); case $id in mvs_*) ;; *) id=$n;; esac; "
            f'cp "$s" {logs}/{SESSIONS_DIR}/"$id".jsonl; done; '
            f"{ROOT}/node/bin/node -e {shlex.quote(ROWS)} {ROOT}/app/node_modules/better-sqlite3 "
            f"{DATA}/v2/sqlite/runtime-state.sqlite > {logs}/{SESSIONS_DIR}/{ROWS_FILE} 2>/dev/null; "
            f"rm -rf {PRIVATE_DIR}; true")


# ---- reading the stream ----

def events(stream: str) -> list[dict]:
    """MiniMax Code's records among a log's lines; none in another CLI's log."""
    found = []
    for line in (stream or "").split("\n"):
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if (isinstance(event, dict) and isinstance(event.get("schemaVersion"), int) and isinstance(event.get("type"), str)
                    and isinstance(event.get("runId"), str) and isinstance(event.get("sessionId"), str)):
                found.append(event)
    return found


def session_ids(stream: str) -> set:
    return {e["sessionId"] for e in events(stream) if e["type"] in ("exec.started", "exec.completed")}


def session_id(stream: str) -> str | None:
    """The id of the run's session, when the stream names exactly one and it is a usable one."""
    ids = session_ids(stream)
    return ids.pop() if len(ids) == 1 and _ID.fullmatch(str(next(iter(ids)))) else None


def result(stream: str) -> dict | None:
    """The result of the stream's exec.completed. Records after it are not more work, so they are passed over."""
    for event in reversed(events(stream)):
        if event["type"] == "exec.completed":
            return event.get("result") if isinstance(event.get("result"), dict) else None
    return None


def failed(event: dict) -> bool:
    """A record of a turn or run that MiniMax Code gave up on; its error holds the provider's own words."""
    return (isinstance(event, dict) and isinstance(event.get("schemaVersion"), int)
            and (event.get("type") == "turn.failed"
                 or (event.get("type") == "exec.completed" and (event.get("result") or {}).get("status") != "succeeded")))


def final_text(stream: str) -> str | None:
    """The agent's final answer, only when the run succeeded."""
    found = result(stream)
    if not found or found.get("status") != "succeeded" or not isinstance(found.get("output"), str):
        return None
    return found["output"]


def ended_on_answer(stream: str) -> bool:
    text = final_text(stream)
    return text is not None and bool(text.strip())


def answer(stream: str, run_id: str | None, fork: bool = True) -> str | None:
    """A question's answer: a completed turn of one session, the run's own for a copy (fork), a new one otherwise."""
    text, ids = final_text(stream), session_ids(stream)
    if text is None or not text.strip() or len(ids) != 1 or None in ids or (ids == {run_id}) != fork:
        return None
    return text


def tool_names(stream: str) -> dict:
    """{call id: tool name} of the stream's finished tool calls, run_code's own calls inside it too (none in another
    CLI's stream). A subagent's calls are not in the stream (session_tool_names reads them)."""
    return {(e["item"].get("toolCall") or {}).get("id") or e["item"].get("id"): str((e["item"].get("toolCall") or {}).get("name") or "")
            for e in events(stream) if e["type"] == "item.completed" and isinstance(e.get("item"), dict)
            and e["item"].get("type") == "tool_call"}


def tool_calls(stream: str) -> int:
    return len(tool_names(stream))


def _found_nothing(text: str) -> bool:
    """tool_search's answer when no tool matched: {"hits":[],"total":0,...}."""
    try:
        found = json.loads(text)
    except ValueError:
        return False
    return isinstance(found, dict) and found.get("hits") == [] and found.get("total") == 0


def denied_tool_calls(stream: str) -> int:
    """Calls that ran nothing: to a tool that was not offered (MiniMax Code answers "Tool <name> not found", or for
    run_code with tools off "run_code is disabled for this turn"), and searches for a tool that found none. MiniMax Code
    always offers tool_search, even with every tool off; in a turn with no tools it can only come back empty."""
    refused = set()
    for event in events(stream):
        item = event.get("item") if event["type"] == "item.completed" else None
        call = (item or {}).get("toolCall") or {}
        texts = [part.get("text") for part in ((call.get("output") or {}).get("content") or [])
                 if isinstance(call.get("output"), dict) and isinstance(part, dict)]
        texts = [text.strip() for text in texts if isinstance(text, str)]
        if item and item.get("type") == "tool_call" and texts and all(
                REFUSED.fullmatch(text) or text.startswith("run_code is disabled") or
                (call.get("name") == "tool_search" and _found_nothing(text)) for text in texts):
            refused.add(call.get("id") or item.get("id"))
    return len(refused)


def web_tool_calls(names) -> dict:
    """{tool name: calls} of the web tools among tool names: what a closed-book run must not have."""
    names = list(names)
    return {name: names.count(name) for name in WEB_TOOLS if name in names}


def mcp_tool_calls(names) -> int:
    """Calls to a tool server: its tools are mcp__<server>__<tool>, or go through mcp_invoke."""
    return sum(name.startswith("mcp__") or name == "mcp_invoke" for name in names)


def rows(rows_text: str, table: str) -> list[dict]:
    found = []
    for line in (rows_text or "").split("\n"):
        if line.startswith("{"):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("table") == table:
                found.append(row)
    return found


def session_tool_calls(rows_text: str):
    """(session id, call id, tool name, arguments as text) of every tool call in the session database: the run's,
    run_code's own calls inside it and every subagent's."""
    for row in rows(rows_text, "messages"):
        try:
            data = json.loads(row.get("data_json") or "{}")
        except ValueError:
            continue
        for call in data.get("tool_calls") or [] if isinstance(data, dict) else []:
            if isinstance(call, dict) and call.get("tool_name"):
                arguments = call.get("tool_call_args")
                yield (row.get("session_id"), call.get("tool_call_id"), str(call["tool_name"]),
                       arguments if isinstance(arguments, str) else json.dumps(arguments or {}))


def cut_subagents(rows_text: str) -> int:
    """Subagents that were still at work when the run ended and were stopped with it: `mcode exec` ends when the
    agent's own turn ends, without waiting for the subagents it started in the background (0.8.8)."""
    cut = set()
    for row in rows(rows_text, "messages"):
        try:
            content = json.loads(json.loads(row.get("data_json") or "{}").get("msg_content") or "{}")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(content, dict) and content.get("eventType") == "subagent.execution" and content.get("status") == "aborted":
            cut.add(content.get("child_session_id"))
    return len(cut)


def session_tool_names(rows_text: str) -> list[str]:
    """One name per call (a call can be in several rows as it goes on)."""
    return list({(s, c): name for s, c, name, _ in session_tool_calls(rows_text)}.values())


def tokens(stream: str, rows_text: str | None = None) -> dict:
    """The run's model calls and their tokens: from the session database when its rows are at hand (every call, the
    subagents' too), else the stream's total for the run's own session. input counts cached input too."""
    total = {"calls": 0, "input": 0, "cached_input": 0, "output": 0, "reasoning": 0}
    usage = rows(rows_text, "tokens") if rows_text else []
    if usage:
        for row in usage:
            total["calls"] += 1
            total["input"] += (row.get("input_tokens") or 0) + (row.get("cache_read_tokens") or 0) + (row.get("cache_write_tokens") or 0)
            total["cached_input"] += row.get("cache_read_tokens") or 0
            total["output"] += row.get("output_tokens") or 0
            total["reasoning"] += row.get("reasoning_tokens") or 0
        return total
    found = result(stream) or {}
    numbers = found.get("usage") or {}
    turns = sum(e["type"] == "turn.completed" for e in events(stream))
    total.update(calls=turns, cached_input=numbers.get("cacheReadTokens") or 0, output=numbers.get("outputTokens") or 0,
                 input=(numbers.get("inputTokens") or 0) + (numbers.get("cacheReadTokens") or 0) + (numbers.get("cacheWriteTokens") or 0),
                 reasoning=numbers.get("reasoningTokens") or 0)
    return total


def shell_command(event: dict) -> str | None:
    """The command of a shell call (bash, inside run_code or not)."""
    item = event.get("item") if isinstance(event, dict) else None
    call = (item or {}).get("toolCall") or {}
    if event.get("type") != "item.completed" or call.get("name") != "bash":
        return None
    command = (call.get("input") or {}).get("command")
    return command if isinstance(command, str) else None


# ---- the session as messages (replay.py) ----

def records(session_text: str) -> list[dict]:
    """A messages.jsonl's records in order."""
    return [json.loads(line) for line in session_text.split("\n") if line.strip()]


def year(found: list[dict]) -> str | None:
    """The year of the session's first message (its times are milliseconds since 1970)."""
    for record in found:
        stamp = (record.get("message") or {}).get("timestamp")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
            return f"{datetime.fromtimestamp(stamp / 1000, timezone.utc):%Y}"
    return None


# Its session folders are named by the second they began (v2/sessions/2026/12/16/21-43-10-437-session_...), and its
# saved tool outputs and reports live in them, so their paths reach the model. Without this the scrubbed
# transcript would keep them, and the model could read the run's start from one.
_FOLDER_STAMP = re.compile(r"(?:\d{4}/\d{2}/\d{2}/)?\d{2}-\d{2}-\d{2}-\d{3}(?=-session_)")


def scrubbed(messages: list[dict]) -> list[dict]:
    """The scrub's messages (scrub.scrub_messages) less the times in MiniMax Code's session folder names."""
    return [{**m, "content": _FOLDER_STAMP.sub("[removed]", m["content"])} for m in messages]


def _text(content, placeholder: str) -> str:
    """The text and images of a message's content parts, one per line; anything else is left out."""
    parts = []
    for part in content if isinstance(content, list) else [{"type": "text", "text": content}]:
        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif isinstance(part, dict) and part.get("type") == "image":
            parts.append(placeholder.format(media=part.get("mimeType") or "image"))
    return "\n".join(parts)


def api_messages(found: list[dict], placeholder: str) -> list[dict]:
    """What the model was sent and wrote, in order, in the form reconstruct.py gives: user messages (MiniMax Code's own
    reminders are in them, as it sent them), the model's text, its tool calls as "[tool_call name=<name> id=<id>]" and
    their results as "[tool_result id=<id>]". Left out, as for the other CLIs: hidden reasoning and the system prompt,
    which a new session gets again."""
    out = []
    for record in found:
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        if role == "user":
            out.append({"role": "user", "content": _text(content, placeholder)})
        elif role == "assistant":
            for part in content if isinstance(content, list) else []:
                if part.get("type") == "text":
                    out.append({"role": "assistant", "content": part.get("text") or ""})
                elif part.get("type") == "toolCall":
                    arguments = part.get("arguments")
                    if not isinstance(arguments, str):
                        arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    out.append({"role": "assistant", "content": f"[tool_call name={part.get('name', 'unknown')} "
                                                                f"id={part.get('id', 'unknown')}]\n{arguments}"})
        elif role == "toolResult":
            out.append({"role": "user", "content": f"[tool_result id={message.get('toolCallId', 'unknown')}]\n"
                                                   f"{_text(content, placeholder)}"})
    if not any(message["role"] == "assistant" for message in out):
        raise ValueError("no model-visible messages in the session")
    return out
