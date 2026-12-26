"""Runs an installed CLI under supervisor.py, for every harness class.

The timer's records stay out of the agent's reach. /logs/agent is a bind mount of the trial's agent folder, so anything
written there is readable inside the container while the agent runs and while it answers the retrospection question. So:
- the run record (agenttime-run.json, with the silent cut in backstop_sec) is kept in agent-held/ beside the agent
  folder, outside the mount, and moved into the agent folder only when run() ends (publish_held);
- the supervisor writes its receipt (which also holds backstop_sec, then the elapsed time) into a fresh folder of
  the control folder, never in /logs/agent; the control folder is made traverse-only (0711) and the receipt's
  folder write-and-traverse only (0733), so an unprivileged agent cannot list either. The receipt is downloaded and
  removed from the container as soon as the supervisor returns, and written to the agent folder only at the end;
- the supervisor's settings file (config.json, mode 444: backstop_sec and the receipt's path) is removed as soon as
  the supervisor has read it: a root command waits for the supervisor's first receipt (written after it read its
  settings and before it starts the agent) and then deletes it.
An agent that runs as root can still search the whole disk; collect.py flags a run whose tool calls name these
files. The agent's own session store (the CLI's transcript, needed for its resume) keeps its own timestamps.
"""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shlex
import shutil
import tempfile
import time
import uuid
from harbor.agents.installed.base import NonZeroAgentExitCodeError
from . import settings, supervisor
from .rules import agent_ended_before_cut

CONTROL_ROOT = "/opt/agenttime-duration-smoke"
GRADED_FLAGS = ("native_process_failure", "native_terminal_invalid")
RECORD_FILE, RECEIPT_FILE, SETTINGS_FILE = "agenttime-run.json", "duration-receipt.json", "config.json"
HELD_SUFFIX = "-held"                  # the trial's agent-held/ folder, beside agent/ and outside the container's mount
SETTINGS_REMOVED = "agenttime-settings-removed"
SETTINGS_WAIT_STEPS = 600              # 0.1 s each: wait up to a minute for the supervisor's first receipt
CUT_WINDOW_MS = 30_000                 # a cut's timer reading lies within this of the cut (cleanup: 2 x 5 s grace)


def forget_settings_command(receipt_path: str, settings_path: str, steps: int = SETTINGS_WAIT_STEPS) -> str:
    """A root shell line: wait until the supervisor's first receipt exists (it is written after the supervisor read
    its settings and before it starts the agent), then delete the settings file. Never deletes it earlier."""
    receipt, settings = shlex.quote(receipt_path), shlex.quote(settings_path)
    return (f'i=0; while [ ! -s {receipt} ] && [ "$i" -lt {int(steps)} ]; do sleep 0.1 2>/dev/null || sleep 1; '
            f"i=$((i+1)); done; if [ -s {receipt} ]; then rm -f {settings} && echo {SETTINGS_REMOVED}; fi")
_PYTHON_CHECK = shlex.quote("import sys, os; sys.exit(0 if sys.version_info >= (3, 9) and hasattr(os, 'waitstatus_to_exitcode') else 1)")
_PYTHON_PROBE = "python3 -c " + _PYTHON_CHECK
# Some images have no Python 3.9+ and no package network. The supervisor then runs on a pinned python-build-standalone
# 3.12.7 unpacked into the root-owned control folder; the task's own environment is untouched.
STANDALONE_PYTHON = {
    "glibc": settings.PACKAGES / "cpython-3.12.7+20241016-x86_64-unknown-linux-gnu-install_only.tar.gz",
    "musl": settings.PACKAGES / "cpython-3.12.7+20241016-x86_64-unknown-linux-musl-install_only.tar.gz"}
# Some images have no CA bundle either. Harbor's native installers bring one; the pinned installs skip them, so add only
# the bundle.
_CA_PROBE = "[ -s /etc/ssl/certs/ca-certificates.crt ] || [ -s /etc/pki/tls/certs/ca-bundle.crt ] || [ -s /etc/ssl/cert.pem ]"

def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

class BackstopReached(NonZeroAgentExitCodeError):
    """The silent cut; Harbor still grades."""

class NativeEndFlagged(NonZeroAgentExitCodeError):
    """Native failure; Harbor still grades."""

class SupervisionError(RuntimeError):
    """Failure outside the measured native execution."""

