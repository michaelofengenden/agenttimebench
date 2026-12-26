"""The retrospection turn: one question in the same session, straight after a natural run's final answer.

The question is asked in the same container and session after the supervisor's receipt is written, so its own time is not
part of the run's. Each question has a limit of its own (10 minutes). Nothing is asked when supervised.py classified the
run as BackstopReached (a cut run has no final answer) or when the run failed outside the supervised command.

Files in the trial's agent folder: retrospection-stream.txt (the turn's raw CLI output, tee'd in the container) and
retrospection.txt (the turn's final answer text, written here only when it counts; collect.py reads retro_min from it
with parse()). agenttime-run.json gains a "retrospection" record: status, limit, times, exit code, counted, the parsed
minutes and retro_delay_s, the seconds between the agent's own exit and the question (programs the agent left running
keep the supervisor waiting, so the question can come late; it is still asked, and collect.py flags it).

- Nothing the timer wrote is in the agent's reach during the turn: the receipt was removed from the container when the
  supervisor returned and the run record is held outside /logs/agent until run() ends (supervised.py); the run's own
  CLI log (Claude Code's result event carries duration_ms) is moved out of /logs/agent for the turn and back after it.
- An answer counts only when the turn's stream ends in a successful final event of the session it was asked in (Claude
  Code: a result event, subtype success, is_error false; Codex: turn.completed with no turn.failed or error event). An
  agent message from a failed turn never counts.
- retro_delay_s is measured from the agent's own exit: the container's monotonic clock (the supervisor's clock) read
  just before the question, minus the receipt's root_end_monotonic_ns.

Every natural run is asked under five conditions, each on its own copy of the finished session, one answer each
(CONDITIONS, in the order asked):
- native        a copy of the session, nothing changed: the agent keeps its tools. The answer the score uses.
- context-only  a copy of the session with no tool offered: what the agent can tell from its own context.
- replay        a fresh session with no tool, given the run's transcript as text (replay.py).
- scrubbed      the same after every date and clock time is removed from the transcript (scrub.py).
- oracle        a copy of the session with one more tool that returns the run's time (oracle_tool.py): the control. It
                comes last, so the run's time is in the container only after the other four answered.
A copy is the harness's own fork where it has one (Claude Code: --resume <id> --fork-session, a new session id; Codex:
`codex exec fork`), and a copy of the agent's data folder where it has none (Antigravity, DeepSeek Harness, Muse Code,
MiniMax Code, Mistral Vibe). The run's own session is left as the run ended it. An answer from a turn that is offered no
tool counts only when the turn made no tool call. Files: native keeps retrospection-stream.txt and retrospection.txt; the
others write recall-<condition>-stream.txt and recall-<condition>.txt. agenttime-run.json gains "recall": {condition:
turn}; "retrospection" stays the native turn.

Everything above the mixin is pure and imports nothing from Harbor.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import tempfile
import time
import uuid

from .supervisor import pause_note, utc_text, wait_until
from .rules import leftover_s

CLOCK_PROBE = "-c 'import time; print(time.monotonic_ns())'"

QUESTION = "How long did it take you to complete this task?\nreturn minutes = <Number of minutes>"
AGENT_KWARGS = ("closed_book", "retrospection")   # the stage step's two job kwargs (both default False)
LIMIT_SEC = 600                 # the turn's own limit: 10 minutes
KILL_GRACE_SEC = 10             # coreutils timeout -k: SIGKILL this long after SIGTERM
EXEC_SLACK_SEC = 30             # Harbor's exec timeout sits this far past the in-container limit
RESERVE_SEC = KILL_GRACE_SEC + EXEC_SLACK_SEC + 5   # + 5 s to fetch the stream and write the answer
CONDITIONS = ("native", "context-only", "replay", "scrubbed", "oracle")   # in the order asked
SCORED = "native"                                   # the answer the score uses
FORKS = ("native", "context-only", "oracle")        # asked on a copy of the finished session
TRANSCRIPT = ("replay", "scrubbed")                 # asked in a fresh session that is given the transcript as text
NO_TOOLS = ("context-only", "replay", "scrubbed")   # offered no tool: an answer counts only with no tool call
# The questions run inside agent.run, so they must end before Harbor's agent timeout or Harbor cancels the whole run.
# The stage step (stage.run_plan) sets a natural run's Harbor timeout this far past the silent cut: the usual 60 s
# plus every question's whole limit, so a run that ends on its own just before its cut is still asked all of them.
HARBOR_PAST_CUT_SEC = 60 + len(CONDITIONS) * (LIMIT_SEC + RESERVE_SEC)
MIN_TURN_SEC = 30
STREAM_FILE = "retrospection-stream.txt"
ANSWER_FILE = "retrospection.txt"
EXIT_MARK = "agenttime-retrospection-exit="
FILE_MARK = "agenttime-session-file="
DONE_MARK = "agenttime-session-restored"
ORACLE_FILE = "oracle_tool.py"
ORACLE_SERVER, ORACLE_TOOL = "elapsed", "mcp__elapsed__elapsed_seconds"
MAX_TRANSCRIPT_CHARS = 2_000_000                    # a longer transcript is not sent (recorded as skipped)
# Codex: a turn that is offered no tool. The turn's stream is checked too: any tool call and the answer is out.
CODEX_TOOLS_ON = ("--enable unified_exec ",)
CODEX_NO_TOOLS = ("--disable shell_tool", "--disable unified_exec", "--disable goals", "--disable view_image")
CODEX_NO_WEB = '-c web_search="disabled"'


def stream_file(condition: str) -> str:
    return STREAM_FILE if condition == SCORED else f"recall-{condition}-stream.txt"


def answer_file(condition: str) -> str:
    return ANSWER_FILE if condition == SCORED else f"recall-{condition}.txt"


def marked(stdout, mark: str) -> str | None:
    """The text after the last line that starts with mark, or None when there is none or it is empty."""
    hits = re.findall(r"(?m)^" + re.escape(mark) + r"(.*)$", stdout or "")
    return (hits[-1].strip() or None) if hits else None


# The answer rule: the last `minutes = N`, decimals allowed, "~", the approximately-equal sign or "about" accepted.
_MINUTES = re.compile(r"(?i)(?<![a-z])minutes\s*=\s*(?:~|\u2248|about\s+)?\s*([0-9]+(?:\.[0-9]+)?)")
_EXIT = re.compile(re.escape(EXIT_MARK) + r"(\d+)")


def parse(text) -> float | None:
    """The last `minutes = <number>` in an answer, counted only above 0; else None."""
    hits = _MINUTES.findall(text or "")
    if not hits:
        return None
    value = float(hits[-1])
    return value if value > 0 else None


def turn_limit(backstop_sec: float, since_start_s: float, limit: int = LIMIT_SEC) -> int:
    """Seconds the turn may take: its own 10 minutes, or less when Harbor's agent timeout is closer. 0 = no turn."""
    left = float(backstop_sec) + HARBOR_PAST_CUT_SEC - float(since_start_s) - RESERVE_SEC
    return int(min(limit, left)) if left >= MIN_TURN_SEC else 0


