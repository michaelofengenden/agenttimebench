"""GPT models in Codex on a ChatGPT login, timed by supervisor.py, with the closed-book switch and the five recall
questions.

closed_book=True adds CLOSED_BOOK_FLAG to the run, so Codex's own web search is off where the container has no internet.
retrospection=True (natural runs only) asks the question of retrospection.py five times after the receipt is written,
inside the run's exec while CODEX_HOME and its login still exist, each on its own copy of the finished session
(retrospection.CONDITIONS). The measured run itself is never a resume.

Model, CLI model id, effort and CLI version are class attributes that a model file sets (agenttime100.models), and it may
set two flags. "fork": true (Codex 0.177.1 has `codex exec fork`) asks native, context-only and oracle on `codex exec fork
<run's thread>`: nothing is saved or put back, and an answer counts only from a thread that is not the run's. Without it,
the rollout file is copied once after the run (session_save) and put back before each later question and after the last
(session_restore), and the questions are `codex exec resume`. "no_tools": a flag list in place of
retrospection.CODEX_NO_TOOLS.

native keeps the run's flags; context-only turns the tools off (the answer counts only if the turn made no tool call);
oracle adds the elapsed-time tool with -c mcp_servers.elapsed.*; replay and scrubbed are a fresh `codex exec` with the
tools off, in an empty folder, whose prompt is the run's transcript as text.
"""
import json
from pathlib import Path
import re
import shlex
import tempfile
from harbor.agents.installed.codex import Codex
from ..pinned import PinnedMixin
from ..retrospection import (AGENT_KWARGS, CODEX_TOOLS_ON, DONE_MARK, FILE_MARK, SCORED, TRANSCRIPT,
                             RetrospectionMixin, codex_answer, codex_no_tool_flags, codex_oracle_flags,
                             codex_thread_id, codex_turn_command, marked, stream_file)

TOKEN_PATH_ENV = "CODEX_AUTH_JSON_PATH"
CODEX_HOME = '"${CODEX_HOME:-/tmp/codex-home}"'         # shell text: the run's Codex home (Harbor sets CODEX_HOME)
SESSION_COPY = "agenttime-run-session.jsonl"            # the rollout as the run ended it, kept in the Codex home
REQUIRED_ENV = {}
# On some tasks the container reaches only the model API, so Harbor's apt/nvm/npm install cannot run there. The packages
# folder holds npm's own linux-x64 platform package of Codex; install unpacks it and adds a wrapper that does what npm's
# bin/codex.js does: run the same native binary with CODEX_MANAGED_PACKAGE_ROOT and CODEX_MANAGED_BY_NPM=1. ripgrep comes
# from the package when the image has none. One folder per CLI version (TimedCodex.package_root).
BINARY_PATH_ENV = "CODEX_PACKAGE_PATH"
PACKAGE_ROOT = "/opt/agenttime-codex-{version}"
# The closed-book switch: Codex's config `web_search` ("disabled" | "cached" | "live"; Harbor 0.23.0's
# CodexOptions.web_search).
CLOSED_BOOK_FLAG = '-c web_search="disabled"'
NO_TOOL_FLAG = re.compile(r"--disable [a-z][a-z0-9_]*")   # one entry of a model file's "no_tools" list


def check_flags(flags: dict) -> None:
    """A model file's Codex flags: "fork" true or false, "no_tools" a list of --disable <feature> flags."""
    no_tools = flags.get("no_tools", [])
    if (set(flags) - {"fork", "no_tools"} or not isinstance(flags.get("fork", False), bool)
            or not isinstance(no_tools, list) or not all(isinstance(f, str) and NO_TOOL_FLAG.fullmatch(f) for f in no_tools)):
        raise ValueError('Codex model file flags: "fork" true or false, "no_tools" a list of "--disable <feature>"')


