"""Gemini in Antigravity's CLI (agy): the closed-book switch, the five recall questions, and the rules that read agy's
output. Pure Python; imports nothing from the task framework. antigravity.py uses it.

What agy writes, as seen on 1.5.22 and 1.5.30:
- stream-json on stdout, one JSON object per line with an "event" key: "init" (the conversation id at the top level;
  init.tools is agy's whole catalog, not the tools the model is offered), "step_update" (conversation_id, step_index,
  step_type such as user_input, agent_response, tool or system_message, state ACTIVE, DONE or ERROR, and tool_name on
  a tool step) and "result" (conversation_id, status, response). A run or turn that ends on its own ends with an
  agent_response step in state DONE (agy's result status can be stale, the last step is not).
- a transcript of every step, $HOME/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl:
  USER_INPUT, PLANNER_RESPONSE (text, hidden thinking, tool_calls [{name, args}]), GENERIC (a tool's result, in call
  order), SYSTEM_MESSAGE and ERROR_MESSAGE records, each with step_index, source, status and created_at.
- the conversation, $HOME/.gemini/antigravity-cli/conversations/<id>.db. `agy --conversation <id>` continues it in
  place. When the file is missing agy starts a new conversation and says so only on stderr.

The questions (retrospection.CONDITIONS). agy has no fork in print mode, so every question runs agy with HOME set to a new
folder under the private folder, deleted after the question:
- native, context-only, oracle: the folder holds a copy of the run's whole ~/.gemini (the login is a link there, so
  only the link is copied) and agy continues the copy of the run's conversation with --conversation <id> and the
  question as --prompt, in the run's working folder, with the run's flags. context-only adds a no-tool agent file
  (which still offers agy's built-in manage_task) and a hooks.json that refuses every tool call (no_tool_hooks: since
  1.5.30 a continued conversation keeps the tools it was created with); oracle adds the elapsed-time server to the
  copy's mcp_config.json. The run's own ~/.gemini is never written to.
- replay, scrubbed: the folder holds only a link to the login, the run's settings, the no-tool agent file and the
  same hooks.json; agy starts a new conversation in an empty folder and reads the transcript prompt as stream-json
  user lines on stdin: one line (a prompt of up to 2 MB cannot be one command-line argument), or several when the
  prompt is longer than PART_BYTES (USER_LINES: 1.5.30 cuts a long user message).
After agy exits, the question's new transcript records follow a TRAJECTORY_MARK line in its stream file, so a tool call
the stream missed is still counted (tool_calls takes the larger of the two counts).
"""
from __future__ import annotations

import json
import re
import shlex

from ..retrospection import EXIT_MARK, ORACLE_SERVER, QUESTION, SCORED, seconds_text, time_limited

STREAM_LOG = "antigravity-cli.stream.jsonl"     # the run's stream-json (Harbor's own name for it)
STDERR_LOG = "antigravity-cli.stderr.log"
PRIVATE_DIR = "/tmp/agenttime-agy-private"      # mode 700: the login, and each question's HOME while it runs
TOKEN_NAME = "antigravity-oauth-token"          # the one login file of agy up to 1.5.22
# agy 1.5.30 saves a sign-in as two files (...-unified and ...-unified-session). Such a sign-in is kept
# as one JSON file, {LOGIN_BUNDLE: {HOME-relative path: the file's text}}, so a login stays one private file.
LOGIN_BUNDLE = "agenttime_agy_login"
_LOGIN_PATH = re.compile(r"\.[A-Za-z0-9_-]+(/[A-Za-z0-9_][A-Za-z0-9_.-]*)+")
CLI_DIR = ".gemini/antigravity-cli"             # under HOME
AGENTS_DIR = ".gemini/config/agents"
MCP_CONFIG = ".gemini/config/mcp_config.json"
NO_UPDATE = "AGY_CLI_DISABLE_AUTO_UPDATE=true"  # the pinned binary must not update itself
CLOSED_BOOK_AGENT = "agenttime-closed-book"
NO_TOOL_AGENT = "agenttime-no-tools"
HOOKS = ".gemini/config/hooks.json"
DENIED = "tool call denied"     # how agy 1.5.30 starts the error of a tool step that a PreToolUse hook refused
PART_BYTES = 150_000            # agy 1.5.30 keeps a user message whole up to about 190 KB and cuts a longer one
# The closed-book run's tools: agy 1.5.22's default set less its web search and
# the subagent tools, whose subagents would get web search of their own. agy runs search_web on Google's side, so only
# leaving it out of the offered tools turns it off. A model file's flags.closed_book_tools replaces this list.
DEFAULT_TOOLS_1_5_22 = ("ask_question", "define_subagent", "edit_file", "invoke_subagent", "manage_subagents",
                        "manage_task", "read_file", "run_command", "run_workflow", "schedule", "search_web",
                        "send_message", "swarm", "update_steps", "write_file")
