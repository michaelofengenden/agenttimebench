"""Gemini in Antigravity's CLI (agy) on its own login, timed by supervisor.py, with the closed-book switch and the
five recall questions (antigravity_log.py holds the commands and the rules that read agy's output).

Model, CLI model id, effort and CLI version are class attributes that a model file sets (models.py).

Effort: Harbor 0.23.0 checks reasoning_effort against minimal, low, medium and high (and its own rules per model), but
agy takes more (1.5.30: none, low, medium, high, xhigh, max). Harbor's check is given the class's effort when Harbor
accepts it for the model, else None; agy itself always gets the class's own effort on --effort, in the run and in every
question.
"""
import json
import shlex

from harbor.agents.installed.antigravity_cli import AntigravityCli

from . import antigravity_log
from ..pinned import PinnedMixin
from ..retrospection import AGENT_KWARGS, FILE_MARK, QUESTION, TRANSCRIPT, RetrospectionMixin, marked, stream_file

TOKEN_PATH_ENV = "ANTIGRAVITY_OAUTH_TOKEN_PATH"
BINARY_PATH_ENV = "AGY_BINARY_PATH"
REQUIRED_ENV = {}
AGY = "$HOME/.local/bin/agy"


class TimedAntigravity(RetrospectionMixin, PinnedMixin, AntigravityCli):
    """agy with Gemini on its own login. closed_book=True gives the run an agent file whose tools leave out agy's web
    search (antigravity_log.CLOSED_BOOK_TOOLS, or the model file's flags.closed_book_tools); retrospection=True asks the
    five recall questions after a natural run."""
    MODEL = CLI_MODEL = EFFORT = CLI_VERSION = None     # a model file's class sets all four
    FLAGS, MODEL_FILE = {}, None
    TOKEN_PATH_ENV, BINARY_PATH_ENV = TOKEN_PATH_ENV, BINARY_PATH_ENV
    RUN_MARKER = AGY + " --dangerously-skip-permissions "
    LOG_FILENAME = antigravity_log.STREAM_LOG
    REPLAY_PROTOCOL = "antigravity"   # replay's name for agy transcripts (agy has no terminal protocol)

    @classmethod
    def harbor_effort(cls):
        """The effort Harbor's own option check is given: the class's when Harbor accepts it for this model, else
        None."""
        try:
            AntigravityCli._validate_reasoning_effort(cls.EFFORT, cls.MODEL)
        except ValueError:
            return None
        return cls.EFFORT

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        kwargs = {k: v for k, v in (kwargs or {}).items() if k not in AGENT_KWARGS}
        if kwargs.get("reasoning_effort") == cls.EFFORT:
            kwargs["reasoning_effort"] = cls.harbor_effort()
        return super().parse_options(kwargs, env)

    def __init__(self, *args, closed_book=False, retrospection=False, **kwargs):
        self.init_questions(closed_book, retrospection)
        if kwargs.get("reasoning_effort") != self.EFFORT:
            raise ValueError("this agent requires its pinned model, effort, version and native instruction")
        kwargs["reasoning_effort"] = self.harbor_effort()
        self.EFFORT = kwargs["reasoning_effort"]   # PinnedMixin compares with this while Harbor builds the agent
        try:
            super().__init__(*args, **kwargs)
        finally:
            del self.EFFORT                        # the class's own effort again

    def closed_book_tools(self) -> tuple:
        return antigravity_log.tool_names(self.FLAGS.get("closed_book_tools", antigravity_log.CLOSED_BOOK_TOOLS))

    def flags(self, agent=None) -> str:
        return antigravity_log.agy_flags(self.CLI_MODEL, self.EFFORT, agent)

    def run_command(self, instruction: str) -> str:
        """The run: the class's model and effort, and the closed-book agent when the switch is on."""
        agent = antigravity_log.CLOSED_BOOK_AGENT if self.closed_book else None
        return antigravity_log.run_command(AGY, self.flags(agent), instruction, self.environment_logs_dir.as_posix())

    def settings_text(self) -> str:
        """The settings.json the run starts with (Harbor's, written by _build_settings_command); agy rewrites the file
        at start, so each question writes this text again. agy 1.5.30 also takes --settings for one session; it is not
        used, and no known settings key turns a tool off."""
        return json.dumps(self._build_settings_config(None, register_model=False), indent=2)

    async def install(self, environment):
        await self.ensure_system_dependencies(environment, ("bash", "coreutils"))
        await self.install_binary(environment, "agy", antigravity_log.cli_version)

    async def run_native(self, instruction, environment, context):
        # Harbor's default API-key path cannot select this model.
        # Native login uses only this seed; no API key, ADC opt-in or custom model registration.
        private, cli = antigravity_log.PRIVATE_DIR, f'"$HOME/{antigravity_log.CLI_DIR}"'
        login = antigravity_log.login_files(self.credential_data)    # one file (agy up to 1.5.22) or the bundle's files
        self.login_paths = tuple(login)
        await self.exec_as_agent(environment, command=f"mkdir -p {private} {cli} && chmod 700 {private}")
        for path, content in login.items():
            await self.upload_credential(environment, f"{private}/{path.rsplit('/', 1)[-1]}", content)
        await self.exec_as_agent(environment, command=" && ".join(antigravity_log.link_login(self.login_paths, "$HOME")))
        await self.exec_as_agent(environment, command=self._build_settings_command(register_model=False))
        if self.mcp_servers:
            directory, name = antigravity_log.MCP_CONFIG.rsplit("/", 1)
            await self.exec_as_agent(environment, command=antigravity_log.write_command(
                f"$HOME/{directory}", name, antigravity_log.mcp_config(self.mcp_servers)))
        if self.closed_book:
            await self.exec_as_agent(environment, command=antigravity_log.write_command(
                f"$HOME/{antigravity_log.AGENTS_DIR}", f"{antigravity_log.CLOSED_BOOK_AGENT}.md",
                antigravity_log.closed_book_agent(self.closed_book_tools())))
        try:
            await self.exec_as_agent(environment, command=self.run_command(instruction))
        finally:
            await self._record_run_stream(environment)
            try:
                await self.exec_as_agent(environment, command=self._build_collect_trajectory_command(scoped=False))
            except Exception:
                pass
            try:   # the login, and any question's HOME a stopped question left behind
                links = " ".join(f'"$HOME/{path}"' for path in self.login_paths)
                await self.exec_as_agent(environment, command=f"rm -f {links}; rm -rf {private}")
            except Exception:
                pass  # Harbor deletes the task container; preserve the timed outcome.

    async def _record_run_stream(self, environment) -> None:
        """What the run's own stream shows goes to the run record: whether the run ended on an answer (the supervisor
        has no agy check of its own), for a closed-book run its web tool calls (none expected), and on a task with tool
        servers the calls made to their tools (collect.py flags a run with none)."""
        try:
            stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
            record = {"agy_ended_on_answer": None if stream is None else antigravity_log.ended_on_answer(stream)}
            if self.closed_book:
                record["closed_book_web_tool_calls"] = None if stream is None else antigravity_log.web_tool_calls(stream)
            if self.mcp_servers:
                record["mcp_tool_calls"] = None if stream is None else antigravity_log.mcp_tool_calls(stream)
            self._write_record(record)
        except Exception:
            pass

    def hide_from_agent(self, names) -> list[str]:
        """The run's stderr log leaves /logs/agent with its stream log during the questions."""
        names = list(names)
        if self.LOG_FILENAME in names:
            names.append(antigravity_log.STDERR_LOG)
        return super().hide_from_agent(names)

    # ---- the recall questions (retrospection.RetrospectionMixin) ----

    async def retrospection_session(self, environment):
        """The run's conversation id, from its stream log."""
        stream = await self._fetch(environment, (self.environment_logs_dir / self.LOG_FILENAME).as_posix())
        return antigravity_log.conversation_id(stream or "")

    async def session_file(self, environment, session_id, env=None, cwd=None):
        """The run's transcript_full.jsonl under the run's own HOME (the questions never write there)."""
        try:
            path = antigravity_log.transcript_path(session_id)
        except ValueError:
            return None
        out = await self._quiet(environment, f'f="$HOME/{path}"; [ -s "$f" ] && echo {FILE_MARK}"$f"',
                                env=env, cwd=cwd)
        return marked(out, FILE_MARK)

    # session_save and session_restore keep the mixin's defaults: every question works on its own copy in its own
    # HOME, so the run's conversation never changes and there is nothing to put back.

    def recall_command(self, condition, limit, session_id, prompt_path=None, new_session=None, oracle=None):
        """One question (retrospection.CONDITIONS): native, context-only and oracle continue a copy of the run's
        conversation; replay and scrubbed are a new conversation given the transcript prompt."""
        logs = self.environment_logs_dir.as_posix()
        stream, stderr = f"{logs}/{stream_file(condition)}", f"{logs}/{antigravity_log.stderr_file(condition)}"
        python = (shlex.split(getattr(self, "python_command", "python3")) or ["python3"])[0]
        login = getattr(self, "login_paths", None) or tuple(antigravity_log.login_files(self.credential_data))
        if condition in TRANSCRIPT:
            return antigravity_log.transcript_command(self.CLI_MODEL, self.EFFORT, prompt_path, stream, stderr, limit,
                                            self.settings_text(), python, login=login)
        agent = antigravity_log.CLOSED_BOOK_AGENT if self.closed_book else None
        return antigravity_log.fork_command(self.CLI_MODEL, self.EFFORT, agent, session_id, stream, stderr, limit,
                                  self.settings_text(), python, oracle=oracle, no_tools=condition == "context-only",
                                  login=login)

    def retrospection_command(self, limit, session_id):
        """The native question: the one the score uses."""
        return self.recall_command("native", limit, session_id)

    def recall_answer(self, condition, stream, session_id=None, details=None):
        """A copy's answer must come from the run's own conversation id (agy continued the copy); a transcript
        question's from a new one."""
        return antigravity_log.answer(stream, session_id, fork=condition not in TRANSCRIPT)

    def prompt_cut(self, stream):
        return antigravity_log.prompt_cut(stream, QUESTION)

    def _use_adc_auth(self):
        return False

    def _find_api_key(self):
        return None
