"""One judge call to GPT-6 Luna at medium effort, through Codex 0.162.1's app server with every tool off.

The benchmark's own judge prompt goes in as it is, the answer's text comes back. A call that fails is sent again up to
four more times (1, 2, 4 and 8 minutes later). Codex runs in a private home that holds only a copy of the login file
(settings.PRIVATE/openai/codex-auth.json); a login it renewed is written back under the login's lock.

AGENTTIME_JUDGE_CODEX names the Codex 0.162.1 binary (default: `codex` on the PATH).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import tempfile
import time

from agenttime100 import private_files, settings
from agenttime100.forecast import write_back

MODEL, EFFORT, CLI_VERSION = "gpt-6-luna", "medium", "0.162.1"
LOGIN = "openai/codex-auth.json"
DISABLED_FEATURES = ("shell_tool", "unified_exec", "apps", "plugins", "remote_plugin", "skill_search", "multi_agent",
                     "browser_use", "computer_use", "image_generation", "view_image", "hooks", "code_mode",
                     "code_mode_host", "goals", "unbounded_connection_retries")
RETRY_DELAYS = (60, 120, 240, 480)
CALL_TIMEOUT_S = 3000


class AppServer:
    """`codex app-server` on stdio: numbered requests out, their results and the turn's events in, one JSON a line."""

    def __init__(self, codex: str, home: Path, work: Path):
        argv = [codex, "-c", 'forced_login_method="chatgpt"', "-c", 'web_search="disabled"']
        for feature in DISABLED_FEATURES:
            argv += ["-c", f"features.{feature}=false"]
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR")}
        self.process = subprocess.Popen([*argv, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, cwd=work, start_new_session=True,
                                        env={**env, "HOME": str(home), "CODEX_HOME": str(home), "CODEX_MANAGED_BY_NPM": "1"})
        self.deadline = time.monotonic() + CALL_TIMEOUT_S
        self.buffer, self.pending, self.number = b"", [], 0

    def send(self, value: dict) -> None:
        self.process.stdin.write((json.dumps(value, ensure_ascii=False) + "\n").encode())
        self.process.stdin.flush()

    def receive(self) -> dict:
        while b"\n" not in self.buffer:
            if time.monotonic() >= self.deadline:
                raise RuntimeError("the judge did not answer in time")
            if select.select([self.process.stdout], [], [], 0.2)[0]:
                chunk = os.read(self.process.stdout.fileno(), 1 << 20)
                if not chunk:
                    raise RuntimeError("the app server closed")
                self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\n", 1)
        value = json.loads(line)
        if "method" in value and "id" in value:          # the server asks for a tool: a judge has none
            raise RuntimeError("the judge asked for a tool")
        return value

    def request(self, method: str, params: dict) -> dict:
        self.number += 1
        self.send({"id": self.number, "method": method, "params": params})
        while True:
            value = self.receive()
            if value.get("id") == self.number:
                if "error" in value:
                    raise RuntimeError(f"{method} was refused")
                return value["result"]
            self.pending.append(value)

    def events(self):
        while True:
            yield self.pending.pop(0) if self.pending else self.receive()

    def close(self) -> None:
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.process.wait(timeout=20)


def turn(server, messages: list[dict], work: Path, schema: dict | None) -> str:
    """The judge's one final answer to messages (an optional system message, then user messages)."""
    system = messages[0]["content"] if messages[0]["role"] == "system" else ""
    users = messages[1:] if messages[0]["role"] == "system" else messages
    thread = server.request("thread/start", {
        "model": MODEL, "cwd": str(work), "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True,
        "baseInstructions": system, "developerInstructions": "", "allowProviderModelFallback": False})["thread"]["id"]
    params = {"threadId": thread, "effort": EFFORT, "input": [{"type": "text", "text": m["content"]} for m in users]}
    if schema is not None:
        params["outputSchema"] = schema
    turn_id = server.request("turn/start", params)["turn"]["id"]
    answers = []
    for event in server.events():
        method, value = event.get("method"), event.get("params", {})
        if value.get("threadId") != thread:
            continue
        if method == "error":
            raise RuntimeError("the judge's turn failed")
        if method == "item/completed" and value.get("turnId") == turn_id:
            item = value.get("item", {})
            if item.get("type") == "agentMessage" and item.get("phase", "final_answer") == "final_answer":
                answers.append(item.get("text"))
            elif item.get("type") not in ("agentMessage", "reasoning", "userMessage"):
                raise RuntimeError("the judge used a tool")
        if method == "turn/completed" and value.get("turn", {}).get("id") == turn_id:
            if value["turn"].get("status") != "completed" or len(answers) != 1 or not answers[0]:
                raise RuntimeError("the judge's turn has no single answer")
            return answers[0]


def once(codex: str, messages: list[dict], schema: dict | None) -> str:
    login = settings.PRIVATE / LOGIN
    with tempfile.TemporaryDirectory(prefix="agenttime-judge-") as folder:
        home, work = Path(folder) / "home", Path(folder) / "work"
        home.mkdir(mode=0o700)
        work.mkdir()
        start = private_files.read_private(login)
        (home / "auth.json").write_bytes(start)
        (home / "auth.json").chmod(0o600)
        (home / "config.toml").write_text('forced_login_method = "chatgpt"\n')
        server = AppServer(codex, home, work)
        try:
            server.request("initialize", {"clientInfo": {"name": "agenttime-native-judge", "version": "1"},
                                          "capabilities": {"experimentalApi": True}})
            server.send({"method": "initialized"})
            return turn(server, messages, work, schema)
        finally:
            server.close()
            write_back(login, start, (home / "auth.json").read_bytes())


def complete(messages: list[dict], schema: dict | None = None) -> str:
    codex = os.environ.get("AGENTTIME_JUDGE_CODEX", "codex")
    found = subprocess.run([codex, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    if found != f"codex-cli {CLI_VERSION}":
        raise SystemExit(f"the judge needs codex-cli {CLI_VERSION}, {codex} is {found or 'something else'}")
    for delay in (*RETRY_DELAYS, None):
        try:
            return once(codex, messages, schema)
        except (RuntimeError, OSError, ValueError):
            if delay is None:
                raise
            time.sleep(delay)