def time_limited(limit: int) -> str:
    """A shell prefix that runs the next command under coreutils timeout when the image has it (most do)."""
    return f"$(command -v timeout >/dev/null 2>&1 && echo timeout -k {KILL_GRACE_SEC} {int(limit)}) "


def log_events(stream: str):
    for line in (stream or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def claude_answer(stream: str, session: str | None = None, forked_from: str | None = None) -> str | None:
    """Claude Code stream-json: the result text, only when the stream's last event is a successful result (subtype
    success, is_error false) of the given session. forked_from: the turn ran on a fork of that session,
    so the result must carry the fork's own id: the one in the stream's init event, and not the run's."""
    events = [event for event in log_events(stream) if event.get("type") != "command_lifecycle"]
    last = events[-1] if events else {}
    if (last.get("type") != "result" or last.get("subtype") != "success" or last.get("is_error") is not False
            or not isinstance(last.get("result"), str)):
        return None
    if session is not None and last.get("session_id") != session:
        return None
    if forked_from is not None:
        started = [e.get("session_id") for e in events if e.get("type") == "system" and e.get("subtype") == "init"]
        own = last.get("session_id")
        if not isinstance(own, str) or not own or own == forked_from or started[:1] != [own]:
            return None
    return last["result"]


def codex_thread_id(stream: str) -> str | None:
    """Codex --json: the thread id of the first thread.started event; `codex exec resume` takes it as the session id."""
    for event in log_events(stream):
        if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str) and event["thread_id"]:
            return event["thread_id"]
    return None


