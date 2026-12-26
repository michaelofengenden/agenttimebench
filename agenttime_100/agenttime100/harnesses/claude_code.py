"""Claude models in Claude Code, on a setup token, timed by supervisor.py, with the closed-book switch and the five recall
questions.

Harbor 0.23.0 installs Claude Code and builds its one run command. That command is checked against Harbor's own shape,
rewritten (a fresh --session-id, an explicit --model, --permission-prompts none, Claude Code's fallback to another
model after a refusal off) and run under supervisor.py (root's, read-only, run as the agent user). The supervisor writes
duration-receipt.json: a monotonic start just before the CLI launches, the end when the CLI and every process it started
have exited. The receipt is written inside the control folder, out of the agent's reach, and reaches /logs/agent only
when the run ends (supervised.py).

Ends: a natural end returns normally. At the silent cut BackstopReached is raised, a NonZeroAgentExitCodeError, so Harbor
still runs the verifier. A natural end whose CLI exited non-zero or whose stream does not end in one successful result
(receipt error_code native_process_failure / native_terminal_invalid) raises NativeEndFlagged, also graded, and the flag
stays in result.json. Anything else raises SupervisionError, which Harbor does not grade.

Sign-in: the job env names the setup-token file (CLAUDE_OAUTH_TOKEN_PATH); the token is read here, when the agent object
is made, and placed in the agent's extra_env as CLAUDE_CODE_OAUTH_TOKEN, so it never sits in job.json and Harbor scrubs
its value from trial outputs. OAuth is forced in code (_should_force_oauth), not with CLAUDE_FORCE_OAUTH=1 in the env:
Harbor treats every *AUTH* env value as a secret and would replace every "1" in the trial's files. API keys are refused.

Job kwargs: version, reasoning_effort, backstop_sec, process_policy, closed_book and retrospection. closed_book=True
(GPQA, HLE) adds --disallowedTools WebSearch WebFetch to the run, so Claude Code's own web tools are off where the
container has no internet. retrospection=True (natural runs only) asks the question of retrospection.py five times, each
on its own copy of the finished session (retrospection.CONDITIONS). Three are Claude Code's own fork, --resume <session
id> --fork-session, which writes a new session and leaves the run's untouched: native (the run's flags), context-only
(plus --tools "") and oracle (plus the elapsed-time tool through --mcp-config). Two are a fresh session with --tools ""
and an empty system prompt, in an empty folder, whose prompt is the run's transcript as text (replay, scrubbed). --tools
"" turns off only Claude Code's own tools, so these three also get --strict-mcp-config, which leaves out the tool servers
that a task brings (Harbor lists them in the config folder: WebArena's browser, Vending Bench's simulator). A fork's
answer counts only when the stream ends in a successful result of the fork's own new session id.
"""
from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import re
import shlex
import stat

from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.installed.claude_code import ClaudeCode

from .. import settings, supervisor
from ..supervisor import NOTE_TOKEN, limit_event
from ..supervised import SupervisedMixin, SupervisionError
from ..retrospection import (AGENT_KWARGS, EXIT_MARK, FILE_MARK, ORACLE_TOOL, QUESTION, SCORED, TRANSCRIPT, RetrospectionMixin,
                      claude_answer, claude_oracle_config, log_events, marked, stream_file, time_limited)

RUN_MARKER = "claude --verbose --output-format=stream-json "
MODEL_POLICY_PREFIX = "export CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1; "
TOKEN_PATH_ENV = "CLAUDE_OAUTH_TOKEN_PATH"
OWN_KWARGS = ("backstop_sec", "process_policy", *AGENT_KWARGS)
# The closed-book switch (the same for every agent: the harness's own web tools off on closed-book tasks).
CLOSED_BOOK_FLAGS = "--disallowedTools WebSearch WebFetch"
NO_TOOLS_FLAGS = "--tools '' --strict-mcp-config "
REQUIRED_ENV = {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}  # -p waits for its own background tasks
FORBIDDEN_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_FORCE_OAUTH", "CLAUDE_CODE_OAUTH_TOKEN",
                 "ANTHROPIC_BASE_URL")
# On some tasks the container reaches only the model API, so the online installer cannot run there. The packages folder
# holds Claude Code's own release binaries (packages/fetch_clis.py checks them against the model file's sha256), and
# install copies the matching one to ~/.local/bin/claude, where Harbor's version check finds it and skips the online
# install. The files are named by CLI version, so a model file on another version finds its own.