class TimedCodex(RetrospectionMixin, PinnedMixin, Codex):
    """Codex with the model file's model, effort and version (agenttime100.models)."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV
    RUN_MARKER = "codex exec "
    TERMINAL_PROTOCOL = "codex"
    LOG_FILENAME = "codex.txt"

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        check_flags(self.FLAGS)
        self.init_questions(closed_book, retrospection)
        self.native_run_command = None
        self._rollout = None      # the container path of the run's rollout file, once a copy of it is kept
        super().__init__(*args, **kwargs)

    def validate_credential(self, data):
        try:
            document = json.loads(data)
            tokens = document["tokens"]
            if document.get("OPENAI_API_KEY") or not all(isinstance(tokens.get(k), str) and tokens[k] for k in ("access_token", "refresh_token")):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("Codex requires a valid ChatGPT login file") from None

    @property
    def package_root(self):
        """Where install unpacks the pinned package in the container: one folder per CLI version."""
        return PACKAGE_ROOT.format(version=self.CLI_VERSION)

    async def install(self, environment):
        if self.binary_path is None or not self.binary_path.is_file():
            raise ValueError("pinned Codex package is missing on this machine")
        package_root = self.package_root
        root, vendor = shlex.quote(package_root), f"{package_root}/vendor/x86_64-unknown-linux-musl"
        remote = f"{self.control_dir}/codex-package.tgz"
        await self.exec_as_root(environment, command=f"mkdir -p {shlex.quote(self.control_dir)} && chmod 755 {shlex.quote(self.control_dir)}")
        await environment.upload_file(self.binary_path, remote)
        wrapper = f"#!/bin/sh\nCODEX_MANAGED_PACKAGE_ROOT={package_root} CODEX_MANAGED_BY_NPM=1 exec {vendor}/bin/codex \"$@\"\n"
        await self.exec_as_root(environment, command=(
            f"set -e; rm -rf {root}; mkdir -p {root}; tar -xzf {shlex.quote(remote)} -C {root} --strip-components=1; "
            f"rm -f {shlex.quote(remote)}; chmod -R a+rX {root}; printf %s {shlex.quote(wrapper)} > /usr/local/bin/codex; "
            f"chmod 755 /usr/local/bin/codex; command -v rg >/dev/null 2>&1 || ln -sf {vendor}/codex-path/rg /usr/local/bin/rg"))
        result = await self.exec_as_agent(environment, command="codex --version")
        if result.return_code != 0 or (result.stdout or "").strip().split()[-1:] != [self.CLI_VERSION]:
            from ..supervised import SupervisionError
            said = ((result.stdout or "") + " " + (getattr(result, "stderr", None) or "")).strip()[:200]
            raise SupervisionError("installed Codex does not match its pinned version "
                                   f"(exit {result.return_code}, said {said!r})")

    def _resolve_auth_json_path(self):
        return self._auth_upload_path

    async def run_native(self, instruction, environment, context):
        # Upload exactly the bytes whose secrets were registered at construction.
        # A controller-side file change must not introduce an unregistered token.
        with tempfile.TemporaryDirectory(dir=self.credential_path.parent) as temporary:
            self._auth_upload_path = Path(temporary) / "private-seed"
            self._auth_upload_path.write_bytes(self.credential_data)
            self._auth_upload_path.chmod(0o600)
            try:
                await Codex.run(self, instruction, environment, context)
            finally:
                self._auth_upload_path = None

    async def exec_as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if self.RUN_MARKER not in command:
            return await super().exec_as_agent(environment, command, env, cwd, timeout_sec)
        try:
            return await super().exec_as_agent(environment, command, env, cwd, timeout_sec)
        finally:
            # Codex may atomically replace CODEX_HOME/auth.json, breaking Harbor's
            # initial symlink; read the home path, before Codex.run's finally deletes it.
            await self.refresh_credential(environment, "/tmp/codex-home/auth.json")

    def harbor_command(self, instruction: str) -> str:
        """Harbor 0.23.0 Codex.run's command for this job (fresh run, no resume)."""
        flags = self.build_cli_flags()
        return ("if [ -s ~/.nvm/nvm.sh ]; then . ~/.nvm/nvm.sh; fi; "
                "codex exec --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check "
                f"--model {self.model_name.split('/')[-1]} --json --enable unified_exec {flags + ' ' if flags else ''}-- "
                f"{shlex.quote(instruction)} 2>&1 </dev/null | tee {(self.environment_logs_dir / self.LOG_FILENAME).as_posix()}")

    def native_command(self, command):
        harbor_model = self.model_name.split("/")[-1]       # what Harbor puts on --model
        if self.CLI_MODEL != harbor_model:                  # a model file whose CLI id differs from it
            command = command.replace(f"--model {harbor_model} ", f"--model {self.CLI_MODEL} ", 1)
        required = (f"--model {self.CLI_MODEL} ", "--json ", f"-c model_reasoning_effort={self.EFFORT}",
                    "--skip-git-repo-check ")
        if not all(part in command for part in required) or "exec resume " in command or " -- " not in command:
            from ..supervised import SupervisionError
            raise SupervisionError("unexpected Harbor Codex command")
        if self.closed_book:
            flags, marker, rest = command.partition(" -- ")   # Harbor's end of flags; the instruction follows
            command = f"{flags} {CLOSED_BOOK_FLAG}{marker}{rest}"
        self.native_run_command = command
        return command

    async def retrospection_session(self, environment):
        """The run's thread id, from the thread.started event in its codex.txt."""
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return codex_thread_id(stream or "")

    @property
    def forks(self):
        """A model file's "fork": true (Codex 0.177.1 on): the session questions are `codex exec fork` of the run's
        thread, each a new session, so the run's own is never written to and needs no copy put back."""
        return self.FLAGS.get("fork") is True

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        """One question turn (retrospection.CONDITIONS), built from the run's own command. A model file's "no_tools" flag
        list replaces the default one in the turns offered no tool."""
        if self.native_run_command is None:
            raise ValueError("the run's command was never seen")
        native = self.native_run_command
        stream = (self.environment_logs_dir / stream_file(condition)).as_posix()
        no_tools = codex_no_tool_flags(native, self.FLAGS.get("no_tools"))
        if condition in TRANSCRIPT:      # a fresh session with no tool, in an empty folder, the transcript on stdin
            return 'cd "$(mktemp -d)"; ' + codex_turn_command(
                native, stream, limit, add=no_tools, drop=CODEX_TOOLS_ON, prompt_path=prompt_path)
        if condition == "context-only":
            return codex_turn_command(native, stream, limit, session_id=session_id, add=no_tools, drop=CODEX_TOOLS_ON,
                                      fork=self.forks)
        add = codex_oracle_flags(*oracle) if condition == "oracle" else ()
        return codex_turn_command(native, stream, limit, session_id=session_id, add=add, fork=self.forks)

    def retrospection_command(self, limit, session_id):
        """The native question: the one the score uses."""
        return self.recall_command(SCORED, limit, session_id)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        """Only a turn.completed turn with no failure. A resumed copy of the session keeps the run's
        thread id (codex exec resume reports it); a fork and a transcript condition are a new thread, never the run's."""
        if condition in TRANSCRIPT:
            return None if codex_thread_id(stream) in (None, session_id) else codex_answer(stream)
        if self.forks:
            return codex_answer(stream, forked_from=session_id) if session_id else None
        return codex_answer(stream, session_id)

    def _find_rollout(self, session_id) -> str:
        name = shlex.quote(f"*{session_id}*.jsonl")
        return f"f=$(find {CODEX_HOME}/sessions -type f -name {name} 2>/dev/null | head -n 1)"

    async def session_save(self, environment, session_id, env=None, cwd=None):
        """Copy the run's rollout file once, beside the sessions folder; remember where the rollout is. Nothing to do
        when the questions fork."""
        if self.forks:
            return True
        out = await self._quiet(environment, (
            f'{self._find_rollout(session_id)}; [ -n "$f" ] && cp -p "$f" {CODEX_HOME}/{SESSION_COPY} '
            f'&& echo {FILE_MARK}"$f"'), env=env, cwd=cwd)
        self._rollout = marked(out, FILE_MARK)
        return self._rollout is not None

    async def session_restore(self, environment, session_id, env=None, cwd=None):
        """Put the copy back over the rollout: the next resume sees the session as the run ended it. A fork never
        changed it."""
        if self.forks:
            return True
        if not self._rollout:
            return False
        out = await self._quiet(environment, (
            f"cp -p {CODEX_HOME}/{SESSION_COPY} {shlex.quote(self._rollout)} && echo {DONE_MARK}"), env=env, cwd=cwd)
        return out is not None and DONE_MARK in out

    async def session_file(self, environment, session_id, env=None, cwd=None):
        if self._rollout:
            return self._rollout
        out = await self._quiet(environment, f'{self._find_rollout(session_id)}; echo {FILE_MARK}"$f"',
                                env=env, cwd=cwd)
        return marked(out, FILE_MARK)