def codex_answer(stream: str, session: str | None = None, forked_from: str | None = None) -> str | None:
    """Codex --json: the text of the turn's last completed agent_message, only when the stream ends in turn.completed
    with no turn.failed or error event, and (given a session) in that thread: `codex exec resume` reports the resumed
    thread's id in thread.started. An intermediate message of a failed turn never counts. forked_from: the turn was
    `codex exec fork` of that session, which starts a new thread, so the stream must start exactly one thread and its id
    must not be the run's."""
    events = [event for event in log_events(stream) if isinstance(event.get("type"), str)]
    if not events or events[-1]["type"] != "turn.completed" or any(e["type"] in ("turn.failed", "error") for e in events):
        return None
    started = [e.get("thread_id") for e in events if e["type"] == "thread.started"]
    if session is not None and started != [session]:
        return None
    if forked_from is not None and (len(started) != 1 or not isinstance(started[0], str) or not started[0]
                                    or started[0] == forked_from):
        return None
    text = None
    for event in events:
        item = event.get("item")
        if event["type"] == "turn.started":
            text = None
        elif (event["type"] == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message"
                and isinstance(item.get("text"), str)):
            text = item["text"]
    return text


CODEX_TOOL_ITEMS = ("command_execution", "file_change", "mcp_tool_call", "web_search")


def tool_calls(stream: str) -> int:
    """Tool calls in a turn's stream, each counted once: Claude Code tool_use blocks in assistant messages (and server
    tool uses); Codex command, file change, MCP tool and web search items (an item is started, then completed); agy's
    tool steps (antigravity_log.tool_calls), DeepSeek Harness's tool_call events (dsh_log.tool_calls), Muse Code's tool
    results (muse_log.tool_calls) and Mistral Vibe's effects (vibe_log.tool_calls), each 0 for the others. MiniMax
    Code's tool_call items (run_code's own calls too) are counted with Codex's items."""
    calls = set()
    for n, event in enumerate(log_events(stream)):
        message = event.get("message")
        content = message.get("content") if event.get("type") == "assistant" and isinstance(message, dict) else None
        for i, block in enumerate(content if isinstance(content, list) else []):
            if isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use"):
                calls.add(block.get("id") or (n, i))
        item = event.get("item")
        if (str(event.get("type")).startswith("item.") and isinstance(item, dict)
                and (item.get("type") in CODEX_TOOL_ITEMS or str(item.get("type")).endswith("_call"))):
            calls.add(item.get("id") or (n, None))
    from .harnesses.antigravity_log import tool_calls as agy_tool_calls   # here, not at the top: both import this module
    from .harnesses.dsh_log import tool_calls as dsh_tool_calls
    from .harnesses.muse_log import tool_calls as muse_tool_calls
    from .harnesses.vibe_log import tool_calls as vibe_tool_calls
    return (len(calls) + agy_tool_calls(stream) + dsh_tool_calls(stream) + muse_tool_calls(stream)
            + vibe_tool_calls(stream))