def load_token(path: Path) -> str:
    """The setup-token, from one root-owned 0600 regular file; its value is never shown."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) != 0o600
                or meta.st_uid != os.getuid() or not 0 < meta.st_size <= 64 * 1024):
            raise ValueError("the Claude setup-token file must be one 0600 regular file owned by this user")
        data = os.read(fd, meta.st_size + 1)
    finally:
        os.close(fd)
    token = data.decode("utf-8").strip()
    if not token or any(character.isspace() for character in token):
        raise ValueError("the Claude setup-token file must hold exactly one token")
    return token


class TimedClaudeCode(RetrospectionMixin, SupervisedMixin, ClaudeCode):
    """Claude Code with the model file's model, effort and version (agenttime100.models), timed by supervisor.py."""

    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    RUN_MARKER = RUN_MARKER
    TERMINAL_PROTOCOL = "claude-code"
    PROCESS_POLICY = supervisor.QUIESCENCE
    USAGE_WAIT_SEC = 30 * 86400       # a run waits out a usage limit and goes on: room for that in Harbor's timeout
    # Reinstall python3 when the shared probe finds no 3.9+ interpreter.
    SYSTEM_PACKAGES = {**ClaudeCode.SYSTEM_PACKAGES, "python3": replace(
        BaseInstalledAgent.SYSTEM_PACKAGES["python3"], always_install=True)}

    async def install(self, environment) -> None:
        if not await self._installed_claude_satisfies_version(environment):
            musl = (await environment.exec(command="ldd --version 2>&1 | grep -qi musl || [ -f /etc/alpine-release ]", timeout_sec=30)).return_code == 0
            local = Path(self.binaries()["musl" if musl else "glibc"])
            if local.is_file():
                remote = f"{self.control_dir}/claude-cli"
                await self.exec_as_root(environment, command=f"mkdir -p {shlex.quote(self.control_dir)} && chmod 755 {shlex.quote(self.control_dir)}")
                await environment.upload_file(local, remote)
                await self.exec_as_root(environment, command=f"chmod 555 {shlex.quote(remote)}")
                await self.exec_as_agent(environment, command=f'mkdir -p "$HOME/.local/bin" && cp {shlex.quote(remote)} "$HOME/.local/bin/claude" && chmod 755 "$HOME/.local/bin/claude"')
        await super().install(environment)

    @classmethod
    def binaries(cls) -> dict:
        """The pinned release binaries in the packages folder, glibc and musl: claude-<version>-linux-x64, or a model
        file's own cli.artifact, and the same name with -musl."""
        artifact = (cls.MODEL_FILE or {}).get("cli", {}).get("artifact") or f"claude-{cls.CLI_VERSION}-linux-x64"
        return {"glibc": str(settings.PACKAGES / artifact), "musl": str(settings.PACKAGES / f"{artifact}-musl")}

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        """Harbor validates job kwargs against ClaudeCode's options; ours are not among them."""
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in OWN_KWARGS}, env)

    @classmethod
    def preflight(cls, kwargs=None, env=None) -> None:
        env = dict(env or {})
        token_path = env.pop(TOKEN_PATH_ENV, "")
        if not token_path or not Path(token_path).is_file():
            raise ValueError(f"{TOKEN_PATH_ENV} must name the setup-token file on this host")
        super().preflight(kwargs=kwargs, env=env)

    def __init__(self, *args, backstop_sec: float, process_policy: str | None = None, closed_book: bool = False,
                 retrospection: bool = False, **kwargs):
        self.init_questions(closed_book, retrospection)
        model = str(kwargs.get("model_name") or "").split("/")[-1]
        if (model != self.MODEL.split("/")[-1] or kwargs.get("reasoning_effort") != self.EFFORT
                or kwargs.get("version") != self.CLI_VERSION or kwargs.get("config") is not None):
            raise ValueError(f"this agent runs {self.MODEL} at {self.EFFORT} effort in Claude Code {self.CLI_VERSION} only")
        extra_env = dict(kwargs.get("extra_env") or {})
        token_path = extra_env.pop(TOKEN_PATH_ENV, "")
        if (not token_path or any(name in extra_env for name in FORBIDDEN_ENV)
                or any(extra_env.get(k) != v for k, v in REQUIRED_ENV.items())):
            raise ValueError("this agent signs in with a setup-token file, never an API key")
        kwargs["extra_env"] = {**extra_env, "CLAUDE_CODE_OAUTH_TOKEN": load_token(Path(token_path))}
        super().__init__(*args, **kwargs)
        if self._resolved_flags.get("reasoning_effort") != self.EFFORT:
            raise ValueError(f"Harbor did not resolve --effort {self.EFFORT}")
        self.init_supervision(backstop_sec, process_policy)

    def _should_force_oauth(self) -> bool:
        return True

    def harbor_command(self, instruction_var: str) -> str:
        """Harbor 0.23.0 ClaudeCode.run's command for this job (no --settings, no resume)."""
        flags = self.build_cli_flags()
        return (
            'export PATH="$HOME/.local/bin:$PATH"; '
            f'{instruction_var}="${instruction_var.upper()}"; '
            f"unset {instruction_var.upper()}; "
            f'printf "%s" "${instruction_var}" | '
            f"{RUN_MARKER}{flags + ' ' if flags else ''}--print 2>&1 | tee "
            f"{(self.environment_logs_dir / 'claude-code.txt').as_posix()}"
        )

    def native_command(self, command: str) -> str:
        names = set(re.findall(r"\bharbor_claude_code_instruction_[0-9a-f]{32}\b", command))
        if len(names) != 1 or command != self.harbor_command(next(iter(names))):
            raise SupervisionError("Harbor's Claude Code command has an unexpected shape")
        flags = f"--session-id {shlex.quote(self.expected_session_id)} {self.own_flags()}"
        return MODEL_POLICY_PREFIX + command.replace(RUN_MARKER, RUN_MARKER + flags, 1)

    def resume_command(self, native: str) -> str:
        """The command that goes on after a usage limit (supervisor.py): the run's own, with --resume for --session-id,
        the supervisor's note for the instruction, and the same log added to."""
        name = re.search(r"\bharbor_claude_code_instruction_[0-9a-f]{32}\b", native).group(0)
        for old, new in ((f'printf "%s" "${name}" | ', f"printf '%s' {NOTE_TOKEN} | "),
                         (f"--session-id {shlex.quote(self.expected_session_id)} ",
                          f"--resume {shlex.quote(self.expected_session_id)} "),
                         (" 2>&1 | tee ", " 2>&1 | tee -a ")):
            if native.count(old) != 1:
                raise SupervisionError("the Claude Code command has an unexpected shape")
            native = native.replace(old, new)
        return native

    def usage_limit(self, stream: str):
        """(a question's stream stopped on a usage limit, the reset it names)."""
        stopped, resets_at = False, None
        for event in log_events(stream):
            here, reset = limit_event(event)
            stopped, resets_at = stopped or here, reset or resets_at
        return stopped, resets_at

    def own_flags(self) -> str:
        """The flags this class adds to Harbor's own, after the session flag (run and retrospection turn alike)."""
        return (f"--model {shlex.quote(self.CLI_MODEL)} --permission-prompts none "
                + (CLOSED_BOOK_FLAGS + " " if self.closed_book else ""))

    async def retrospection_session(self, environment) -> str:
        return self.expected_session_id

    def recall_command(self, condition: str, limit: int, session_id: str, prompt_path: str | None = None,
                       new_session: str | None = None, oracle=None, question: str = QUESTION) -> str:
        """One question turn (retrospection.CONDITIONS): the run's command with the question in place of the instruction.
        A fork is --resume <the run's session id> --fork-session in place of --session-id; a transcript condition is
        a fresh session in an empty folder that reads its prompt from prompt_path. The pipeline is printf (or cat) |
        claude | tee, so the exit code echoed is PIPESTATUS[1]: the CLI's, or timeout's 124."""
        flags = self.build_cli_flags()
        stream = (self.environment_logs_dir / stream_file(condition)).as_posix()
        place, source, more = "", f"printf '%s' {shlex.quote(question)}", ""
        if condition in TRANSCRIPT:
            place, source = 'cd "$(mktemp -d)"; ', f"cat {shlex.quote(prompt_path)}"
            session, more = f"--session-id {shlex.quote(new_session)}", NO_TOOLS_FLAGS + "--system-prompt '' "
        else:
            session = f"--resume {shlex.quote(session_id)} --fork-session"
            if condition == "context-only":
                more = NO_TOOLS_FLAGS
            elif condition == "oracle":
                more = f"--mcp-config {shlex.quote(claude_oracle_config(*oracle))} --allowedTools {ORACLE_TOOL} "
        return (MODEL_POLICY_PREFIX + 'export PATH="$HOME/.local/bin:$PATH"; ' + place
                + f"{source} | {time_limited(limit)}"
                f"{RUN_MARKER}{session} {self.own_flags()}{more}{flags + ' ' if flags else ''}"
                f"--print 2>&1 | tee {shlex.quote(stream)}; echo {EXIT_MARK}${{PIPESTATUS[1]}}")

    def retrospection_command(self, limit: int, session_id: str) -> str:
        """The native question: the one the score uses."""
        return self.recall_command(SCORED, limit, session_id)

    @staticmethod
    def recall_answer(condition: str, stream: str, session_id: str | None = None, details: dict | None = None):
        """Only a successful result event, of the fresh session a transcript condition started or of a
        fork's own new session id (never the run's own id: a fork does not continue the run's session)."""
        if condition in TRANSCRIPT:
            return claude_answer(stream, (details or {}).get("new_session"))
        return claude_answer(stream, forked_from=session_id)

    async def session_file(self, environment, session_id, env=None, cwd=None):
        """The run's session file under Claude Code's config folder (forks write their own files beside it)."""
        name = shlex.quote(f"{session_id}.jsonl")
        out = await self._quiet(environment, (
            'f=$(find "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects" -type f -name ' + name
            + f' 2>/dev/null | head -n 1); echo {FILE_MARK}"$f"'), env=env, cwd=cwd)
        return marked(out, FILE_MARK)