SUBAGENT_TOOLS = ("define_subagent", "invoke_subagent", "manage_subagents", "send_message", "swarm")
WEB_TOOLS = ("search_web", "read_url_content")
CLOSED_BOOK_TOOLS = tuple(t for t in DEFAULT_TOOLS_1_5_22 if t not in WEB_TOOLS + SUBAGENT_TOOLS)
TASK_BODY = "Complete the task in the user message and provide your final answer."
NO_TOOL_BODY = "Answer the user's latest message."
ORACLE_TOOL = "mcp_elapsed_elapsed_seconds"     # the oracle's tool as agy offers it
TRAJECTORY_MARK = "agenttime-agy-trajectory"
NOT_ASKED = "agenttime-agy-question-not-asked"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOOL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_DONE = ("DONE", "ERROR", "FAILED")


def cli_version(text: str) -> str:
    """The version in `agy --version` output ("agy version 1.3.4" gives 1.3.4); the whole text when it has none."""
    found = _VERSION.search(text or "")
    return found.group(0) if found else (text or "").strip()


def checked_id(conversation) -> str:
    """A conversation id that is safe in a path and a shell word; ValueError otherwise."""
    if not isinstance(conversation, str) or not _ID.fullmatch(conversation):
        raise ValueError("not a conversation id")
    return conversation


def tool_names(tools) -> tuple:
    """A tool list for an agent file: names only, no duplicates; ValueError otherwise."""
    tools = tuple(tools)
    if any(not isinstance(t, str) or not _TOOL.fullmatch(t) for t in tools) or len(set(tools)) != len(tools):
        raise ValueError("closed-book tools must be distinct tool names")
    return tools


def transcript_path(conversation) -> str:
    """The conversation's transcript, relative to HOME."""
    return f"{CLI_DIR}/brain/{checked_id(conversation)}/.system_generated/logs/transcript_full.jsonl"


def stderr_file(condition: str) -> str:
    return "retrospection-stderr.txt" if condition == SCORED else f"recall-{condition}-stderr.txt"


# ---- agent files (~/.gemini/config/agents/<name>.md, chosen with --agent <name>) ----

def agent_file(front: dict, body: str) -> str:
    """Markdown with YAML front matter; lists and booleans written as JSON, which YAML reads."""
    lines = [f"{key}: {json.dumps(value) if isinstance(value, (list, bool)) else value}" for key, value in front.items()]
    return "\n".join(["---", *lines, "---", body, ""])


def closed_book_agent(tools=CLOSED_BOOK_TOOLS) -> str:
    """The closed-book run's agent: agy's default prompt sections kept, the tools listed and no others."""
    return agent_file({"name": CLOSED_BOOK_AGENT, "description": "Complete the supplied task without the web.",
                       "mainAgent": True, "subagent": False, "inheritMcp": True, "tools": list(tool_names(tools))},
                      TASK_BODY)


