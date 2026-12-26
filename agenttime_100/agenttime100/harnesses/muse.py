"""Muse models in Muse Code, Meta's own agent, on an OpenRouter key.

muse_log.py holds the settings, the commands and the rules that read Muse's output; muse_route.py stands between Muse
and OpenRouter; this class puts them in a task container, timed by supervisor.py, with the closed-book switch and the
five recall questions.

The relay is root's and is started before the timed command, so the agent never holds the key and the relay is no part
of the run the supervisor times. It answers the recall questions too and stops after them.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from pydantic import Field

from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions

from . import muse_log
from ..pinned import PinnedMixin
from ..supervised import SupervisionError
from ..retrospection import AGENT_KWARGS, FILE_MARK, TRANSCRIPT, RetrospectionMixin, marked, stream_file

TOKEN_PATH_ENV = "OPENROUTER_KEY_PATH"
BINARY_PATH_ENV = "MUSE_BINARY_PATH"
REQUIRED_ENV = {}


class MuseOptions(InstalledAgentOptions):
    reasoning_effort: str | None = Field(default=None)     # goes on a flag of ours (muse_log.flags)


class TimedMuseCode(RetrospectionMixin, PinnedMixin, BaseInstalledAgent):
    """Muse Code with the model file's model and effort. closed_book=True turns off its web search and fetch;
    retrospection=True asks the five recall questions after a natural run."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV
    RUN_MARKER = muse_log.RUN_MARKER
    LOG_FILENAME = muse_log.STREAM_LOG
    REPLAY_PROTOCOL = "muse-code"
    options_model = MuseOptions

    @staticmethod
    def name() -> str:
        return "muse-code"

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        self.init_questions(closed_book, retrospection)
        super().__init__(*args, **kwargs)

    def validate_credential(self, data):
        if not re.fullmatch(rb"sk-or-v1-[0-9a-f]{64}", data.strip()):
            raise ValueError("Muse Code needs one OpenRouter API key")

    def flags(self, **changes) -> list[str]:
        return muse_log.flags(self.CLI_MODEL, self.EFFORT, **{"closed_book": self.closed_book,
                                                           "servers": self.mcp_servers or (), **changes})

    @staticmethod
    def parse_version(stdout):
        # "Muse Code 1.4.28 (1.4.28-R10562.1)": the pin is the full build, not the short version.
        match = re.search(r"\d+\.\d+\.\d+-R\d+(?:\.\d+)*", stdout)
        return match.group(0) if match else stdout.strip()

    async def install(self, environment):
        await self.ensure_system_dependencies(environment, ("bash", "coreutils"))
        await self.install_binary(environment, "muse", self.parse_version)

    async def start_relay(self, environment):
        settings = json.dumps(muse_log.route_settings(self.CLI_MODEL, self.MODEL))
        await self.install_files(environment, {muse_log.ROUTE_FILE: Path(__file__).with_name(muse_log.ROUTE_FILE).read_bytes(),
                                               muse_log.SETTINGS_FILE: settings.encode()}, "444")
        await self.install_files(environment, {muse_log.KEY_FILE: self.credential_data.strip()}, "400")
        command = muse_log.relay_command(self.control_dir, self.python_command)
        if not await self._root_quietly(environment, command):
            raise SupervisionError("the relay to OpenRouter did not start")

    async def run_native(self, instruction, environment, context):
        logs = self.environment_logs_dir.as_posix()
        try:
            await self.start_relay(environment)
            await self.exec_as_agent(environment, command=muse_log.run_command(instruction, logs, self.flags()))
        finally:
            await self._root_quietly(environment, muse_log.stop_relay_command(self.control_dir))
            await self._record_run_stream(environment)
            try:
                await self.exec_as_agent(environment, command=muse_log.save_sessions(logs))
            except Exception:
                pass   # Harbor deletes the task container; preserve the timed outcome.

    async def _record_run_stream(self, environment) -> None:
        """To the run record: whether the run ended on an answer, its tokens, a closed-book run's web tool calls (none
        expected), and the calls to the task's tool servers (collect.py flags a run with none)."""
        try:
            stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
            record = {"muse_ended_on_answer": None if stream is None else muse_log.ended_on_answer(stream),
                      "tokens": None if stream is None else muse_log.tokens(stream)}
            if self.closed_book:
                record["closed_book_web_tool_calls"] = None if stream is None else muse_log.web_tool_calls(stream)
            if self.mcp_servers:
                record["mcp_tool_calls"] = None if stream is None else muse_log.mcp_tool_calls(stream)
            self._write_record(record)
        except Exception:
            pass

    def hide_from_agent(self, names) -> list[str]:
        names = list(names)
        if self.LOG_FILENAME in names:
            names.append(muse_log.STDERR_LOG)
        return super().hide_from_agent(names)

    # ---- the recall questions (retrospection.RetrospectionMixin): each on its own copy of Muse's folders, so nothing to
    # restore ----

    async def retrospection_session(self, environment):
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return muse_log.session_id(stream or "")

    async def session_file(self, environment, session_id, env=None, cwd=None):
        try:
            command = muse_log.find_session(session_id, FILE_MARK)
        except ValueError:
            return None
        return marked(await self._quiet(environment, command, env=env, cwd=cwd), FILE_MARK)

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        logs = self.environment_logs_dir.as_posix()
        stream = f"{logs}/{stream_file(condition)}"
        stderr = f"{logs}/recall-{condition}-stderr.txt"
        if condition in TRANSCRIPT:
            return muse_log.question_command(stream, stderr, limit, self.flags(no_tools=True), prompt_path=prompt_path)
        options = self.flags(no_tools=condition == "context-only", oracle=oracle)
        return muse_log.question_command(stream, stderr, limit, options, session=session_id)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        return muse_log.answer(stream, session_id, fork=condition not in TRANSCRIPT)
