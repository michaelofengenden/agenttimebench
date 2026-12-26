"""Mistral models in Mistral Vibe, Mistral's own agent, on an OpenRouter key.

vibe_log.py holds the settings, the commands and the rules that read Vibe's output; vibe_route.py stands between it and
OpenRouter, in the place of Mistral's own API; vibe_files.py reads its sessions; this class puts them in a task
container, timed by supervisor.py, with the closed-book switch and the five recall questions.

Vibe is a set of Python packages, so it is kept whole with a Python and a C library of its own
(packages/build_vibe.sh): one package for glibc and musl images, unpacked to /opt/vibe as root. Nothing is installed from
the network. The relay is root's and is started before the timed command, so the agent never holds the key and the
relay is no part of the run the supervisor times. It answers the recall questions too and stops after them. It runs on
the package's Python, whose certificates it can use in an image that has none.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile

from pydantic import Field

from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions

from . import vibe_log
from ..pinned import PinnedMixin
from ..supervised import SupervisionError
from ..retrospection import AGENT_KWARGS, FILE_MARK, TRANSCRIPT, RetrospectionMixin, marked, stream_file

TOKEN_PATH_ENV = "OPENROUTER_KEY_PATH"
BINARY_PATH_ENV = "VIBE_PACKAGE_PATH"
REQUIRED_ENV = {}


class VibeOptions(InstalledAgentOptions):
    reasoning_effort: str | None = Field(default=None)     # the model's "thinking" in config.toml (vibe_log.config)


class TimedMistralVibe(RetrospectionMixin, PinnedMixin, BaseInstalledAgent):
    """Mistral Vibe with the model file's model and effort. closed_book=True turns off its web search and fetch, for its
    subagents too; retrospection=True asks the five recall questions after a natural run."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV
    RUN_MARKER = vibe_log.RUN_MARKER
    LOG_FILENAME = vibe_log.STREAM_LOG
    REPLAY_PROTOCOL = "mistral-vibe"
    options_model = VibeOptions

    @staticmethod
    def name() -> str:
        return "mistral-vibe"

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        self.init_questions(closed_book, retrospection)
        super().__init__(*args, **kwargs)

    def validate_credential(self, data):
        if not re.fullmatch(rb"sk-or-v1-[0-9a-f]{64}", data.strip()):
            raise ValueError("Mistral Vibe needs one OpenRouter API key")

    def config_text(self, no_tools: bool = False, oracle=None) -> str:
        return vibe_log.config(self.CLI_MODEL, self.EFFORT, closed_book=self.closed_book, no_tools=no_tools,
                             servers=() if no_tools else self.mcp_servers or (), oracle=oracle)

    async def install(self, environment):
        await self.ensure_system_dependencies(environment, ("bash", "coreutils"))
        if not self.binary_path.is_file():
            raise ValueError("the pinned Mistral Vibe package is missing on this machine")
        root, upload = vibe_log.ROOT, f"{vibe_log.ROOT}/package.tar.gz"
        await self.exec_as_root(environment, command=f"mkdir -p {root}")
        await environment.upload_file(self.binary_path, upload)
        await self.exec_as_root(environment, command=(
            f"tar -xzf {upload} -C {root} --strip-components=1 && rm -f {upload} && chown -R 0:0 {root}"))
        await environment.upload_file(Path(__file__).with_name(vibe_log.FILES), f"{root}/{vibe_log.FILES}")
        await self.exec_as_root(environment, command=f"chown 0:0 {root}/{vibe_log.FILES} && chmod -R a+rX,go-w {root}")
        result = await self.exec_as_agent(environment, command=f"{vibe_log.CLI} --version")
        if result.return_code != 0 or (result.stdout or "").strip().splitlines()[-1:] != [f"vibe {self.CLI_VERSION}"]:
            raise SupervisionError("the unpacked Mistral Vibe does not match its pinned version")

    async def start_relay(self, environment):
        settings = json.dumps(vibe_log.route_settings(
            self.CLI_MODEL, self.MODEL, search=not self.closed_book, usage_file=f"{self.control_dir}/{vibe_log.USAGE_FILE}"))
        await self.install_files(environment, {vibe_log.ROUTE_FILE: Path(__file__).with_name(vibe_log.ROUTE_FILE).read_bytes(),
                                               vibe_log.SETTINGS_FILE: settings.encode()}, "444")
        await self.install_files(environment, {vibe_log.KEY_FILE: self.credential_data.strip()}, "400")
        command = vibe_log.relay_command(self.control_dir, f"{vibe_log.ROOT}/bin/python3.13")
        if not await self._root_quietly(environment, command):
            raise SupervisionError("the relay to OpenRouter did not start")

    async def stop_relay(self, environment):
        await self._root_quietly(environment, vibe_log.stop_relay_command(self.control_dir))

    async def run_native(self, instruction, environment, context):
        logs = self.environment_logs_dir.as_posix()
        try:
            await self.start_relay(environment)
            await self.exec_as_agent(environment, command=vibe_log.run_command(instruction, logs, self.config_text()))
        finally:
            await self.stop_relay(environment)
            try:
                await self.exec_as_agent(environment, command=vibe_log.save_sessions(logs))
            except Exception:
                pass   # Harbor deletes the task container; preserve the timed outcome.
            await self._record_run_stream(environment)

    async def _saved_sessions(self, environment) -> list[str] | None:
        """The session files that save_sessions wrote, or None when they cannot be read."""
        try:
            with tempfile.TemporaryDirectory() as temporary:
                await environment.download_dir((self.environment_logs_dir / vibe_log.SESSIONS_DIR).as_posix(), Path(temporary))
                return [path.read_text(errors="replace") for path in sorted(Path(temporary).rglob("*.jsonl"))] or None
        except Exception:
            return None

    async def _record_run_stream(self, environment) -> None:
        """To the run record: whether the run ended on an answer, its tokens (every model call, the subagents' too), what
        OpenRouter served and charged for the run and for its questions (from the relay), the seconds Vibe went on after
        the agent's final message (it waits for subagents that still work; collect.py flags a long wait), a closed-book
        run's web tool calls (none expected, subagents' included), and the calls to the task's tool servers (collect.py
        flags a run with none)."""
        try:
            stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
            sessions = await self._saved_sessions(environment)
            names = ([name for text in sessions for name in vibe_log.session_tool_names(text)] if sessions else
                     None if stream is None else list(vibe_log.tool_names(stream).values()))
            # The relay's numbers: the run's own file once the questions began (retrospect), else the one file.
            asked = await self._fetch(environment, f"{self.control_dir}/{vibe_log.RUN_USAGE_FILE}")
            latest = await self._fetch(environment, f"{self.control_dir}/{vibe_log.USAGE_FILE}")
            run_bill, question_bill = (vibe_log.billed(asked), vibe_log.billed(latest)) if asked else (vibe_log.billed(latest), None)
            tokens = None if stream is None else vibe_log.tokens(stream)
            if tokens is not None:   # Vibe keeps no thinking tokens; OpenRouter's answers carry them
                tokens["reasoning"] = run_bill["reasoning"] if run_bill else None
            record = {"vibe_ended_on_answer": None if stream is None else vibe_log.ended_on_answer(stream),
                      "vibe_after_answer_s": None if stream is None else vibe_log.after_answer_s(stream),
                      "vibe_sessions": None if sessions is None else len(sessions),
                      "tokens": tokens, "openrouter": run_bill, "openrouter_questions": question_bill}
            if self.closed_book:
                record["closed_book_web_tool_calls"] = None if names is None else vibe_log.web_tool_calls(names)
            if self.mcp_servers:
                record["mcp_tool_calls"] = None if names is None else vibe_log.mcp_tool_calls(names)
            self._write_record(record)
        except Exception:
            pass

    def hide_from_agent(self, names) -> list[str]:
        names = list(names)
        if self.LOG_FILENAME in names:
            names.append(vibe_log.STDERR_LOG)
        return super().hide_from_agent(names)

    # ---- the recall questions (retrospection.RetrospectionMixin): each on its own copy of the data folder, so nothing to
    # restore ----

    async def retrospect(self, environment, env=None, cwd=None):
        """The questions, between two readings of the data folder: they work on copies, so the run's own session must
        come out byte for byte as it went in (vibe_data_changed_by_questions: [] when it did). The run's calls keep
        their own numbers, apart from the questions'."""
        await self._root_quietly(environment, vibe_log.set_usage_aside_command(self.control_dir))
        before = vibe_log.digests(await self._quiet(environment, vibe_log.digest_command(), env=env, cwd=cwd))
        try:
            return await super().retrospect(environment, env, cwd)
        finally:
            after = vibe_log.digests(await self._quiet(environment, vibe_log.digest_command(), env=env, cwd=cwd))
            self._write_record({"vibe_data_changed_by_questions": vibe_log.changed(before, after)})

    async def retrospection_session(self, environment):
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return vibe_log.session_id(stream or "")

    async def session_file(self, environment, session_id, env=None, cwd=None):
        try:
            command = vibe_log.find_session(session_id, FILE_MARK)
        except ValueError:
            return None
        return marked(await self._quiet(environment, command, env=env, cwd=cwd), FILE_MARK)

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        logs = self.environment_logs_dir.as_posix()
        stream = f"{logs}/{stream_file(condition)}"
        stderr = f"{logs}/recall-{condition}-stderr.txt"
        if condition in TRANSCRIPT:
            return vibe_log.question_command(stream, stderr, limit, self.config_text(no_tools=True), prompt_path=prompt_path,
                                           no_tools=True)
        no_tools = condition == "context-only"
        return vibe_log.question_command(stream, stderr, limit, self.config_text(no_tools=no_tools, oracle=oracle),
                                       session=session_id, no_tools=no_tools)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        return vibe_log.answer(stream, session_id, fork=condition not in TRANSCRIPT)