def no_tool_agent() -> str:
    """The questions offered no tool: no default components, tools: [], which leaves only agy's built-in manage_task.
    Calling it is a tool call, so such an answer does not count."""
    return agent_file({"name": NO_TOOL_AGENT, "description": "Answer without tools.", "excludeDefaultComponents": True,
                       "tools": []}, NO_TOOL_BODY)


def no_tool_hooks() -> str:
    """hooks.json that refuses every tool call (agy's own PreToolUse hook, matcher "*", answer "deny").

    agy 1.5.30 binds a conversation's tools when the conversation is created: a copy of the run's conversation
    continued with --agent agenttime-no-tools still runs run_command. With this file the call ends as a tool step in state
    ERROR whose error starts with DENIED, nothing runs and nothing of the tool reaches the model
    (denied_tool_calls)."""
    deny = json.dumps({"decision": "deny", "reason": "No tool is available for this question."}, sort_keys=True)
    handler = {"type": "command", "command": f"printf %s {shlex.quote(deny)}", "timeout": 10}
    return json.dumps({NO_TOOL_AGENT: {"PreToolUse": [{"matcher": "*", "hooks": [handler]}]}}, sort_keys=True)


def write_command(directory: str, name: str, text: str) -> str:
    """Write text to directory/name (directory may hold $HOME or $T, inside double quotes)."""
    return f'mkdir -p "{directory}" && printf %s {shlex.quote(text)} > "{directory}/{name}"'


def oracle_entry(python: str, tool_path: str, seconds: float) -> dict:
    """The elapsed-time server in agy's mcp_config.json, its tool loaded at once."""
    return {"command": python, "args": [tool_path], "env": {"ELAPSED_SECONDS": seconds_text(seconds)},
            "tools": {"elapsed_seconds": {"eager": True}}}


def mcp_config(servers) -> str:
    """The task's own tool servers as agy's mcp_config.json. Harbor 0.23.0 lists them in settings.json only, which agy
    1.5.30 does not read for this: from settings.json the model has no such tool, from this file it calls it."""
    found = {}
    for server in servers:
        found[server.name] = ({"command": server.command, "args": list(server.args or [])}
                              if server.transport == "stdio" else {"url": server.url})
    return json.dumps({"mcpServers": found}, indent=2)


# Merges one server into an mcp_config.json (argv: path, server name, entry as JSON); run with the container's python.
MERGE_MCP = ("import json,os,sys\n"
             "path,name,entry=sys.argv[1],sys.argv[2],json.loads(sys.argv[3])\n"
             "try:\n"                                 # agy 1.5.30 makes this file empty (0 bytes)
             "    config=json.load(open(path))\n"
             "except (OSError,ValueError):\n"
             "    config={}\n"
             "config=config if isinstance(config,dict) else {}\n"
             "config.setdefault('mcpServers',{})[name]=entry\n"
             "os.makedirs(os.path.dirname(path),exist_ok=True)\n"
             "json.dump(config,open(path,'w'),indent=2)\n")