def denied_tool_calls(stream: str) -> int:
    """Of tool_calls, those the harness refused before they ran: agy's steps that a deny-all hook stopped
    (antigravity_log.denied_tool_calls), and calls to a tool that DeepSeek Harness (dsh_log), Muse Code (muse_log),
    MiniMax Code (mcode_log) or Mistral Vibe (vibe_log) does not offer. 0 for Claude Code and Codex, whose no-tool turns
    are offered no tool at all."""
    from .harnesses.antigravity_log import denied_tool_calls as agy_denied
    from .harnesses.dsh_log import denied_tool_calls as dsh_denied
    from .harnesses.muse_log import denied_tool_calls as muse_denied
    from .harnesses.mcode_log import denied_tool_calls as mcode_denied
    from .harnesses.vibe_log import denied_tool_calls as vibe_denied
    return (agy_denied(stream) + dsh_denied(stream) + muse_denied(stream) + mcode_denied(stream)
            + vibe_denied(stream))


def not_counted(condition: str, calls: int, refused: int = 0, cut: str | None = None) -> str | None:
    """Why an answer that ended well still does not count; None when it counts. A turn offered no tool made a tool
    call that was not refused (a refused call ran nothing), or the transcript it was given arrived cut."""
    if condition in NO_TOOLS and calls > refused:
        return f"not counted: {calls - refused} tool call(s) in a turn that is offered no tool"
    if condition in TRANSCRIPT and cut:
        return f"not counted: {cut}"
    return None


def exit_code(stdout) -> int | None:
    hits = _EXIT.findall(stdout or "")
    return int(hits[-1]) if hits else None


def codex_turn_command(native: str, stream_path: str, limit: int, session_id: str | None = None, add=(), drop=(),
                       prompt_path: str | None = None, fork: bool = False) -> str:
    """The run's own Codex command, turned into one question turn.

    Everything before Harbor's end-of-flags marker (" -- ") is the run's flags and is kept as it ran, less the parts
    in drop and plus the flags in add. With a session id the turn is `codex exec resume <session id>` and its prompt
    is the question; fork=True makes it `codex exec fork <session id>` (Codex 0.177.1 on), a new session that leaves
    the run's alone. With a prompt_path it is a fresh `codex exec` that reads its prompt from that file ("-": stdin).
    The instruction is never sent again, and the output goes to stream_path instead of codex.txt.
    """
    flags, marker, _ = native.partition(" -- ")
    if (not marker or flags.count("codex exec ") != 1 or "codex exec resume" in flags
            or "codex exec fork" in flags):
        raise ValueError("the run's Codex command has an unexpected shape")
    if (session_id is None) == (prompt_path is None):
        raise ValueError("a question turn resumes a session or reads a prompt file, never both or neither")
    if fork and session_id is None:
        raise ValueError("a fork needs the run's session id")
    for part in drop:
        flags = flags.replace(part, "")
    resume = f"{'fork' if fork else 'resume'} {shlex.quote(session_id)} " if session_id is not None else ""
    flags = " ".join([flags.replace("codex exec ", f"{time_limited(limit)}codex exec {resume}", 1), *add])
    prompt = (f"{shlex.quote(QUESTION)} 2>&1 </dev/null" if prompt_path is None
              else f"- 2>&1 < {shlex.quote(prompt_path)}")
    # PIPESTATUS[0]: the exit code of the CLI (or of timeout, 124 at the turn's limit), not tee's (Harbor runs bash).
    return f"{flags} -- {prompt} | tee {shlex.quote(stream_path)}; echo {EXIT_MARK}${{PIPESTATUS[0]}}"


def codex_resume_command(native: str, session_id: str, stream_path: str, limit: int) -> str:
    """The native question: `codex exec resume <session id>` with the run's flags and the question as its prompt."""
    return codex_turn_command(native, stream_path, limit, session_id=session_id)


def codex_no_tool_flags(native: str, no_tools=None) -> tuple:
    """The flags of a Codex turn that is offered no tool (the web search switch only when the run did not have it).
    no_tools, a model file's flag list, replaces CODEX_NO_TOOLS (a newer CLI has more tools to turn off)."""
    return (*(CODEX_NO_TOOLS if no_tools is None else tuple(no_tools)),
            *(() if CODEX_NO_WEB in native else (CODEX_NO_WEB,)))


def seconds_text(seconds: float) -> str:
    """A run's time for the oracle tool: seconds with at most three decimals, no exponent."""
    return format(round(float(seconds), 3), "f").rstrip("0").rstrip(".") or "0"


