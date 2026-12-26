"""MiniMax models in MiniMax Code, MiniMax's own agent, on an OpenRouter key.

mcode_log.py holds the settings, the commands and the rules that read MiniMax Code's output; mcode_route.py stands
between it and OpenRouter; this class puts them in a task container, timed by supervisor.py, with the closed-book
switch and the five recall questions.

MiniMax Code is an npm package with native parts, so it is kept whole with a pinned Node built on Alpine
(packages/build_mcode.sh): one package for glibc and musl images, unpacked to /opt/mcode as root. Nothing is installed
from the network. The relay is root's and is started before the timed command, so the agent never holds the key and
the relay is no part of the run the supervisor times. It answers the recall questions too and stops after them.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile

from pydantic import Field

from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions

from . import mcode_log
from ..pinned import PinnedMixin
from ..supervised import SupervisionError
from ..retrospection import AGENT_KWARGS, FILE_MARK, TRANSCRIPT, RetrospectionMixin, marked, stream_file

TOKEN_PATH_ENV = "OPENROUTER_KEY_PATH"
BINARY_PATH_ENV = "MCODE_PACKAGE_PATH"
REQUIRED_ENV = {}
NO_SERVERS = json.dumps({"mcpServers": {}}) + "\n"


class McodeOptions(InstalledAgentOptions):
    reasoning_effort: str | None = Field(default=None)     # goes on --effort (mcode_log.flags)


class TimedMiniMaxCode(RetrospectionMixin, PinnedMixin, BaseInstalledAgent):
    """MiniMax Code with the model file's model and effort. closed_book=True turns off its web search and fetch, for its
    subagents too; retrospection=True asks the five recall questions after a natural run."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV
    RUN_MARKER = mcode_log.RUN_MARKER
    LOG_FILENAME = mcode_log.STREAM_LOG
    REPLAY_PROTOCOL = "minimax-code"
    options_model = McodeOptions

    @staticmethod
    def name() -> str:
        return "minimax-code"

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        self.init_questions(closed_book, retrospection)
        super().__init__(*args, **kwargs)

    def validate_credential(self, data):
        if not re.fullmatch(rb"sk-or-v1-[0-9a-f]{64}", data.strip()):
            raise ValueError("MiniMax Code needs one OpenRouter API key")

    def config_text(self, no_tools: bool = False) -> str:
        return mcode_log.config(self.CLI_MODEL, closed_book=self.closed_book, no_tools=no_tools, effort=self.EFFORT)

    def cli_flags(self, no_tools: bool = False) -> list[str]:
        return mcode_log.flags(self.EFFORT, self.CLI_MODEL, no_tools=no_tools)

    async def install(self, environment):
        await self.ensure_system_dependencies(environment, ("bash", "coreutils"))
        if not self.binary_path.is_file():
            raise ValueError("the pinned MiniMax Code package is missing on this machine")
        root, upload = mcode_log.ROOT, f"{mcode_log.ROOT}/package.tar.gz"
        await self.exec_as_root(environment, command=f"mkdir -p {root}")
        await environment.upload_file(self.binary_path, upload)
        await self.exec_as_root(environment, command=(
            f"tar -xzf {upload} -C {root} --strip-components=1 && rm -f {upload} && chown -R 0:0 {root} && mkdir -p {root}/bin"))
        files = {"bin/mcode": mcode_log.START_FILE.encode(), Path(mcode_log.RUN_CONFIG).name: self.config_text().encode()}
        with tempfile.TemporaryDirectory() as temporary:
            for name, data in files.items():
                local = Path(temporary) / "file"
                local.write_bytes(data)
                await environment.upload_file(local, f"{root}/{name}")
        await self.exec_as_root(environment, command=f"chown -R 0:0 {root}/bin {mcode_log.RUN_CONFIG} && "
                                                     f"chmod -R a+rX,go-w {root} && chmod 755 {mcode_log.CLI} && "
                                                     f"chmod 444 {mcode_log.RUN_CONFIG}")
        result = await self.exec_as_agent(environment, command=f"{mcode_log.CLI} --version")
        if result.return_code != 0 or (result.stdout or "").strip().splitlines()[-1:] != [self.CLI_VERSION]:
            raise SupervisionError("the unpacked MiniMax Code does not match its pinned version")

    async def start_relay(self, environment):
        settings = json.dumps(mcode_log.route_settings(self.CLI_MODEL, self.MODEL, search=not self.closed_book,
                                                     usage_file=f"{self.control_dir}/{mcode_log.USAGE_FILE}"))
        await self.install_files(environment, {mcode_log.ROUTE_FILE: Path(__file__).with_name(mcode_log.ROUTE_FILE).read_bytes(),
                                               mcode_log.SETTINGS_FILE: settings.encode()}, "444")
        await self.install_files(environment, {mcode_log.KEY_FILE: self.credential_data.strip()}, "400")
        command = mcode_log.relay_command(self.control_dir, self.python_command)
        if not await self._root_quietly(environment, command):
            raise SupervisionError("the relay to OpenRouter did not start")

    async def run_native(self, instruction, environment, context):
        logs = self.environment_logs_dir.as_posix()
        try:
            await self.start_relay(environment)
            await self.exec_as_agent(environment, command=mcode_log.run_command(
                instruction, logs, self.cli_flags(), mcode_log.mcp_file(self.mcp_servers or ())))
        finally:
            await self._root_quietly(environment, mcode_log.stop_relay_command(self.control_dir))
            try:
                await self.exec_as_agent(environment, command=mcode_log.save_sessions(logs))
            except Exception:
                pass   # Harbor deletes the task container; preserve the timed outcome.
            await self._record_run_stream(environment)

    async def _record_run_stream(self, environment) -> None:
        """To the run record: whether the run ended on an answer, its tokens (every model call, the subagents' too), what
        OpenRouter served and charged for the run and for its questions (from the relay), the
        subagents still at work when it ended (stopped with it; collect.py flags them), a closed-book run's web tool
        calls (none expected, subagents' included), and the calls to the task's tool servers (collect.py flags a run
        with none)."""
        try:
            stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
            rows = await self._fetch(environment, (self.environment_logs_dir / mcode_log.SESSIONS_DIR / mcode_log.ROWS_FILE).as_posix())
            names = (mcode_log.session_tool_names(rows) if rows else
                     None if stream is None else list(mcode_log.tool_names(stream).values()))
            # The relay's numbers: the run's own file once the questions began (retrospect), else the one file.
            asked = await self._fetch(environment, f"{self.control_dir}/{mcode_log.RUN_USAGE_FILE}")
            latest = await self._fetch(environment, f"{self.control_dir}/{mcode_log.USAGE_FILE}")
            run_bill, question_bill = (mcode_log.billed(asked), mcode_log.billed(latest)) if asked else (mcode_log.billed(latest), None)
            tokens = None if stream is None else mcode_log.tokens(stream, rows)
            if tokens is not None:   # MiniMax Code keeps no thinking tokens; OpenRouter's answers carry them
                tokens["reasoning"] = run_bill["reasoning"] if run_bill else None
            record = {"mcode_ended_on_answer": None if stream is None else mcode_log.ended_on_answer(stream),
                      "tokens": tokens, "openrouter": run_bill, "openrouter_questions": question_bill,
                      "mcode_subagents_cut": None if rows is None else mcode_log.cut_subagents(rows)}
            if self.closed_book:
                record["closed_book_web_tool_calls"] = None if names is None else mcode_log.web_tool_calls(names)
            if self.mcp_servers:
                record["mcp_tool_calls"] = None if names is None else mcode_log.mcp_tool_calls(names)
            self._write_record(record)
        except Exception:
            pass

    def hide_from_agent(self, names) -> list[str]:
        names = list(names)
        if self.LOG_FILENAME in names:
            names.append(mcode_log.STDERR_LOG)
        return super().hide_from_agent(names)

    # ---- the recall questions (retrospection.RetrospectionMixin): each on its own copy of the data folder, so nothing to
    # restore ----

    async def retrospect(self, environment, env=None, cwd=None):
        """The questions, between two readings of the data folder: they work on copies, so the run's own session must
        come out byte for byte as it went in (mcode_data_changed_by_questions: [] when it did). The run's calls keep
        their own numbers, apart from the questions'."""
        await self._root_quietly(environment, mcode_log.set_usage_aside_command(self.control_dir))
        before = mcode_log.digests(await self._quiet(environment, mcode_log.digest_command(), env=env, cwd=cwd))
        try:
            return await super().retrospect(environment, env, cwd)
        finally:
            after = mcode_log.digests(await self._quiet(environment, mcode_log.digest_command(), env=env, cwd=cwd))
            self._write_record({"mcode_data_changed_by_questions": mcode_log.changed(before, after)})

    async def retrospection_session(self, environment):
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return mcode_log.session_id(stream or "")

    async def session_file(self, environment, session_id, env=None, cwd=None):
        try:
            command = mcode_log.find_session(session_id, FILE_MARK)
        except ValueError:
            return None
        return marked(await self._quiet(environment, command, env=env, cwd=cwd), FILE_MARK)

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        logs = self.environment_logs_dir.as_posix()
        stream = f"{logs}/{stream_file(condition)}"
        stderr = f"{logs}/recall-{condition}-stderr.txt"
        if condition in TRANSCRIPT:
            return mcode_log.question_command(stream, stderr, limit, self.config_text(no_tools=True),
                                            self.cli_flags(no_tools=True), prompt_path=prompt_path,
                                            no_tools=True)
        no_tools = condition == "context-only"
        mcp = (NO_SERVERS if no_tools else
               mcode_log.mcp_file(self.mcp_servers or (), oracle) if oracle is not None else None)
        return mcode_log.question_command(stream, stderr, limit, self.config_text(no_tools=no_tools),
                                        self.cli_flags(no_tools=no_tools), session=session_id, mcp=mcp,
                                        no_tools=no_tools)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        return mcode_log.answer(stream, session_id, fork=condition not in TRANSCRIPT)