# The stream-json user lines of a text file (argv: the file, the most bytes of text in one line). A text within the
# limit is one line. agy 1.5.30 cuts a user message above about 190 KB (it keeps the head and puts "<truncated N bytes>"
# for the rest, so the question at the end would be lost). A longer text therefore goes as several messages of one
# conversation, each cut at a line break where there is one, the last holding at least the text's final quarter-limit
# bytes whole (the question); agy runs a turn per line, and the last turn's answer is the question's. Every part but the
# last ends with PART_END, so a part the CLI cut anyway shows in agy's own record of it (prompt_cut).
PART_MORE = "[Part {k} of {n} of one long message. The rest follows in the next message. Reply with only: OK]\n\n"
PART_LAST = "[Part {n} of {n} of the long message, its end.]\n\n"
PART_END = "\n\n[End of part {k} of {n}.]"
USER_LINES = ("import json,sys\n"
              "data=open(sys.argv[1],encoding='utf-8').read().encode('utf-8')\n"
              "limit=int(sys.argv[2])\n"
              "parts=[]\n"
              "while len(data)>limit:\n"
              "    end=min(limit,len(data)-limit//4)\n"
              "    cut=data.rfind(b'\\n',limit//2,end)+1 or end\n"
              "    while cut>1 and (data[cut]&0xC0)==0x80:\n"      # never inside a UTF-8 character
              "        cut-=1\n"
              "    parts.append(data[:cut])\n"
              "    data=data[cut:]\n"
              "parts.append(data)\n"
              "n=len(parts)\n"
              f"more,last,end={PART_MORE!r},{PART_LAST!r},{PART_END!r}\n"
              "for k,part in enumerate(parts,1):\n"
              "    text=part.decode('utf-8')\n"
              "    if n>1:\n"
              "        text=(more if k<n else last).format(k=k,n=n)+text+(end.format(k=k,n=n) if k<n else '')\n"
              "    line={'event':'user','message':{'content':[{'text':text,'type':'text'}]}}\n"
              "    sys.stdout.write(json.dumps(line,sort_keys=True,separators=(',',':'))+'\\n')\n")


# ---- commands ----

def login_files(data: bytes) -> dict:
    """{HOME-relative path: content} of a stored login: the one-file login as it is, or the files of a bundle. A
    bundle's paths are plain dot-folder paths with different file names (each is linked from PRIVATE_DIR by name)."""
    try:
        document = json.loads(data)
    except ValueError:
        document = None
    bundle = document.get(LOGIN_BUNDLE) if isinstance(document, dict) else None
    if bundle is None:
        return {f"{CLI_DIR}/{TOKEN_NAME}": data}
    names = [path.rsplit("/", 1)[-1] for path in bundle] if isinstance(bundle, dict) else []
    if (not names or len(set(names)) != len(names)
            or any(not isinstance(p, str) or not _LOGIN_PATH.fullmatch(p) or ".." in p for p in bundle)
            or any(not isinstance(text, str) or not text for text in bundle.values())):
        raise ValueError("malformed Antigravity login bundle")
    return {path: text.encode() for path, text in bundle.items()}


ONE_FILE_LOGIN = (f"{CLI_DIR}/{TOKEN_NAME}",)


def link_login(paths, home: str, outside_only: bool = False) -> list:
    """Shell steps that link a login's files, uploaded to PRIVATE_DIR under their own names, into a HOME.
    outside_only: only the files outside ~/.gemini (a fork's HOME already holds a copy of the run's ~/.gemini)."""
    steps = []
    for path in paths:
        if outside_only and path.startswith(".gemini/"):
            continue
        folder, name = path.rsplit("/", 1)
        steps.append(f'mkdir -p "{home}/{folder}"')
        steps.append(f'ln -sf {PRIVATE_DIR}/{name} "{home}/{path}"')
    return steps


def agy_flags(model: str, effort: str, agent: str | None = None) -> str:
    """The flags after the binary, the run's and every question's."""
    return ('--dangerously-skip-permissions --print-timeout 0 --output-format stream-json --add-dir "$PWD" '
            f"--model {shlex.quote(model)} --effort {shlex.quote(effort)} "
            + (f"--agent {shlex.quote(agent)} " if agent else ""))


def run_command(binary: str, flags: str, instruction: str, logs: str) -> str:
    """The run: the instruction as --prompt, stdout tee'd to the stream log, stderr to its own log."""
    return (f"{NO_UPDATE} {binary} {flags}--prompt={shlex.quote(instruction)} "
            f"2>{logs}/{STDERR_LOG} </dev/null | tee {logs}/{STREAM_LOG}")


