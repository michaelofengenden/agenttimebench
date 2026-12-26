"""What the harness classes other than Claude Code's share: the pinned CLI from the packages folder, the login file read
when the agent object is made (never in job.json, its values hidden from the trial's outputs), and the shared timing.
"""
from __future__ import annotations
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import shlex
import tempfile
from harbor.agents.installed.base import BaseInstalledAgent
from . import private_files as private
from .supervised import SupervisedMixin, SupervisionError

OWN_KWARGS = {"backstop_sec", "process_policy"}


@contextmanager
def login_lock(credential_path):
    """One lock per login: runs that share a login take it around the credential writeback. A lock file beside the
    login file; never unlinked, so waiters and later runs lock the same inode."""
    path = Path(credential_path)
    fd = os.open(path.with_name(f".{path.name}.agenttime-lock"), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _refreshed_at(document: str):
    """The login's own refresh time (Codex auth.json last_refresh), or None when absent or unreadable."""
    try:
        value = json.loads(document).get("last_refresh")
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except (ValueError, AttributeError, TypeError):
        return None


def writeback_decision(start: str, current: str, updated: str) -> str:
    """What to do with a run's refreshed login, given the login file as the run started (start), as it is now
    (current, read under the login's lock) and as the run left it (updated): "write", "same" or "keep".
    Another run may have written a newer login meanwhile; an older refresh never replaces it. When the times cannot
    be compared, the run's own refresh is written."""
    if current == updated:
        return "same"
    if current == start:
        return "write"
    ours, theirs = _refreshed_at(updated), _refreshed_at(current)
    if ours is not None and theirs is not None and ours <= theirs:
        return "keep"
    return "write"

class PinnedMixin(SupervisedMixin):
    REQUIRED_ENV = {}
    BINARY_PATH_ENV = None
    SYSTEM_PACKAGES = {**BaseInstalledAgent.SYSTEM_PACKAGES, "python3": replace(
        BaseInstalledAgent.SYSTEM_PACKAGES["python3"], always_install=True)}

    async def ensure_system_dependencies(self, environment, dependencies):
        """Install only the missing packages. Harbor installs every listed package when any one is missing, and
        Debian's npm conflicts with the NodeSource nodejs some task images carry."""
        missing = []
        for dependency in dependencies:
            spec = self.SYSTEM_PACKAGES[dependency]
            if not spec.always_install and spec.commands:
                check = " && ".join(f"command -v {shlex.quote(c)} >/dev/null 2>&1" for c in spec.commands)
                if (await environment.exec(command=check, user="root")).return_code == 0:
                    continue
            missing.append(dependency)
        if missing:
            await super().ensure_system_dependencies(environment, tuple(missing))

    @classmethod
    def parse_options(cls, kwargs=None, env=None):
        return super().parse_options({k: v for k, v in (kwargs or {}).items() if k not in OWN_KWARGS}, env)

    @classmethod
    def preflight(cls, kwargs=None, env=None):
        env = dict(env or {})
        path = env.pop(cls.TOKEN_PATH_ENV, "")
        if not path:
            raise ValueError(f"{cls.TOKEN_PATH_ENV} must name a private login file")
        private.check_private(Path(path))
        if cls.BINARY_PATH_ENV and not Path(env.get(cls.BINARY_PATH_ENV, "")).is_file():
            raise ValueError(f"{cls.BINARY_PATH_ENV} must name the pinned Linux executable")
        super().preflight(kwargs=kwargs, env=env)

    def __init__(self, *args, backstop_sec, process_policy=None, **kwargs):
        if (kwargs.get("model_name") != self.MODEL or kwargs.get("version") != self.CLI_VERSION
                or kwargs.get("reasoning_effort") != self.EFFORT or kwargs.get("config") is not None
                or kwargs.get("prompt_template_path") is not None or kwargs.get("load_trajectory") is not None):
            raise ValueError("this agent requires its pinned model, effort, version and native instruction")
        extra = dict(kwargs.get("extra_env") or {})
        path = extra.pop(self.TOKEN_PATH_ENV, "")
        allowed = set(self.REQUIRED_ENV) | ({self.BINARY_PATH_ENV} if self.BINARY_PATH_ENV else set())
        if not path or set(extra) - allowed or any(extra.get(k) != v for k, v in self.REQUIRED_ENV.items()):
            raise ValueError("this agent takes a login file's path only")
        self.credential_path = Path(path)
        self.credential_data = private.read_private(self.credential_path)
        self.validate_credential(self.credential_data)
        self._secrets = private.secret_values(self.credential_data)
        self.binary_path = Path(extra.pop(self.BINARY_PATH_ENV)) if self.BINARY_PATH_ENV else None
        kwargs["extra_env"] = extra
        super().__init__(*args, **kwargs)
        self.init_supervision(backstop_sec, process_policy)

    def _env_sources(self):
        # The agent must not pick up an API key or base URL from the host's environment.
        return (self._extra_env,)

    def validate_credential(self, data):
        if not data.strip():
            raise ValueError("empty private credential")

    @property
    def extra_env(self):
        # Harbor reads this for both environment overlays and final secret scrubbing.
        # Values never enter job.json. Register refreshed values before cleanup too.
        return {**super().extra_env, **{f"AGENTTIME_SECRET_{n}": value
                for n, value in enumerate(sorted(self._secrets))}}

    async def upload_credential(self, environment, remote, data=None):
        """data: one file of a login stored as several (Antigravity's bundle); default the whole credential."""
        with tempfile.TemporaryDirectory() as temporary:
            local = Path(temporary) / "private-seed"
            local.write_bytes(self.credential_data if data is None else data)
            local.chmod(0o600)
            await environment.upload_file(local, remote)
        owner = shlex.quote(str(environment.default_user or "root"))
        await self.exec_as_root(environment, command=f"chown {owner} {shlex.quote(remote)} && chmod 600 {shlex.quote(remote)}")

    async def install_binary(self, environment, target, parser):
        if self.binary_path is None or not self.binary_path.is_file():
            raise ValueError("the pinned Linux binary is missing on this machine")
        await self.exec_as_agent(environment, command='mkdir -p "$HOME/.local/bin"')
        # exec expansion resolves HOME without returning its value in output.
        remote = f"{self.control_dir}/cli"
        await self.exec_as_root(environment, command=f"mkdir -p {shlex.quote(self.control_dir)} && chmod 755 {shlex.quote(self.control_dir)}")
        await environment.upload_file(self.binary_path, remote)
        await self.exec_as_root(environment, command=f"chmod 555 {shlex.quote(remote)}")
        result = await self.exec_as_agent(environment, command=f"{shlex.quote(remote)} --version", env={"MUSE_NO_AUTO_UPDATE": "1"})
        if result.return_code != 0 or parser(result.stdout or "") != self.CLI_VERSION:
            raise SupervisionError("uploaded CLI does not match its pinned version")
        await self.exec_as_agent(environment, command=f'ln -sf {shlex.quote(remote)} "$HOME/.local/bin/{target}"')

    async def refresh_credential(self, environment, remote):
        """Called while the native home still exists, including backstop/error paths.

        Never raises: the outcome goes to agenttime-run.json (and the ledger's flags), so a
        writeback problem can never stop Harbor from grading the run.
        """
        seed, step = f"{self.control_dir}/refreshed-seed", "copy"
        try:
            # Harbor's compose cp copies a symlink as a symlink (an unrefreshed Codex home); cat follows it.
            await self.exec_as_root(environment, command=f"umask 077 && cat {shlex.quote(remote)} > {shlex.quote(seed)}")
            step = "download"
            try:
                with tempfile.TemporaryDirectory(dir=self.credential_path.parent) as temporary:
                    local = Path(temporary) / "refreshed-seed"
                    await environment.download_file(seed, local)
                    local.chmod(0o600)
                    updated = private.read_private(local)
            finally:
                await self.exec_as_root(environment, command=f"rm -f {shlex.quote(seed)}")
            # A truncated or malformed refresh must never replace the valid original.
            step = "refreshed credential is invalid"
            document = json.loads(updated)
            if not isinstance(document, dict) or not document:
                raise ValueError
            self.validate_credential(updated)
            self._secrets.update(private.secret_values(updated))
            status = "unchanged"
            if updated != self.credential_data:
                step = "writeback"
                with login_lock(self.credential_path):     # the other runs on this login wait here
                    decision = writeback_decision(self.credential_data, private.read_private(self.credential_path),
                                                  updated)
                    if decision == "write":
                        private.replace_private(self.credential_path, updated)
                        status = "refreshed"
                    elif decision == "same":
                        status = "unchanged (another run on this login wrote the same login)"
                    else:
                        status = "kept: another run on this login wrote a newer login"
                self.credential_data = updated
        except Exception:
            status = f"failed: {step}"
        self.credential_writeback = status
        self._write_record({"credential_writeback": status})   # merged into the held run record (supervised.py)