class SupervisedMixin:
    PROCESS_POLICY = supervisor.QUIESCENCE
    TERMINAL_PROTOCOL = None
    LOG_FILENAME = "claude-code.txt"

    def init_supervision(self, backstop_sec, process_policy=None):
        import math
        self.backstop_sec = float(backstop_sec)
        self.process_policy = process_policy or self.PROCESS_POLICY
        if not math.isfinite(self.backstop_sec) or self.backstop_sec <= 0 or self.process_policy not in (supervisor.STRICT, supervisor.QUIESCENCE):
            raise ValueError("invalid backstop_sec or process_policy")
        self.control_dir = f"{CONTROL_ROOT}/{uuid.uuid4().hex}"
        self.expected_session_id = str(uuid.uuid4())
        self.receipt = None
        self._intercepted = False

    def terminal_config(self):
        return {"terminal_protocol": self.TERMINAL_PROTOCOL} if self.TERMINAL_PROTOCOL else {}

    def native_command(self, command):
        return command

    def resume_command(self, native):
        """The command that goes on in the same session after a usage limit, or None: the run then ends there."""
        return None

    # ---- the run record, held outside /logs/agent until run() ends ----

    def held_dir(self) -> Path:
        return self.logs_dir.parent / f"{self.logs_dir.name}{HELD_SUFFIX}"

    def _record_path(self) -> Path:
        return (self.logs_dir if getattr(self, "_published", False) else self.held_dir()) / RECORD_FILE

    def read_record(self) -> dict:
        for path in (self._record_path(), self.logs_dir / RECORD_FILE):
            try:
                if path.exists():
                    return json.loads(path.read_text())
            except ValueError:
                continue
        return {}

    def _write_record(self, record: dict) -> None:
        """Merge record into the run record (callers pass the fields they set; nothing is ever dropped)."""
        path = self._record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**self.read_record(), **record}, indent=2, sort_keys=True) + "\n")

    def hide_from_agent(self, names) -> list[str]:
        """Move these files out of the agent folder (and so out of /logs/agent) into the held folder; the moved names."""
        moved = []
        for name in names:
            source = self.logs_dir / name
            if source.is_file():
                self.held_dir().mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(self.held_dir() / name))
                moved.append(name)
        return moved

    def show_to_agent(self, names) -> None:
        for name in names:
            held = self.held_dir() / name
            if held.is_file():
                shutil.move(str(held), str(self.logs_dir / name))

    def publish_held(self) -> bool:
        """At the end of run(): write the receipt downloaded from the control folder, then move everything held into
        the agent folder. Never raises; a record left in agent-held/ is still read by collect.py."""
        if getattr(self, "_published", False):
            return True
        held = self.held_dir()
        try:
            if getattr(self, "receipt", None) is not None:
                held.mkdir(parents=True, exist_ok=True)
                (held / RECEIPT_FILE).write_text(json.dumps(self.receipt, sort_keys=True) + "\n")
            if held.is_dir():
                self.logs_dir.mkdir(parents=True, exist_ok=True)
                for path in sorted(held.iterdir()):
                    shutil.move(str(path), str(self.logs_dir / path.name))
                held.rmdir()
        except Exception:
            return False
        self._published = True
        return True

    async def setup(self, environment) -> None:
        self.python_command = "python3"
        if (await environment.exec(command=_PYTHON_PROBE, timeout_sec=30)).return_code != 0:
            try:
                await self.ensure_system_dependencies(environment, ("python3",))
            except Exception:
                pass  # no package network; the standalone build below
            if (await environment.exec(command=_PYTHON_PROBE, timeout_sec=30)).return_code != 0:
                await self._install_standalone_python(environment)
        if (await environment.exec(command=_CA_PROBE, timeout_sec=30)).return_code != 0:
            try:
                await self.ensure_system_dependencies(environment, ("ca_certificates",))
            except Exception:
                pass  # no package network; the agent's own TLS error then shows in its run
        await super().setup(environment)

    async def _install_standalone_python(self, environment) -> None:
        musl = (await environment.exec(command="ldd --version 2>&1 | grep -qi musl || [ -f /etc/alpine-release ]", timeout_sec=30)).return_code == 0
        local = Path(STANDALONE_PYTHON["musl" if musl else "glibc"])
        if not local.is_file():
            raise SupervisionError("the supervisor needs python3 3.9 or newer")
        directory = shlex.quote(self.control_dir)
        await super().exec_as_root(environment, command=f"mkdir -p {directory} && chmod 755 {directory}")
        await environment.upload_file(local, f"{self.control_dir}/python.tar.gz")
        await super().exec_as_root(environment, command=f"cd {directory} && tar -xzf python.tar.gz && rm -f python.tar.gz && chmod -R a+rX python")
        python = shlex.quote(f"{self.control_dir}/python/bin/python3")
        if (await environment.exec(command=f"{python} -c {_PYTHON_CHECK}", timeout_sec=30)).return_code != 0:
            raise SupervisionError("the supervisor needs python3 3.9 or newer")
        self.python_command = python

    async def _image_user(self, environment):
        """The user agent commands really run as when the task declares none (its image's USER)."""
        try:
            probe = await environment.exec(command="id -un", timeout_sec=30)
        except Exception:
            return None
        name = (probe.stdout or "").strip() if probe.return_code == 0 else ""
        return name or None

    async def run(self, instruction, environment, context) -> None:
        # With no declared agent user, Harbor runs agent commands as the image's USER but hands
        # root-uploaded credential files to default_user only. Name that user for the agent phase, as a declared
        # agent user would be, so the CLI can read its login; Harbor's own scope restores it afterwards.
        try:
            user = environment.default_user if environment.default_user is not None else await self._image_user(environment)
            with environment.with_default_user(user):
                await self._run_supervised(instruction, environment, context)
        finally:
            self.publish_held()   # the agent is done (run and question): its records may now appear in /logs/agent

    async def _run_supervised(self, instruction, environment, context) -> None:
        try:
            if hasattr(self, "run_native"):
                await self.run_native(instruction, environment, context)
            else:
                await super().run(instruction, environment, context)
        except (BackstopReached, NativeEndFlagged, SupervisionError):
            raise
        except asyncio.CancelledError as exc:  # Harbor's outer timeout
            raise SupervisionError("the supervised run was interrupted") from exc
        except Exception:  # Harbor grades NonZeroAgentExitCodeError, so wrap everything else
            raise SupervisionError("the run failed outside the supervised command") from None
        if not self._intercepted:
            raise SupervisionError("the native command was never run")

    async def install_files(self, environment, files: dict[str, bytes], mode: str) -> None:
        """Upload files into control_dir, owned by root and read-only to the agent."""
        directory = shlex.quote(self.control_dir)
        await super().exec_as_root(environment, command=f"mkdir -p {directory} && chmod 755 {directory}")
        with tempfile.TemporaryDirectory() as temporary:
            for name, data in files.items():
                local = Path(temporary) / name
                local.write_bytes(data)
                await environment.upload_file(local, f"{self.control_dir}/{name}")
        targets = " ".join(shlex.quote(f"{self.control_dir}/{name}") for name in files)
        await super().exec_as_root(environment, command=f"chown root:root {targets} && chmod {mode} {targets}")

    async def _root_quietly(self, environment, command: str, mark: str | None = None, timeout_sec: int = 120) -> bool:
        """A root command that must never stop the run: True when it succeeded (and printed mark, if one is given)."""
        try:
            result = await super().exec_as_root(environment, command=command, timeout_sec=timeout_sec)
        except Exception:
            return False
        return mark is None or mark in (getattr(result, "stdout", None) or "")

    async def exec_as_agent(self, environment, command: str, env=None, cwd=None, timeout_sec=None):
        if self.RUN_MARKER not in command:
            return await super().exec_as_agent(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)
        if self._intercepted:
            raise SupervisionError("the native command was invoked twice")
        self._intercepted = True
        native = self.native_command(command)
        # The receipt goes to a fresh folder of the control folder, never /logs/agent.
        receipt_dir = f"{self.control_dir}/{uuid.uuid4().hex}"
        receipt_path = f"{receipt_dir}/{RECEIPT_FILE}"
        settings_path = f"{self.control_dir}/{SETTINGS_FILE}"
        config = {"command": native, "backstop_sec": self.backstop_sec, "cleanup_grace_sec": 5.0,
                  "process_policy": self.process_policy, "receipt_path": receipt_path,
                  **self.terminal_config(),
                  **({"resume_command": resume} if (resume := self.resume_command(native)) else {}),
                  "log_path": f"{self.environment_logs_dir.as_posix()}/{self.LOG_FILENAME}",
                  "expected_session_id": self.expected_session_id, "expected_model": getattr(self, "CLI_MODEL", self.MODEL)}
        record = {
            "model": self.MODEL, "effort": self.EFFORT, "cli_version": self.CLI_VERSION, "session_id": self.expected_session_id,
            "backstop_sec": self.backstop_sec, "process_policy": self.process_policy,
            "native_command_sha256": hashlib.sha256(native.encode()).hexdigest(),
            "supervisor_sha256": hashlib.sha256(Path(supervisor.__file__).read_bytes()).hexdigest(),
        }
        self._write_record(record)
        await self.install_files(environment, {"supervisor.py": Path(supervisor.__file__).read_bytes()}, "555")
        await self.install_files(environment, {SETTINGS_FILE: json.dumps(config).encode()}, "444")
        # Traverse-only control folder, write-and-traverse-only receipt folder (root-owned): not listable by the agent.
        directory, receipts = shlex.quote(self.control_dir), shlex.quote(receipt_dir)
        await super().exec_as_root(environment, command=f"mkdir -m 0733 {receipts} && chmod 0711 {directory}")
        # Host wall clock around the supervised exec (the receipt's own clock is monotonic).
        record["supervisor_exec_started_utc"] = _utc_now()
        self._write_record(record)
        run = asyncio.ensure_future(super().exec_as_agent(
            environment, f"{getattr(self, 'python_command', 'python3')} {self.control_dir}/supervisor.py {settings_path}",
            env=env, cwd=cwd, timeout_sec=None))
        try:
            # While the supervisor runs: delete its settings file once it has read it (it never reads it again).
            record["settings_file_removed"] = await self._root_quietly(
                environment, forget_settings_command(receipt_path, settings_path), mark=SETTINGS_REMOVED)
            try:
                result = await run
            except NonZeroAgentExitCodeError:
                result = None  # the receipt says what happened
        finally:
            if not run.done():
                run.cancel()
        self.supervisor_returned = time.monotonic()   # host clock: the retrospection delay counts from here at worst
        record["supervisor_exec_returned_utc"] = _utc_now()
        self._write_record(record)
        with tempfile.TemporaryDirectory() as temporary:
            local = Path(temporary) / "receipt.json"
            await environment.download_file(receipt_path, local)
            self.receipt = json.loads(local.read_text())
        # Out of the container before any question; written to the agent folder only when run() ends.
        record["receipt_removed"] = await self._root_quietly(environment, f"rm -rf {receipts}")
        record["receipt"] = {k: self.receipt.get(k) for k in (
            "elapsed_ms", "error_code", "timed_out", "natural_quiescence", "root_exit_code",
            "descendant_failure", "cleanup_complete", "pauses")}
        self._write_record(record)
        error, elapsed_ms = self.receipt["error_code"], self.receipt["elapsed_ms"]
        backstop_ms = self.backstop_sec * 1000
        if self.receipt["timed_out"]:
            if agent_ended_before_cut(self.receipt):
                # The agent's own process ended before the cut and only programs it left running held
                # the timer. That is the agent's own end, judged as the supervisor judges a natural end (a non-zero
                # exit is flagged, still graded); the run is graded and the question is still asked, even when the
                # leftovers could not be cleaned up (no elapsed time: the run's time is the agent's own exit).
                # Harbor's Claude Code and Codex runs ignore the command's result, so None is safe to return.
                if self.receipt.get("root_exit_code") != 0:
                    raise NativeEndFlagged("native_process_failure (the agent exited before its cut; programs it "
                                           "left running held the timer)")
                return result
            # The agent was alive at the cut. A cut is graded, also when the cleanup after it left no elapsed time.
            if elapsed_ms is None or backstop_ms <= elapsed_ms <= backstop_ms + CUT_WINDOW_MS:
                raise BackstopReached(f"silent cut at {self.backstop_sec:g} s reached")
        if error in GRADED_FLAGS and self.receipt["natural_quiescence"] and self.receipt["cleanup_complete"]:
            raise NativeEndFlagged(error)
        if error is not None:
            raise SupervisionError(error)
        if result is None or elapsed_ms is None:
            raise SupervisionError("the supervisor exited without a final receipt")
        return result