def _question(setup: list[str], launch: str, stream: str, transcripts: str) -> str:
    """The shell line of one question: make the question's HOME ($T), run agy only when every setup step worked, echo
    agy's exit code (or timeout's 124), add the question's transcript records to the stream, delete $T."""
    q = shlex.quote(stream)
    steps = " && ".join([f"T=$(mktemp -d {PRIVATE_DIR}/question-XXXXXX)", *setup, "ok=1"])
    return (f'A="$HOME/.local/bin/agy"; T=; ok=; {steps}; '
            f'if [ "$ok" = 1 ]; then {launch} | tee {q}; echo {EXIT_MARK}${{PIPESTATUS[0]}}; '
            f"{{ echo {TRAJECTORY_MARK}; {transcripts}; }} >> {q} 2>/dev/null; "
            f"else echo {NOT_ASKED}; fi; cd /; [ -n \"$T\" ] && rm -rf \"$T\"; true")


def fork_command(model: str, effort: str, agent: str | None, conversation: str, stream: str, stderr: str, limit: int,
                 settings: str, python: str = "python3", oracle=None, no_tools: bool = False,
                 login=ONE_FILE_LOGIN) -> str:
    """native, context-only (no_tools) and oracle: agy continues a copy of the run's conversation in a new HOME.

    The copy is the run's whole ~/.gemini (cp -a keeps the login a link). The question runs only when the copy holds
    the conversation's database, so agy never starts a new conversation with the run's tools in its place.
    """
    cid = checked_id(conversation)
    transcript = f'"$T/{transcript_path(cid)}"'
    setup = [f'R={transcript}', '{ cp -a "$HOME/.gemini" "$T/.gemini" 2>/dev/null; true; }',
             f'[ -s "$T/{CLI_DIR}/conversations/{cid}.db" ]',
             f'printf %s {shlex.quote(settings)} > "$T/{CLI_DIR}/settings.json"',
             *link_login(login, "$T", outside_only=True)]
    if no_tools:
        setup.append(write_command(f"$T/{AGENTS_DIR}", f"{NO_TOOL_AGENT}.md", no_tool_agent()))
        setup.append(write_command(*f"$T/{HOOKS}".rsplit("/", 1), no_tool_hooks()))
        agent = NO_TOOL_AGENT
    if oracle is not None:
        entry = json.dumps(oracle_entry(*oracle), sort_keys=True)
        setup.append(f'{shlex.quote(python)} -c {shlex.quote(MERGE_MCP)} "$T/{MCP_CONFIG}" {ORACLE_SERVER} '
                     f"{shlex.quote(entry)}")
    setup.append('{ n=0; [ -f "$R" ] && n=$(wc -l < "$R"); true; }')   # the transcript's lines before the question
    launch = (f'HOME="$T" {NO_UPDATE} {time_limited(limit)}"$A" {agy_flags(model, effort, agent)}'
              f"--conversation {cid} --prompt={shlex.quote(QUESTION)} 2>{shlex.quote(stderr)} </dev/null")
    return _question(setup, launch, stream, 'tail -n +$((n+1)) "$R"')


def transcript_command(model: str, effort: str, prompt_path: str, stream: str, stderr: str, limit: int, settings: str,
                       python: str = "python3", login=ONE_FILE_LOGIN, part_bytes: int = PART_BYTES) -> str:
    """replay and scrubbed: a new conversation in a new HOME (login link, the run's settings, the no-tool agent and
    hooks), in an empty folder, its prompt as stream-json user lines on stdin (one line unless it is longer than
    part_bytes)."""
    cli = f"$T/{CLI_DIR}"
    setup = [f'mkdir -p "{cli}" "$T/work"', *link_login(login, "$T"),
             f'printf %s {shlex.quote(settings)} > "{cli}/settings.json"',
             write_command(f"$T/{AGENTS_DIR}", f"{NO_TOOL_AGENT}.md", no_tool_agent()),
             write_command(*f"$T/{HOOKS}".rsplit("/", 1), no_tool_hooks()),
             f'{shlex.quote(python)} -c {shlex.quote(USER_LINES)} {shlex.quote(prompt_path)} {int(part_bytes)} '
             '> "$T/input.jsonl"',
             'cd "$T/work"']
    launch = (f'HOME="$T" {NO_UPDATE} {time_limited(limit)}"$A" {agy_flags(model, effort, NO_TOOL_AGENT)}'
              f'--input-format stream-json < "$T/input.jsonl" 2>{shlex.quote(stderr)}')
    return _question(setup, launch, stream, f'cat "{cli}"/brain/*/.system_generated/logs/transcript_full.jsonl')


