"""DeepSeek models in DeepSeek's own agent, DeepSeek Harness, on an OpenRouter key.

dsh_log.py holds the settings, the commands and the rules that read the harness's output; this class puts them in a
task container, timed by supervisor.py, with the closed-book switch and the five recall questions.

Harbor 0.23.0 has no DeepSeek Harness agent (its main branch does; the settings here follow it). The harness is an npm
package, so it is kept whole with a pinned Node, one build for glibc and one for musl (packages/build_dsh.sh), and the
setup unpacks it to /opt/dsh as root. Nothing is installed from the network.
"""
from __future__ import annotations

import re
from pathlib import Path
import tempfile

from pydantic import Field

from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.options import InstalledAgentOptions

from . import dsh_log
from ..pinned import PinnedMixin
from ..supervised import SupervisionError
from ..retrospection import AGENT_KWARGS, FILE_MARK, TRANSCRIPT, RetrospectionMixin, marked, stream_file

TOKEN_PATH_ENV = "OPENROUTER_KEY_PATH"
BINARY_PATH_ENV = "DSH_PACKAGE_PATH"      # the glibc package; the musl one sits beside it with "-musl" at the end
REQUIRED_ENV = {}
MUSL_PROBE = "ldd --version 2>&1 | grep -qi musl || [ -f /etc/alpine-release ]"


class DshOptions(InstalledAgentOptions):
    reasoning_effort: str | None = Field(default=None)     # goes into the patch (dsh_log.model_rows), not on a flag


class TimedDsh(RetrospectionMixin, PinnedMixin, BaseInstalledAgent):
    """DeepSeek Harness with the model file's model and effort. closed_book=True turns off its web search and fetch;
    retrospection=True asks the five recall questions after a natural run."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV, REQUIRED_ENV
    RUN_MARKER = dsh_log.RUN_MARKER
    LOG_FILENAME = dsh_log.STREAM_LOG
    REPLAY_PROTOCOL = "deepseek-harness"
    options_model = DshOptions

    @staticmethod
    def name() -> str:
        return "deepseek-harness"

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        self.init_questions(closed_book, retrospection)
        super().__init__(*args, **kwargs)
        self._extra_env[dsh_log.KEY_ENV] = self.credential_data.decode().strip()

    def validate_credential(self, data):
        if not re.fullmatch(rb"sk-or-v1-[0-9a-f]{64}", data.strip()):
            raise ValueError("DeepSeek Harness needs one OpenRouter API key")

    def patch(self, **changes) -> str:
        return dsh_log.patch(self.CLI_MODEL, self.EFFORT, **{"closed_book": self.closed_book,
                                                          "servers": self.mcp_servers or (), **changes})

    async def install(self, environment):
        await self.ensure_system_dependencies(environment, ("bash", "coreutils"))
        musl = (await environment.exec(command=MUSL_PROBE, timeout_sec=30)).return_code == 0
        package = self.binary_path.with_name(self.binary_path.name + "-musl") if musl else self.binary_path
        if not package.is_file():
            raise ValueError("the pinned DeepSeek Harness package is missing on this machine")
        root, upload = dsh_log.ROOT, f"{dsh_log.ROOT}/package.tar.gz"
        await self.exec_as_root(environment, command=f"mkdir -p {root}")
        await environment.upload_file(package, upload)
        await self.exec_as_root(environment, command=(
            f"tar -xzf {upload} -C {root} --strip-components=1 && rm -f {upload} && chown -R 0:0 {root} && mkdir -p {root}/bin"))
        files = {**dsh_log.support_files(), Path(dsh_log.RUN_PATCH).name: self.patch().encode()}
        with tempfile.TemporaryDirectory() as temporary:
            for name, data in files.items():
                local = Path(temporary) / "file"
                local.write_bytes(data)
                await environment.upload_file(local, f"{root}/{name}")
        await self.exec_as_root(environment, command=f"chown -R 0:0 {root}/bin {root}/*.mjs {root}/*.yml && "
                                                     f"chmod -R a+rX,go-w {root} && chmod 755 {root}/{dsh_log.CLI}")
        result = await self.exec_as_agent(environment, command=f"{root}/{dsh_log.CLI} --version")
        if result.return_code != 0 or (result.stdout or "").strip().splitlines()[-1:] != [self.CLI_VERSION]:
            raise SupervisionError("the unpacked DeepSeek Harness does not match its pinned version")

    async def run_native(self, instruction, environment, context):
        logs = self.environment_logs_dir.as_posix()
        try:
            await self.exec_as_agent(environment, command=dsh_log.run_command(instruction, logs))
        finally:
            await self._record_run_stream(environment)
            try:
                await self.exec_as_agent(environment, command=dsh_log.save_sessions(logs))
            except Exception:
                pass   # Harbor deletes the task container; preserve the timed outcome.

    async def _record_run_stream(self, environment) -> None:
        """To the run record: whether the run ended on an answer, a closed-book run's web tool calls (none expected),
        and the calls to the task's tool servers (collect.py flags a run with none)."""
        try:
            stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
            record = {"dsh_ended_on_answer": None if stream is None else dsh_log.ended_on_answer(stream)}
            if self.closed_book:
                record["closed_book_web_tool_calls"] = None if stream is None else dsh_log.web_tool_calls(stream)
            if self.mcp_servers:
                record["mcp_tool_calls"] = None if stream is None else dsh_log.mcp_tool_calls(stream)
            self._write_record(record)
        except Exception:
            pass

    def hide_from_agent(self, names) -> list[str]:
        names = list(names)
        if self.LOG_FILENAME in names:
            names.append(dsh_log.STDERR_LOG)
        return super().hide_from_agent(names)

    # ---- the recall questions (retrospection.RetrospectionMixin): each on its own copy of ~/.dsh, so nothing to
    # restore ----

    async def retrospection_session(self, environment):
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return dsh_log.session_id(stream or "")

    async def session_file(self, environment, session_id, env=None, cwd=None):
        try:
            command = dsh_log.unpack_session(session_id, FILE_MARK)
        except ValueError:
            return None
        return marked(await self._quiet(environment, command, env=env, cwd=cwd), FILE_MARK)

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        logs = self.environment_logs_dir.as_posix()
        stream = f"{logs}/{stream_file(condition)}"
        stderr = f"{logs}/recall-{condition}-stderr.txt"
        if condition in TRANSCRIPT:
            return dsh_log.question_command(stream, stderr, limit, self.patch(no_tools=True), prompt_path=prompt_path)
        patch = self.patch(no_tools=condition == "context-only", oracle=oracle)
        return dsh_log.question_command(stream, stderr, limit, patch, session=session_id)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        return dsh_log.answer(stream, session_id, fork=condition not in TRANSCRIPT)