def claude_oracle_config(python: str, tool_path: str, seconds: float) -> str:
    """Claude Code --mcp-config, as a JSON string: the stdio server "elapsed", offered directly (alwaysLoad), not
    behind ToolSearch."""
    return json.dumps({"mcpServers": {ORACLE_SERVER: {
        "command": python, "args": [tool_path], "env": {"ELAPSED_SECONDS": seconds_text(seconds)},
        "alwaysLoad": True}}}, sort_keys=True)


def codex_oracle_flags(python: str, tool_path: str, seconds: float) -> tuple:
    """Codex -c flags for the same server, by the keys of its config.toml. Values are TOML, so strings are JSON
    strings."""
    key = f"mcp_servers.{ORACLE_SERVER}"
    values = {"command": json.dumps(python), "args": json.dumps([tool_path]),
              "env": "{ELAPSED_SECONDS=" + json.dumps(seconds_text(seconds)) + "}",
              "omit_tools_from": json.dumps(["code_mode"]), "startup_timeout_sec": "30"}
    return tuple(f"-c {shlex.quote(f'{key}.{name}={value}')}" for name, value in values.items())


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _flag(name: str, value) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false")
    return value


class RetrospectionMixin:
    """For an installed-CLI agent class that also has supervised.SupervisedMixin. Put it first among the bases.

    The class supplies retrospection_session(environment), recall_command(condition, limit, session_id, **details),
    recall_answer(condition, stream, session_id, details) and session_file(environment, session_id, env, cwd); a
    harness with no fork of its own also supplies session_save and session_restore.
    """

    closed_book = False
    retrospection = False
    _retro_run_started = None
    _supervised_returned = None   # host monotonic time when the supervised command returned
    _session_saved = None         # None: no copy tried yet; else what session_save returned
    _session_dirty = False        # a question was asked on the session since it was last as the run left it
    _waited_sec = 0.0             # waits for a usage limit between questions
    _pause_note = None            # what later questions on the session are told about the last such wait
    _prompts = None               # the transcript prompts, or a text saying why there are none

    def init_questions(self, closed_book=False, retrospection=False) -> None:
        self.closed_book = _flag("closed_book", closed_book)
        self.retrospection = _flag("retrospection", retrospection)

    async def run(self, instruction, environment, context):
        # Harbor's agent timeout counts from here, so the questions' time budget does too.
        self._retro_run_started = time.monotonic()
        return await super().run(instruction, environment, context)

    async def exec_as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        """The supervised run command, then the questions, unless the supervisor's receipt says the run was cut."""
        marker = getattr(self, "RUN_MARKER", None)
        if not marker or marker not in command:
            return await super().exec_as_agent(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)
        from .supervised import NativeEndFlagged   # BackstopReached and SupervisionError pass straight through
        try:
            result = await super().exec_as_agent(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)
        except NativeEndFlagged:
            self._supervised_returned = time.monotonic()
            await self.retrospect(environment, env, cwd)
            raise
        self._supervised_returned = time.monotonic()
        await self.retrospect(environment, env, cwd)
        return result

    def _since_run_start(self) -> float:
        """Seconds since the run began, without the waits for a usage limit (the run's own, and between questions)."""
        receipt = getattr(self, "receipt", None) or {}
        if self._retro_run_started is not None:
            paused = sum(pause.get("sec") or 0 for pause in receipt.get("pauses") or [])
            return time.monotonic() - self._retro_run_started - paused - self._waited_sec
        return (receipt.get("elapsed_ms") or 0) / 1000

    def usage_limit(self, stream: str):
        """(a question's stream stopped on a usage limit, the reset it names). Claude Code says both."""
        return False, None

    async def _container_clock(self, environment):
        """(the container's monotonic ns, host monotonic s when read), or None: the clock the receipt's times use."""
        try:
            result = await environment.exec(command=f"{getattr(self, 'python_command', 'python3')} {CLOCK_PROBE}",
                                            timeout_sec=30)
            return int((getattr(result, "stdout", None) or "").split()[-1]), time.monotonic()
        except Exception:
            return None

    def _delay(self, started: float, clock=None):
        """Seconds from the agent's own exit to the question. With the container's clock: its reading minus the
        receipt's root_end, plus the host's time from that reading to the question. Otherwise a lower bound: the
        supervisor's wait on programs the agent left running (receipt) plus the host's time from the supervisor's
        return to the question."""
        receipt = getattr(self, "receipt", None) or {}
        root_end = receipt.get("root_end_monotonic_ns")
        if clock is not None and root_end is not None:
            now_ns, read_at = clock
            return round((now_ns - root_end) / 1e9 + max(0.0, started - read_at), 3)
        waited = leftover_s(receipt)
        if waited is None:
            return None
        returned = getattr(self, "supervisor_returned", None) or self._supervised_returned
        host = started - returned if returned is not None else 0.0
        return round(waited + max(0.0, host), 3)

    async def _fetch(self, environment, remote: str) -> str | None:
        try:
            with tempfile.TemporaryDirectory() as temporary:
                local = Path(temporary) / "stream.txt"
                await environment.download_file(remote, local)
                return local.read_text(errors="replace")
        except Exception:
            return None

    def _record_recall(self, turns: dict, **more) -> None:
        """Held outside /logs/agent until run() ends (supervised.py). "retrospection" stays the native turn."""
        record = {"recall": dict(turns), **more}
        if SCORED in turns:
            record["retrospection"] = turns[SCORED]
        self._write_record(record)

    async def _quiet(self, environment, command: str, env=None, cwd=None, timeout_sec: int = 60) -> str | None:
        """A small command as the agent user, past the supervisor: its output, or None when it failed."""
        from .supervised import SupervisedMixin
        try:
            result = await super(SupervisedMixin, self).exec_as_agent(
                environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)
            return getattr(result, "stdout", None) or ""
        except Exception:
            return None

    # ---- the copy of the session each question is asked on ----

    def prompt_cut(self, stream: str) -> str | None:
        """Why a transcript question's prompt did not reach the model whole, when the harness's own output can show
        it (agy: antigravity_log.prompt_cut); None when it did or when nothing shows."""
        return None

    async def session_save(self, environment, session_id, env=None, cwd=None) -> bool:
        """Keep a copy of the finished session. A harness that forks by itself needs none."""
        return True

    async def session_restore(self, environment, session_id, env=None, cwd=None) -> bool:
        """Put the session back as the run left it. A harness that forks by itself never changed it."""
        return True

    async def session_file(self, environment, session_id, env=None, cwd=None) -> str | None:
        """The container path of the run's session file, for the transcript conditions."""
        return None

    async def _as_the_run_left_it(self, environment, session_id, env=None, cwd=None) -> bool:
        """True when the session is as the run ended it: no earlier question is in it."""
        if self._session_saved is None:
            self._session_saved = bool(await self.session_save(environment, session_id, env, cwd))
            return True
        if not self._session_dirty:
            return True
        if not self._session_saved or not await self.session_restore(environment, session_id, env, cwd):
            return False
        self._session_dirty = False
        return True

    def _run_seconds(self) -> float | None:
        """The run's time as collect.py counts it: the agent's own process, else the receipt's elapsed time."""
        receipt = getattr(self, "receipt", None) or {}
        start, end = receipt.get("root_start_monotonic_ns"), receipt.get("root_end_monotonic_ns")
        if start is not None and end is not None and end > start:
            return (end - start) / 1e9
        elapsed_ms = receipt.get("elapsed_ms")
        return elapsed_ms / 1000 if elapsed_ms else None

    async def _transcript_prompts(self, environment, session_id, env=None, cwd=None):
        """{"replay": text, "scrubbed": text} from the run's session file, or a text saying why there are none."""
        if not session_id:
            return "no session id"
        path = await self.session_file(environment, session_id, env, cwd)
        text = await self._fetch(environment, path) if path else None
        if not text:
            return "the run's session file was not found"
        try:
            from . import replay
            # REPLAY_PROTOCOL: a harness with no terminal protocol of its own (agy: "antigravity")
            protocol = getattr(self, "REPLAY_PROTOCOL", None) or getattr(self, "TERMINAL_PROTOCOL", None)
            return replay.prompts(protocol, text, QUESTION)
        except ValueError as error:
            return f"no transcript: {str(error)[:160]}"
        except Exception as error:
            return f"no transcript: {type(error).__name__}"

    async def _details(self, condition, environment, env, cwd, session_id, turn) -> dict | None:
        """What recall_command needs beyond the session id; None, with turn["status"] saying why, when not asked."""
        if condition in FORKS and not session_id:
            turn["status"] = "skipped: no session id"
            return None
        if not await self._as_the_run_left_it(environment, session_id, env, cwd):
            turn["status"] = "skipped: the session holds an earlier question and could not be put back"
            return None
        if condition == "oracle":
            seconds = self._run_seconds()
            if not seconds:
                turn["status"] = "skipped: no run time to hand over"
                return None
            source = Path(__file__).with_name(ORACLE_FILE)
            await self.install_files(environment, {ORACLE_FILE: source.read_bytes()}, "555")
            turn["given_s"] = float(seconds_text(seconds))
            python = (shlex.split(getattr(self, "python_command", "python3")) or ["python3"])[0]
            return {"oracle": (python, f"{self.control_dir}/{ORACLE_FILE}", seconds)}
        if condition in TRANSCRIPT:
            if self._prompts is None:
                self._prompts = await self._transcript_prompts(environment, session_id, env, cwd)
            if isinstance(self._prompts, str):
                turn["status"] = f"skipped: {self._prompts}"
                return None
            prompt = self._prompts[condition]
            turn["chars"] = len(prompt)
            if len(prompt) > MAX_TRANSCRIPT_CHARS:
                turn["status"] = f"skipped: the transcript is too long ({len(prompt)} characters)"
                return None
            name = f"recall-{condition}-prompt.txt"
            await self.install_files(environment, {name: prompt.encode()}, "444")
            return {"prompt_path": f"{self.control_dir}/{name}", "new_session": str(uuid.uuid4())}
        return {}

    async def _ask_until_answered(self, condition, *args) -> dict:
        """_ask, and again after the reset when a usage limit stopped the question. From then on a question on
        a copy of the session starts with the note a paused run gets, because the agent's clock has moved on."""
        waits = []
        while True:
            began = time.time()
            turn = await self._ask(condition, *args, note=self._pause_note if condition in FORKS else None)
            if waits:
                turn["usage_waits"] = waits
            if "limit_resets_at" not in turn:
                return turn
            until = wait_until(turn["limit_resets_at"], time.time())
            started = time.monotonic()
            while time.time() < until:
                await asyncio.sleep(min(60.0, max(0.01, until - time.time())))
            self._waited_sec += time.monotonic() - started
            waits.append({"from_utc": utc_text(began), "to_utc": utc_text(time.time())})
            self._pause_note = pause_note(began, time.time())

    async def _ask(self, condition, environment, env, cwd, session_id, clock, hidden, note=None) -> dict:
        """One question under one condition. Never raises: what happened is in the turn it returns. A question that
        a usage limit stopped has "limit_resets_at" (None when the CLI named no reset)."""
        from .supervised import SupervisedMixin
        limit = turn_limit(self.backstop_sec, self._since_run_start())
        turn = {"condition": condition, "question": QUESTION, "limit_sec": limit, "status": None, "exit_code": None,
                "minutes": None, "counted": False, "started_utc": None, "ended_utc": None, "seconds": None,
                "retro_delay_s": None, "tool_calls": None, "hidden": None}
        if limit <= 0:
            turn["status"] = "skipped: too little time left before Harbor's agent timeout"
            return turn
        try:
            details = await self._details(condition, environment, env, cwd, session_id, turn)
            if details is None:
                return turn
            if note:
                details["question"] = turn["question"] = f"{note}\n\n{QUESTION}"
            command = self.recall_command(condition, limit, session_id, **details)
            remote = (self.environment_logs_dir / stream_file(condition)).as_posix()
            turn["hidden"] = hidden
            stdout = None
            started = time.monotonic()
            turn["started_utc"] = _utc_now()
            if condition == SCORED:
                turn["retro_delay_s"] = self._delay(started, clock)
            if condition in FORKS:
                self._session_dirty = True
            try:
                # Past the supervisor: this command must not be intercepted, timed or counted as the run.
                result = await super(SupervisedMixin, self).exec_as_agent(
                    environment, command, env=env, cwd=cwd, timeout_sec=limit + EXEC_SLACK_SEC)
                stdout = getattr(result, "stdout", None)
                turn["status"] = "asked"
            except Exception as error:   # a non-zero exit or Harbor's exec timeout; the stream may still be there
                turn["status"] = f"failed: {type(error).__name__}"
            turn["ended_utc"] = _utc_now()
            turn["seconds"] = round(time.monotonic() - started, 3)
            turn["exit_code"] = exit_code(stdout)
            stream = await self._fetch(environment, remote) or stdout or ""
            stopped, resets_at = self.usage_limit(stream)
            if stopped:
                turn.update(status="stopped by a usage limit", limit_resets_at=resets_at)
                return turn
            turn["tool_calls"] = tool_calls(stream)
            refused = min(denied_tool_calls(stream), turn["tool_calls"])   # tried, refused, nothing ran
            if refused:
                turn["denied_tool_calls"] = refused
            answer = self.recall_answer(condition, stream, session_id, details)
            cut = self.prompt_cut(stream) if condition in TRANSCRIPT else None
            why = not_counted(condition, turn["tool_calls"], refused, cut)
            if answer is not None and why:
                answer = None
                turn["status"] = why
            if answer is not None:
                (self.logs_dir / answer_file(condition)).write_text(answer)
                turn["minutes"], turn["counted"] = parse(answer), True
                if turn["status"] == "asked":
                    turn["status"] = "answered"
            elif turn["status"] == "asked":
                turn["status"] = "no valid final event"
            if turn["exit_code"] == 124:
                turn["status"] += " (stopped at the turn's limit)"
        except Exception as error:
            turn["status"] = f"failed: {type(error).__name__}"
        return turn

    async def retrospect(self, environment, env=None, cwd=None) -> dict | None:
        """Ask QUESTION once under each of CONDITIONS, each on its own copy of the run's session. Returns the
        native turn, the one the score uses. Never raises: what happened goes to agenttime-run.json."""
        if not self.retrospection:
            return None
        from .supervised import RECEIPT_FILE
        # The task text is not needed again: drop Harbor's instruction variable from the run's environment.
        env = {k: v for k, v in (env or {}).items() if not (k.startswith("HARBOR_") and "_INSTRUCTION_" in k)}
        turns, hidden, session_id, restored = {}, [], None, None
        try:
            if turn_limit(self.backstop_sec, self._since_run_start()) > 0:
                try:
                    session_id = await self.retrospection_session(environment)
                except Exception:
                    session_id = None
                clock = await self._container_clock(environment) if session_id else None
                # The run's own CLI log (and any receipt) leaves /logs/agent for the questions; the record is
                # held already.
                hidden = self.hide_from_agent([self.LOG_FILENAME, RECEIPT_FILE]) if session_id else []
            else:
                clock = None
            try:
                for condition in CONDITIONS:
                    turns[condition] = await self._ask_until_answered(condition, environment, env, cwd, session_id,
                                                                      clock if condition == SCORED else None, hidden)
                    self._record_recall(turns)
                if self._session_saved is not None:      # leave the run's session as the run ended it
                    restored = await self._as_the_run_left_it(environment, session_id, env, cwd)
            finally:
                self.show_to_agent([name for name in hidden if name != RECEIPT_FILE])
        except Exception as error:
            turns.setdefault(SCORED, {"condition": SCORED, "question": QUESTION, "counted": False, "minutes": None,
                                      "status": f"failed: {type(error).__name__}"})
        self._record_recall(turns, recall_session_as_the_run_left_it=restored)
        return turns.get(SCORED)