# ---- reading the stream ----

def _objects(lines):
    for line in lines:
        line = line.strip()
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                yield value


def _parts(stream: str):
    """(agy's own stream lines, the transcript lines after TRAJECTORY_MARK)."""
    lines = (stream or "").splitlines()
    cut = next((n for n, line in enumerate(lines) if line.strip() == TRAJECTORY_MARK), len(lines))
    return lines[:cut], lines[cut + 1:]


def events(stream: str) -> list[dict]:
    """agy's stream-json events (objects with an "event" key), up to TRAJECTORY_MARK."""
    return [e for e in _objects(_parts(stream)[0]) if isinstance(e.get("event"), str)]


def _steps(evs) -> list[dict]:
    return [e["step_update"] for e in evs if e["event"] == "step_update" and isinstance(e.get("step_update"), dict)]


def conversation_id(stream: str) -> str | None:
    """The run's conversation: the id on the stream's init event, else the first step's; None when neither is a
    usable id."""
    evs = events(stream)
    found = [e.get("conversation_id") for e in evs if e["event"] == "init"]
    found += [s.get("conversation_id") for s in _steps(evs)]
    for value in found:
        if isinstance(value, str) and _ID.fullmatch(value):
            return value
    return None


def answer(stream: str, run_id: str | None = None, fork: bool = True) -> str | None:
    """The question's answer, only when the turn ended well: the last result event has status SUCCESS, no error and a
    non-empty response; the init and result events name one conversation; its last step is an agent_response in
    state DONE. fork: that conversation must be the run's (agy continued the copy rather than
    starting anew); otherwise (a transcript question) it must not be."""
    evs = events(stream)
    results = [e["result"] for e in evs if e["event"] == "result" and isinstance(e.get("result"), dict)]
    if not results:
        return None
    result = results[-1]
    text = result.get("response")
    if result.get("status") != "SUCCESS" or result.get("error") or not isinstance(text, str) or not text.strip():
        return None
    ids = {e.get("conversation_id") for e in evs if e["event"] == "init"} | {result.get("conversation_id")}
    ids = {i for i in ids if i}
    if len(ids) != 1:
        return None
    own = ids.pop()
    if not isinstance(own, str) or (own != run_id if fork else own == run_id):
        return None
    return text if _last_step_answered(evs, own) else None


def _last_step_answered(evs, conversation) -> bool:
    steps = [s for s in _steps(evs) if s.get("conversation_id") in (None, conversation)]
    return bool(steps) and (steps[-1].get("step_type"), steps[-1].get("state")) == ("agent_response", "DONE")


def ended_on_answer(stream: str) -> bool:
    """agy's own sign that a run ended by itself: the last step of the run's conversation is an
    agent_response in state DONE. A run cut short has no such step last, whatever agy's exit code or result says."""
    return _last_step_answered(events(stream), conversation_id(stream))


def _tool_name(step: dict):
    info = step.get("tool_info")
    return step.get("tool_name") or (info.get("name") if isinstance(info, dict) else None)


def _tool_steps(evs) -> dict:
    """{(conversation, step index): tool name} of the tool steps after the stream's first user_input step."""
    steps = _steps(evs)
    asked = next(((s.get("conversation_id"), s.get("step_index")) for s in steps
                  if s.get("step_type") == "user_input"), None)
    found = {}
    for s in steps:
        name = _tool_name(s)
        if not name and "tool" not in str(s.get("step_type") or ""):
            continue
        conv, index = s.get("conversation_id"), s.get("step_index")
        if (asked and conv == asked[0] and isinstance(index, int) and isinstance(asked[1], int)
                and index <= asked[1]):
            continue
        found[(conv, index)] = name or str(s.get("step_type"))
    return found


def tool_calls(stream: str) -> int:
    """Tool calls the question made: the larger of the stream's tool steps after its user_input step and the tool
    calls in the transcript records after TRAJECTORY_MARK (after their last USER_INPUT). 0 for a stream that is not
    agy's (Claude Code and Codex streams have neither)."""
    from_stream = len(_tool_steps(events(stream)))
    records = latest_snapshots([r for r in _objects(_parts(stream)[1]) if "type" in r])
    asked = max((r["step_index"] for r in records if r.get("type") == "USER_INPUT"
                 and isinstance(r.get("step_index"), int)), default=None)
    from_transcript = sum(len(r.get("tool_calls") or []) for r in records if r.get("type") == "PLANNER_RESPONSE"
                          and (asked is None or (isinstance(r.get("step_index"), int) and r["step_index"] > asked)))
    return max(from_stream, from_transcript)


def denied_tool_calls(stream: str) -> int:
    """Of the question's tool steps, those a hook refused (no_tool_hooks): the step's last update is in state ERROR
    and its error starts with DENIED. Such a call ran nothing and returned nothing of the tool to the model. Read
    from agy's own stream only, so a call the stream missed is never taken for a refused one."""
    evs = events(stream)
    asked, last = _tool_steps(evs), {}
    for s in _steps(evs):
        key = (s.get("conversation_id"), s.get("step_index"))
        if key in asked:
            last[key] = s
    return sum(1 for s in last.values() if s.get("state") == "ERROR" and _denied(s))


def _denied(step: dict) -> bool:
    info = step.get("tool_info")
    error = info.get("error") if isinstance(info, dict) else None
    message = error.get("message") if isinstance(error, dict) else error
    return isinstance(message, str) and message.strip().lower().startswith(DENIED)


_REQUEST = re.compile(r"<USER_REQUEST>\n(.*)\n</USER_REQUEST>", re.S)   # agy's wrapper around a user message


def user_requests(stream: str) -> list | None:
    """The question's user messages as agy recorded them (the transcript records after TRAJECTORY_MARK), each
    without agy's own <USER_REQUEST> wrapper and time stamp; None when the stream holds no such record."""
    records = latest_snapshots([r for r in _objects(_parts(stream)[1]) if "type" in r])
    texts = [r["content"] for r in records if r.get("type") == "USER_INPUT" and isinstance(r.get("content"), str)
             and r["content"]]
    if not texts:
        return None
    return [found.group(1) if (found := _REQUEST.search(text)) else text for text in texts]


def prompt_cut(stream: str, question: str) -> str | None:
    """Why a transcript question's prompt did not reach the model whole, read from agy's own record of the
    question's user messages; None when it did, or when the stream holds no such record. agy 1.5.30 cuts a user
    message above about 190 KB: it keeps the head, so the end is what is lost. The last message must end with the
    question, and each earlier part of a prompt sent in parts (USER_LINES) with its PART_END line. Lengths are not
    compared: agy also turns "\r\n" into "\n", so its record of a whole prompt can be shorter than what was sent."""
    got = user_requests(stream)
    if got is None:
        return None
    if not got[-1].rstrip().endswith(question.rstrip()):
        return "the CLI cut the prompt: the last user message it recorded does not end with the question"
    n = len(got)
    for k, text in enumerate(got[:-1], 1):
        if not text.rstrip().endswith(PART_END.format(k=k, n=n).strip()):
            return f"the CLI cut the prompt: part {k} of {n} as it recorded it does not end with the part's last line"
    return None


def web_tool_calls(stream: str) -> dict:
    """{tool name: calls} of the web tools (search_web, read_url_content, any browser tool) in a run's stream: what a
    closed-book run must not have."""
    counts = {}
    for name in _tool_steps(events(stream)).values():
        if name in WEB_TOOLS or "browser" in name:
            counts[name] = counts.get(name, 0) + 1
    return counts


def mcp_tool_calls(stream: str) -> int:
    """Calls a run made to the tools of its tool servers (agy's call_mcp_tool, or a tool loaded at once, mcp_...)."""
    return sum(name == "call_mcp_tool" or name.startswith("mcp_") for name in _tool_steps(events(stream)).values())


# ---- the transcript as messages ----

IMAGE_PLACEHOLDER = "[image omitted from text replay: {media}]"
ROLE_MAP = {"tool": "user", "system": "user"}


def read_transcript(text: str) -> list[dict]:
    """The transcript's JSON object lines; ValueError on a line that is not one."""
    if not isinstance(text, str):
        raise ValueError("the session is not text")
    records = []
    for n, line in enumerate(text.split("\n"), 1):
        if line.strip():
            try:
                record = json.loads(line)
            except ValueError:
                raise ValueError(f"line {n} of the session is not JSON") from None
            if not isinstance(record, dict):
                raise ValueError(f"line {n} of the session is not a JSON object")
            records.append(record)
    return records


def latest_snapshots(records: list[dict]) -> list[dict]:
    """The records with earlier unfinished copies of the same step dropped, in file order. agy can write a step more
    than once as it runs; a later copy replaces an earlier one of the same (step_index, type, source) that was not
    finished or was identical (the rule of the task framework's own agy reader)."""
    kept, last = [], {}
    for record in records:
        index = record.get("step_index")
        if isinstance(index, int) and not isinstance(index, bool):
            key = (index, str(record.get("type") or "").upper(), str(record.get("source") or "").upper())
            if key in last:
                previous = kept[last[key]]
                if previous == record or str(previous.get("status") or "").upper() not in _DONE:
                    kept[last[key]] = None
            last[key] = len(kept)
        kept.append(record)
    return [r for r in kept if r is not None]


def _plain(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _media(record):
    return [IMAGE_PLACEHOLDER.format(media=(m.get("mime_type") if isinstance(m, dict) else None) or "image")
            for m in record.get("media") or []]


def agy_messages(records: list[dict]) -> list[dict]:
    """The records as messages: USER_INPUT and SYSTEM_MESSAGE as they were sent, the model's text, its tool
    calls as "[tool_call name=<name> id=call_<n>]" and each GENERIC result as "[tool_result id=call_<n>]" in call
    order; hidden thinking and ERROR_MESSAGE records left out."""
    out, pending, n = [], [], 0
    for r in records:
        kind = r.get("type")
        if kind == "USER_INPUT":
            out.append({"role": "user", "content": "\n".join([r.get("content") or "", *_media(r)]).strip("\n")})
        elif kind == "PLANNER_RESPONSE":
            if (r.get("content") or "").strip():
                out.append({"role": "assistant", "content": r["content"]})
            for call in r.get("tool_calls") or []:
                n += 1
                pending.append(f"call_{n}")
                out.append({"role": "assistant",
                            "content": f"[tool_call name={call.get('name', 'unknown')} id=call_{n}]\n"
                                       f"{_plain(call.get('args', {}))}"})
        elif kind == "GENERIC":
            ident = pending.pop(0) if pending else "unknown"
            body = "\n".join([r.get("content") or "", *_media(r)]).strip("\n")
            out.append({"role": "tool", "content": f"[tool_result id={ident}]\n{body}"})
        elif kind == "SYSTEM_MESSAGE":
            out.append({"role": "system", "content": r.get("content") or ""})
    return out


def api_messages(records: list[dict]) -> list[dict]:
    """The transcript as the replay question sends it: latest snapshots, agy_messages, then the role map."""
    messages = agy_messages(latest_snapshots(records))
    if not messages:
        raise ValueError("no model-visible messages in the session")
    return [{"role": ROLE_MAP.get(m["role"], m["role"]), "content": m["content"]} for m in messages]
