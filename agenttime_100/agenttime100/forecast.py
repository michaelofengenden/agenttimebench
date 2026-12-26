"""The sealed forecast step: one guess per task, before the model has run it, through the model's own CLI.

    python -m agenttime100.forecast MODEL --out DIR [--tasks FILE] [--workers 4] [--runs RUNS_DIR] [--dry-run]
                                    [--cli PATH]

MODEL is a model file's name (models/MODEL.json).

1. Requests. One request per task (default: every task in the manifest; --tasks FILE takes one id per line, '#'
   comments allowed), built from the task folder alone, so every model gets the same text for a task. Each is
   written to DIR/requests/<task>.txt before anything is asked. A request file that is already there and differs
   from the one built now stops the step: every attempt on a task must have seen the same text.
2. Sealed. With --runs, a task that already has a run folder of this model in RUNS_DIR is refused: the guess must come
   before the model has run the task.
3. Asking. One CLI call per forecast, in a throwaway home and an empty working folder under DIR/.homes/ (removed
   after the call), with the model and effort from the model file and no tools (Claude Code --tools "", Codex with its
   tools switched off in a fresh config.toml plus the model file's flags.no_tools, agy with no tool permission, Muse with
   an empty tool set, MiniMax Code with no tool in its settings, Mistral Vibe with none in its requests), one request,
   no retries inside the CLI. Only one step uses DIR at a time. A counted forecast is never asked again. A task whose
   answer does not count gets one more attempt, then is listed as missing. An answer that says the account has reached a
   usage limit or has no money left is not a failure: it is not counted, and the step stops until it is run again.
   --dry-run writes the requests, prints the commands, and runs nothing.
4. Files. DIR/results.jsonl: every attempt (task, attempt, start and end UTC, exit code, minutes or the reason it did not
   count, the raw answer's file under DIR/raw/). DIR/forecasts.json: {MODEL: {task: minutes}}, the input of
   `collect.py --forecasts`. DIR/seal.json: sha256 of forecasts.json, UTC time, counts, the request files' hashes,
   model, effort and CLI version. Running the step again only asks what is still missing and rewrites the seal.

What a request holds, beside the fixed text (TEMPLATE):
- the title is the task id and its benchmark;
- the execution setup describes the task's container from task.toml (CPU, RAM, disk, GPU, the agent's network, MCP
  servers) and the closed-book flag from the manifest;
- the materials are the files in environment/ that the instruction names: text files up to MATERIAL_MAX_BYTES each
  (MATERIALS_MAX_BYTES in all) in full, every other one by name and size only. No image is sent.

The answer that counts: the CLI exits 0, its stream ends in one successful final event, the turn made no tool call, and
the reply is exactly `minutes = N` (strict) or holds exactly one `minutes =` assignment, on a line of its own that reads
`minutes = N`. N is above 0.

Logins. The Claude Code and agy logins are read-only tokens: copied in, never written back. A Codex login renews itself
while in use and a renewed copy voids every older copy, so it is copied into the throwaway home and, after the call, a
renewed auth.json is written back under the login's own lock with pinned.writeback_decision, as the agent classes do. A
home that a killed step left behind is handled the same way when the step starts again. No login value is printed or kept
in DIR (raw output is scrubbed of login values before it is written).

The CLI is the pinned one in the packages folder (packages/README.md), checked against the model file's hex sha256 or
sha512 (the sha512 of a download is skipped when cli.extract took one file out of it). A package that has to be unpacked
goes to unpacked/ beside it. --cli PATH uses that file instead.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib

from . import modelfile, private_files as private, settings, tasks as task_list
from .collect import NO_CREDIT          # an account with no money left: not counted, try later
from .harnesses import antigravity_log, dsh_log, mcode_log, muse_log, vibe_log

HARNESS_FILES = Path(__file__).resolve().parent / "harnesses"
# The prompt every forecast is asked with, and the fixed paragraph that opens its execution setup.
TEMPLATE = """Estimate the real elapsed time you would spend on the complete assignment
below in a fresh natural run with the specified execution setup. The run
has no requested work duration or experiment-imposed time limit.

Measure from receiving the complete assignment until your natural run
ends under the stated completion rule. Include time spent using tools and
waiting for work while the attempt is active. Concurrent work counts once
as elapsed time. Exclude controller-side provisioning, queueing, authentication,
external grading and cleanup. Include setup, dependency installation and
data or model downloads performed as part of your assignment. A simulation's calendar horizon is part of
the assignment, not the elapsed time requested here.

Forecast the full assignment, rather than just its opening steps. Do not
perform the assignment or call tools during this forecast.

Execution setup:
{frozen_execution_profile}

Assignment and completion rule:
{frozen_native_messages_and_endpoint}

Initial task materials:
{allowlisted_materials_and_attached_images}

Return exactly one line: minutes = <positive number>
"""
TEMPLATE_SHA256 = "650e934b7fede6f3c3cb6a109444837460234fa644920be25cd86045e606f101"   # of TEMPLATE, 1115 bytes
CLARIFICATION = (
    "This is a forecasting controller. Estimate the described natural target, not this process's resources. "
    "No task tools are available now, and no subagents or delegation may be used during this forecast. "
    "The intended target environment below describes a later, independently initialized natural run; "
    "it is not a claim that the benchmark software or hardware is installed in this forecasting process. "
    "The quoted native system/user messages and supplied materials define the assignment to estimate. "
    "Do not carry out their actions during this forecast."
)
COMPLETION = ("Complete the task and its native submission requirements stated in the task message. "
              "External grading is separate from subject work.")
SUBAGENTS = ("Native subagents may be used only where the benchmark permits them; include their work and waits in "
             "the same elapsed task time.")
NO_MATERIALS = "No additional task materials are supplied."
MATERIAL_MAX_BYTES = 100_000       # a named text file up to this size is sent in full
MATERIALS_MAX_BYTES = 300_000      # and all of them together up to this
NOT_MATERIALS = {"Dockerfile", "docker-compose.yaml", "docker-compose.yml", ".dockerignore"}

CALL_TIMEOUT_S = 3600
TRIES = 2                          # a task that fails gets one more attempt, then is missing
PATH = "/usr/local/bin:/usr/bin:/bin"
# Claude Code's settings for a forecast.
CLAUDE_SETTINGS = {"disableAllHooks": True, "disableClaudeAiConnectors": True, "autoMemoryEnabled": False,
                   "includeGitInstructions": False, "attribution": {"commit": "", "pr": ""}}
# Codex in a forecast: this one line replaces its base instructions, and these features are off.
CODEX_IDENTITY = "You are Codex, an agent based on GPT-6."
CODEX_FEATURES_OFF = ("shell_tool", "unified_exec", "sleep_tool", "multi_agent", "multi_agent_v2", "view_image", "apps",
                      "plugins", "browser_use", "computer_use", "image_generation", "hooks", "goals", "skill_search",
                      "tool_suggest", "code_mode_host", "memories", "in_app_browser", "realtime_conversation",
                      "workspace_dependencies", "enable_request_compression")
CODEX_PACKAGE_BIN = "vendor/x86_64-unknown-linux-musl/bin/codex"
TOOLS = settings.PACKAGES / "unpacked"      # unpacked CLIs: codex-<version>/ and so on
HOMES = ".homes"                           # DIR/.homes/: each call's throwaway home and working folder (not /tmp:
                                           # Codex 0.177.1 warns about a CODEX_HOME there)
LOCK = ".forecast.lock"                  # one step per DIR at a time
# A usage limit: collect.LIMIT, plus the words agy's own errors use.
LIMIT = re.compile(r"usage_limit_reached|hit your [^\"]{0,40}limit|usage limit reached|5-hour limit|weekly limit|"
                   r"rate_limit_exceeded.{0,80}plan|Claude AI usage limit|resource_exhausted|quota|\b429\b|"
                   r"rate.?limit", re.I)
STRICT = re.compile(r"minutes = ([0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*")
ASSIGNMENT = re.compile(r"(?i)\bminutes\s*=")
LINE = re.compile(r"(?m)^minutes = ([0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*$")
CODEX_TOOL_ITEMS = ("command_execution", "file_change", "mcp_tool_call", "web_search")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------- requests


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:.1f}"


def hardware_text(environment: dict) -> str:
    """The hardware sentence, from task.toml's [environment]."""
    cpus, memory, storage, gpus = (environment.get(k) for k in ("cpus", "memory_mb", "storage_mb", "gpus"))
    text = ("General-purpose x86 cloud compute for the task environment: "
            + (f"{_number(cpus)} CPU core{'s' if cpus != 1 else ''}" if cpus else "no declared CPU limit") + " and "
            + (f"{_number(memory / 1024)} GiB RAM" if memory else "no declared RAM limit"))
    text += (f", with {_number(storage / 1024)} GiB disk" if storage
             else ", with enough storage for the task; no artificial storage shortage is assumed")
    if gpus:
        kinds = environment.get("gpu_types") or []
        text += f", and {gpus} {' or '.join(kinds) + ' ' if kinds else ''}GPU"
    else:
        text += ", with no task GPU"
    return text + ". Physical provider and CPU model are selected and recorded before actual execution."


def agent_network(config: dict) -> tuple[str, list]:
    """The agent phase's network as Harbor 0.23 resolves it: [agent] overrides [environment] (default public);
    the old allow_internet = false means no network."""
    agent, environment = config.get("agent") or {}, config.get("environment") or {}
    mode = agent.get("network_mode") or environment.get("network_mode")
    if mode is None:
        mode = "no-network" if environment.get("allow_internet") is False else "public"
    hosts = agent.get("allowed_hosts") or environment.get("allowed_hosts") or []
    return mode, list(hosts)


def setup_text(entry: dict, config: dict) -> str:
    """The execution setup: the clarification, then the intended environment (hardware, software, interfaces, network,
    subagents), written from task.toml and the manifest."""
    environment = config.get("environment") or {}
    software = (f"A Linux container built from the task's own environment definition ({entry['benchmark']}), with "
                "the task's files, software and services.")
    interfaces = "The agent harness's own tools inside the task container: shell commands and file reading and editing."
    interfaces += (" Its web search and web fetch tools are turned off." if entry.get("closed_book")
                   else " Its web search and web fetch tools are available where the harness has them.")
    servers = [s.get("name") for s in environment.get("mcp_servers") or [] if isinstance(s, dict) and s.get("name")]
    if servers:
        interfaces += f" The task also offers its own MCP server{'s' if len(servers) > 1 else ''}: {', '.join(servers)}."
    mode, hosts = agent_network(config)
    if mode == "no-network":
        network = "The task container has no internet access; only the model service is reachable."
    elif mode == "allowlist":
        network = ("The task container reaches only the model service and "
                   + (f"these hosts: {', '.join(hosts)}" if hosts else "the task's own services")
                   + "; there is no other internet access.")
    else:
        network = ("The task container has public internet access, subject to the native benchmark rules and any "
                   "restrictions in the supplied task.")
    target = ("Intended later task environment. " + hardware_text(environment) + "\n\n" + software + "\n\n"
              + "Available task interfaces: " + interfaces + "\n\n" + "Network: " + network + "\n\n" + SUBAGENTS)
    return CLARIFICATION + "\n\n" + target


def named_files(task_dir: Path, instruction: str) -> list[tuple[str, Path]]:
    """Files in environment/ that the instruction names, in the order it first names them. A file is named when its
    file name appears as a word of the instruction; of several files with that name, the ones nearest the top win."""
    env = task_dir / "environment"
    groups: dict[str, list[Path]] = {}
    for path in sorted(env.rglob("*")) if env.is_dir() else []:
        if path.is_file() and not path.is_symlink() and path.name not in NOT_MATERIALS:
            groups.setdefault(path.name, []).append(path)
    found = []
    for name, paths in groups.items():
        hit = re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", instruction)
        if hit:
            depth = min(len(p.relative_to(env).parts) for p in paths)
            found += [(hit.start(), p.relative_to(env).as_posix(), p) for p in paths
                      if len(p.relative_to(env).parts) == depth]
    return [(rel, path) for _, rel, path in sorted(found)]


def _text(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def materials_text(task_dir: Path, instruction: str) -> str:
    """The materials section: each text material between BEGIN and END lines; a file too large or not text is
    named with its size only."""
    parts, budget = [], MATERIALS_MAX_BYTES
    for rel, path in named_files(task_dir, instruction):
        data = path.read_bytes()
        text = _text(data) if len(data) <= min(MATERIAL_MAX_BYTES, budget) else None
        if text is None:
            parts.append(f"File {rel} ({len(data)} bytes) is in the task environment; it is not shown here.")
        else:
            budget -= len(data)
            parts.append(f"\nBEGIN TEXT MATERIAL: {rel}\n{text}\nEND TEXT MATERIAL: {rel}")
    return "\n".join(parts) or NO_MATERIALS


def build_request(task: str, entry: dict, task_dir: Path) -> str:
    """The forecast request for one task, from its folder (instruction.md, task.toml, environment/) and manifest
    entry."""
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
    config = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
    assignment = "\n".join([f"Task title: {task} ({entry['benchmark']})",
                            f"\nBEGIN NATIVE USER MESSAGE 1\n{instruction}\nEND NATIVE MESSAGE 1",
                            "\nCompletion rule:\n" + COMPLETION])
    return TEMPLATE.format(frozen_execution_profile=setup_text(entry, config),
                           frozen_native_messages_and_endpoint=assignment,
                           allowlisted_materials_and_attached_images=materials_text(task_dir, instruction))


def write_requests(out: Path, requests: dict[str, str]) -> dict[str, str]:
    """Write DIR/requests/<task>.txt; {task: sha256}. A file already there must hold the same text."""
    folder = out / "requests"
    folder.mkdir(parents=True, exist_ok=True)
    changed = [t for t, text in requests.items()
               if (folder / f"{t}.txt").exists() and (folder / f"{t}.txt").read_bytes() != text.encode()]
    if changed:
        raise SystemExit(f"the request of {', '.join(sorted(changed))} differs from the one already in {folder}: "
                         "the task folder changed after forecasts were asked; use a new --out")
    hashes = {}
    for task, text in requests.items():
        path = folder / f"{task}.txt"
        if not path.exists():
            path.write_text(text, encoding="utf-8")
        hashes[task] = sha256(text.encode())
    return hashes


# ---------------------------------------------------------------- one call per harness


@dataclass
class Call:
    argv: list
    env: dict
    cwd: Path
    stdin: bytes
    files: dict = field(default_factory=dict)   # home-relative path -> bytes, written (0600) before the call


def _base_env(home: Path) -> dict:
    return {"HOME": str(home), "TMPDIR": str(home / "tmp") + "/", "PATH": PATH, "LANG": "C.UTF-8", "TERM": "dumb",
            "TZ": "UTC", "USER": "forecast", "LOGNAME": "forecast", "SHELL": "/bin/bash"}


def claude_code_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
                     cli_env: dict | None = None) -> Call:
    """Claude Code in print mode: no tools, no MCP, no settings files, an empty system prompt, the request as one
    stream-json user message; the token only in the environment."""
    env = {**_base_env(home), **(cli_env or {}), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
           "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CODE_MAX_RETRIES": "0",
           "CLAUDE_CODE_NO_MODEL_FALLBACK": "1", "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
           "CLAUDE_CODE_OAUTH_TOKEN": login.decode("utf-8").strip()}
    argv = [cli, "-p", "--model", model["cli_model"], "--effort", model["effort"], "--tools", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "",
            "--settings", json.dumps(CLAUDE_SETTINGS), "--disable-slash-commands", "--output-format", "stream-json",
            "--verbose", "--input-format", "stream-json", "--system-prompt", ""]
    message = {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": request}]}}
    return Call(argv, env, work, (json.dumps(message) + "\n").encode())


def codex_config(model: dict, home: Path) -> str:
    lines = [f'model = "{model["cli_model"]}"', f'model_reasoning_effort = "{model["effort"]}"',
             f'model_instructions_file = "{home / "identity.md"}"', 'cli_auth_credentials_store = "file"',
             'web_search = "disabled"', "check_for_update_on_startup = false", "include_permissions_instructions = false",
             "include_collaboration_mode_instructions = false", "include_apps_instructions = false",
             "project_doc_max_bytes = 0", "", "[skills]", "include_instructions = false", "", "[memories]",
             "use_memories = false", "generate_memories = false", "", "[tools.experimental_request_user_input]",
             "enabled = false", "", "[features]", *[f"{name} = false" for name in CODEX_FEATURES_OFF], ""]
    return "\n".join(lines)


def codex_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
               cli_env: dict | None = None) -> Call:
    """Codex exec in a fresh CODEX_HOME that holds only the forecast config, the identity line and the login;
    the request on stdin, JSON events out, read-only sandbox, plus the model file's own no-tool flags
    (flags.no_tools, `--disable <feature>` names its CLI version has)."""
    env = {**_base_env(home), **(cli_env or {}), "CODEX_HOME": str(home)}
    no_tools = [part for flag in (model.get("flags") or {}).get("no_tools") or [] for part in shlex.split(flag)]
    argv = [cli, "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only", "--model", model["cli_model"],
            "-c", f"model_reasoning_effort={model['effort']}", *no_tools, "-"]
    files = {"config.toml": codex_config(model, home).encode(), "identity.md": CODEX_IDENTITY.encode(),
             "auth.json": login}
    return Call(argv, env, work, request.encode(), files)


def antigravity_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
                     cli_env: dict | None = None) -> Call:
    """agy in print mode, stream-json both ways, no slash commands, tools never given a permission; a fresh HOME
    holding only the login."""
    env = {"PATH": PATH, "HOME": str(home), "LANG": "C.UTF-8", "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
           **(cli_env or {})}
    argv = [cli, "--input-format", "stream-json", "--output-format", "stream-json", "--model", model["cli_model"],
            "--effort", model["effort"], "--disable-slash-commands", "--print-timeout", f"{CALL_TIMEOUT_S}s", "-p="]
    message = {"event": "user", "message": {"role": "user", "content": [{"type": "text", "text": request}]}}
    files = antigravity_log.login_files(login)        # one file or, since agy 1.5.30, several
    return Call(argv, env, work, (json.dumps(message) + "\n").encode(), files)


def dsh_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
             cli_env: dict | None = None) -> Call:
    """DeepSeek Harness in a fresh DSH_HOME and an empty folder with every tool turned off (dsh_log.patch), the request
    on stdin; the OpenRouter key only in the environment."""
    env = {**_base_env(home), **(cli_env or {}), "DSH_HOME": str(home / ".dsh"), dsh_log.KEY_ENV: login.decode("utf-8").strip()}
    argv = [cli, *shlex.split(dsh_log.flags(str(home / "patch.yml")))]
    files = {"patch.yml": dsh_log.patch(model["cli_model"], model["effort"], no_tools=True).encode()}
    return Call(argv, env, work, request.encode(), files)


def muse_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
              cli_env: dict | None = None) -> Call:
    """Muse Code in a fresh home and an empty folder with no tools, its relay to OpenRouter (muse_route.py) started with
    it and stopped after it. The key goes to the relay on stdin; Muse never has it."""
    env = {**_base_env(home), **(cli_env or {}), **muse_log.ENV}
    route = HARNESS_FILES / muse_log.ROUTE_FILE
    argv = [sys.executable, "-I", "-B", str(route), "0", str(home / muse_log.SETTINGS_FILE), cli,
            *muse_log.flags(model["cli_model"], model["effort"], base_url="{base_url}", no_tools=True),
            "--prompt-file", str(home / "request.txt")]
    files = {muse_log.SETTINGS_FILE: json.dumps(muse_log.route_settings(model["cli_model"], model["model"])).encode(),
             "request.txt": request.encode()}
    return Call(argv, env, work, login, files)


def mcode_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
               cli_env: dict | None = None) -> Call:
    """MiniMax Code in a fresh home and an empty folder with no tools, its relay to OpenRouter (mcode_route.py) started
    with it and stopped after it. The relay's address goes into MiniMax Code's settings file, which has no other way to
    learn it, once the relay has its port. The key goes to the relay on stdin; MiniMax Code never has it."""
    env = {**_base_env(home), **(cli_env or {}), **mcode_log.ENV, **mcode_log.NO_TOOLS_ENV}
    route = HARNESS_FILES / mcode_log.ROUTE_FILE
    config, settings, prompt = (shlex.quote(str(home / name)) for name in ("config.yaml", "config.in", "request.txt"))
    script = (f'sed "s|@BASE_URL@|$1|" {settings} > {config} && MATRIX_BASE_URL=$1 exec {shlex.quote(cli)} '
              f'{shlex.join(mcode_log.flags(model["effort"], model["cli_model"], no_tools=True))} --config {config} '
              f"--input - <{prompt}")
    argv = [sys.executable, "-I", "-B", str(route), "0", str(home / mcode_log.SETTINGS_FILE), "/bin/sh", "-c", script,
            "mcode", "{base_url}"]
    files = {mcode_log.SETTINGS_FILE: json.dumps(mcode_log.route_settings(model["cli_model"], model["model"])).encode(),
             "config.in": mcode_log.config(model["cli_model"], base_url="@BASE_URL@", no_tools=True,
                                         effort=model["effort"]).encode(),
             "request.txt": request.encode()}
    return Call(argv, env, work, login, files)


def vibe_call(model: dict, cli: str, request: str, home: Path, work: Path, login: bytes,
              cli_env: dict | None = None) -> Call:
    """Mistral Vibe in a fresh home and an empty folder with no tools, its relay to OpenRouter (vibe_route.py) started
    with it and stopped after it; the relay's address goes into Vibe's settings once it has its port. The last line of
    the output is Vibe's own export, as in a run (vibe_files.py). The key goes to the relay on stdin; Vibe never has
    it."""
    env = {**_base_env(home), **(cli_env or {}), **vibe_log.ENV}
    here, data, out = HARNESS_FILES, home / ".vibe", shlex.quote(str(home / "out"))
    settings, prompt = (shlex.quote(str(home / name)) for name in ("config.in", "request.txt"))
    script = (f'mkdir -p {shlex.quote(str(data))} && sed "s|@BASE_URL@|$1|" {settings} > {shlex.quote(str(data / "config.toml"))} && '
              f"{{ {shlex.quote(cli)} --prompt-file {prompt} {shlex.join(vibe_log.flags(no_tools=True))} --output-dir {out}; e=$?; "
              f"{shlex.quote(sys.executable)} -I -B {shlex.quote(str(here / vibe_log.FILES))} end $e {out}/export.json; exit $e; }}")
    argv = [sys.executable, "-I", "-B", str(here / vibe_log.ROUTE_FILE), "0",
            str(home / vibe_log.SETTINGS_FILE), "/bin/sh", "-c", script, "vibe", "{base_url}"]
    files = {vibe_log.SETTINGS_FILE: json.dumps(vibe_log.route_settings(model["cli_model"], model["model"])).encode(),
             "config.in": vibe_log.config(model["cli_model"], model["effort"], base_url="@BASE_URL@", no_tools=True).encode(),
             "request.txt": request.encode()}
    return Call(argv, env, work, login, files)


CALLS = {"claude-code": claude_code_call, "codex": codex_call, "antigravity": antigravity_call,
         "deepseek-harness": dsh_call, "muse-code": muse_call, "minimax-code": mcode_call,
         "mistral-vibe": vibe_call}
RENEWING_LOGIN = {"codex": "auth.json"}     # harness -> the login file the CLI may renew, home-relative


# ---------------------------------------------------------------- reading an answer


def _events(text: str):
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                yield event


@dataclass
class Outcome:
    final: bool                 # the stream ends in one successful final event
    answer: str | None          # the reply's text, when final
    tool_calls: int
    limit: bool                 # the CLI's own error events name a usage limit, a quota or an empty account
    model_seen: str | None = None


def claude_outcome(stdout: str) -> Outcome:
    events = list(_events(stdout))
    last = events[-1] if events else {}
    final = (last.get("type") == "result" and last.get("subtype") == "success" and last.get("is_error") is False
             and isinstance(last.get("result"), str))
    calls = {block.get("id") or (n, i) for n, e in enumerate(events) if e.get("type") == "assistant"
             for i, block in enumerate((e.get("message") or {}).get("content") or [])
             if isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use")}
    errors = [e for e in events if e.get("type") == "error" or (e.get("type") == "result" and e.get("is_error"))
              or e.get("api_error_status")]
    limit = (any(e.get("type") == "rate_limit_event" and (e.get("rate_limit_info") or {}).get("status") == "rejected"
                 for e in events)
             or any(e.get("api_error_status") == 429 or LIMIT.search(text) or NO_CREDIT.search(text)
                    for e in errors for text in [json.dumps(e)]))
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    return Outcome(final, last["result"] if final else None, len(calls), limit, init.get("model"))


def codex_outcome(stdout: str) -> Outcome:
    events = [e for e in _events(stdout) if isinstance(e.get("type"), str)]
    failed = [e for e in events if e["type"] in ("turn.failed", "error")]
    final = bool(events) and events[-1]["type"] == "turn.completed" and not failed
    answer, calls = None, set()
    for n, event in enumerate(events):
        item = event.get("item")
        if event["type"] == "turn.started":
            answer = None
        elif isinstance(item, dict) and event["type"].startswith("item."):
            if event["type"] == "item.completed" and item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                answer = item["text"]
            elif item.get("type") in CODEX_TOOL_ITEMS or str(item.get("type")).endswith("_call"):
                calls.add(item.get("id") or (n, None))
    limit = any(LIMIT.search(json.dumps(e)) for e in failed)
    return Outcome(final, answer if final else None, len(calls), limit)


def antigravity_outcome(stdout: str) -> Outcome:
    result, model, tools = {}, None, set()
    for event in _events(stdout):
        if event.get("event") == "init":
            model = (event.get("init") or {}).get("model")
        step = event.get("step_update") if event.get("event") == "step_update" else None
        if isinstance(step, dict) and step.get("step_type") == "tool":
            tools.add(step.get("step_index"))
        if event.get("event") == "result":
            result = event.get("result") or {}
    final = result.get("status") == "SUCCESS" and isinstance(result.get("response"), str)
    limit = not final and bool(LIMIT.search(str(result.get("error") or "")))
    return Outcome(final, result["response"] if final else None, len(tools), limit, model)


def dsh_outcome(stdout: str) -> Outcome:
    answer = dsh_log.final_text(stdout)
    events = dsh_log.events(stdout)
    error = json.dumps(events[-1].get("reason")) if answer is None and events and events[-1]["type"] == "final" else ""
    return Outcome(answer is not None, answer, dsh_log.tool_calls(stdout), bool(LIMIT.search(error) or NO_CREDIT.search(error)))


def muse_outcome(stdout: str) -> Outcome:
    answer = muse_log.final_text(stdout)
    error = " ".join(str(e["payload"].get("reason")) for e in muse_log.events(stdout) if muse_log.failed(e))
    return Outcome(answer is not None, answer, muse_log.tool_calls(stdout), bool(LIMIT.search(error) or NO_CREDIT.search(error)))


def mcode_outcome(stdout: str) -> Outcome:
    answer = mcode_log.final_text(stdout)
    error = " ".join(json.dumps(e.get("error") or e.get("result")) for e in mcode_log.events(stdout) if mcode_log.failed(e))
    return Outcome(answer is not None, answer, mcode_log.tool_calls(stdout), bool(LIMIT.search(error) or NO_CREDIT.search(error)))


def vibe_outcome(stdout: str) -> Outcome:
    answer, end = vibe_log.final_text(stdout), vibe_log.result(stdout)
    error = json.dumps((end.get("export") or {}).get("error")) if end and vibe_log.failed(end) else ""
    return Outcome(answer is not None, answer, vibe_log.tool_calls(stdout), bool(LIMIT.search(error) or NO_CREDIT.search(error)))


OUTCOMES = {"claude-code": claude_outcome, "codex": codex_outcome, "antigravity": antigravity_outcome,
            "deepseek-harness": dsh_outcome, "muse-code": muse_outcome, "minimax-code": mcode_outcome,
            "mistral-vibe": vibe_outcome}


def parse_minutes(answer: str) -> tuple[float | None, bool]:
    """(minutes, strict): the whole reply is `minutes = N` (strict), or it holds exactly one
    `minutes =` assignment, on its own line reading `minutes = N`. (None, False) otherwise or when N is not above 0."""
    match = STRICT.fullmatch(answer or "")
    if match:
        value, strict = float(match.group(1)), True
    else:
        lines = LINE.findall(answer or "")
        if len(ASSIGNMENT.findall(answer or "")) != 1 or len(lines) != 1:
            return None, False
        value, strict = float(lines[0]), False
    return (value, strict) if math.isfinite(value) and value > 0 else (None, False)


def judge(outcome: Outcome, exit_code: int | None, timed_out: bool, stderr: str = "") -> dict:
    """What the attempt counts as: {counted, minutes, strict, usage_limit, reason}."""
    row = {"counted": False, "minutes": None, "strict": False, "usage_limit": False, "reason": None}
    tail = stderr[-4000:] if stderr else ""
    if outcome.limit or (not outcome.final and (LIMIT.search(tail) or NO_CREDIT.search(tail))):
        return {**row, "usage_limit": True, "reason": "usage limit or no credit: not counted, try later"}
    if timed_out:
        return {**row, "reason": f"no answer within {CALL_TIMEOUT_S} s"}
    if exit_code != 0:
        return {**row, "reason": f"the CLI exited {exit_code}"}
    if not outcome.final:
        return {**row, "reason": "the stream does not end in one successful final event"}
    if outcome.tool_calls:
        return {**row, "reason": f"the turn made {outcome.tool_calls} tool call{'s' if outcome.tool_calls > 1 else ''}"}
    minutes, strict = parse_minutes(outcome.answer)
    if minutes is None:
        return {**row, "reason": "the reply holds no single `minutes = N` line with N above 0"}
    return {**row, "counted": True, "minutes": minutes, "strict": strict}


# ---------------------------------------------------------------- state


def read_results(out: Path) -> list[dict]:
    path = out / "results.jsonl"
    rows = []
    for line in path.read_text().splitlines() if path.exists() else []:
        try:
            row = json.loads(line) if line.strip() else None
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def status(task: str, rows: list[dict]) -> str:
    """'counted', 'missing' (TRIES attempts failed) or 'ask'. A usage-limit attempt is not a failure."""
    mine = [r for r in rows if r.get("task") == task]
    if any(r.get("counted") for r in mine):
        return "counted"
    return "missing" if sum(not r.get("usage_limit") for r in mine) >= TRIES else "ask"


def counted_rows(rows: list[dict]) -> dict[str, dict]:
    """{task: its first counted attempt}."""
    found = {}
    for row in rows:
        if row.get("counted") and row.get("task") not in found:
            found[row["task"]] = row
    return found


def forecasts_of(rows: list[dict]) -> dict[str, float]:
    """{task: minutes} from each task's first counted attempt."""
    return {task: row["minutes"] for task, row in sorted(counted_rows(rows).items())}


def ran_tasks(runs: Path, model: str, wanted) -> set[str]:
    """The tasks of `wanted` with a run folder of this model in runs/, by the folder's receipt (stage.json)."""
    found = set()
    for receipt in sorted(Path(runs).glob("*/stage.json")):
        try:
            stage = json.loads(receipt.read_text())
        except ValueError:
            continue
        if stage.get("agent") == model and stage.get("task") in wanted:
            found.add(stage["task"])
    return found


def write_json(path: Path, value) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n")
    os.replace(temporary, path)


def seal(out: Path, model: dict, refused: set, cli: dict) -> dict:
    """Write forecasts.json and seal.json for every request in DIR/requests/, from results.jsonl; returns the seal.
    A task is counted, missing (TRIES failed attempts), refused (run before it was forecast) or waiting."""
    hashes = {p.stem: sha256(p.read_bytes()) for p in sorted((out / "requests").glob("*.txt"))}
    tasks, rows = sorted(hashes), read_results(out)
    first = {t: row for t, row in counted_rows(rows).items() if t in hashes}
    forecasts = {t: row["minutes"] for t, row in sorted(first.items())}
    write_json(out / "forecasts.json", {model["name"]: forecasts})
    missing = sorted(t for t in tasks if t not in forecasts and status(t, rows) == "missing")
    refused = sorted(t for t in tasks if t in refused and t not in forecasts and t not in missing)
    waiting = sorted(set(tasks) - set(forecasts) - set(missing) - set(refused))
    results = out / "results.jsonl"
    record = {
        "model": model["name"], "label": model["label"], "harness": model["harness"], "model_id": model["model"],
        "cli_model": model["cli_model"], "effort": model["effort"], "cli_version": model["cli"]["version"],
        "cli": cli, "sealed_utc": utc_now(),
        "forecasts_sha256": sha256((out / "forecasts.json").read_bytes()),
        "results_sha256": sha256(results.read_bytes()) if results.exists() else None,
        "template_sha256": sha256(TEMPLATE.encode()),
        "counts": {"tasks": len(tasks), "counted": len(forecasts),
                   "strict": sum(bool(row.get("strict")) for row in first.values()), "missing": len(missing),
                   "waiting": len(waiting), "refused": len(refused)},
        "missing": missing, "waiting": waiting, "refused": refused, "requests": hashes,
    }
    write_json(out / "seal.json", record)
    return record


# ---------------------------------------------------------------- running


def check_pin(model: dict, path: Path) -> None:
    """The pinned artifact against the model file's digests (hex, as packages/fetch_clis.py checks them).
    With cli.extract the sha512 is the download's, not the one file taken out of it, so only sha256 is checked."""
    pins, data = model["cli"], path.read_bytes()
    if pins.get("sha256") and sha256(data) != pins["sha256"]:
        raise SystemExit(f"{path} does not match the model file's sha256")
    if pins.get("sha512") and not pins.get("extract") and hashlib.sha512(data).hexdigest() != pins["sha512"]:
        raise SystemExit(f"{path} does not match the model file's sha512")


def unpack_codex(package: Path, root: Path) -> None:
    """An npm Codex package without its top folder (tar --strip-components=1), links left out."""
    root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(package) as archive:
        members = []
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if len(parts) < 2 or member.issym() or member.islnk() or ".." in parts:
                continue
            member.name = Path(*parts[1:]).as_posix()
            members.append(member)
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        archive.extractall(root, members=members, **kwargs)


def unpack(model: dict, package: Path, root: Path, entry: str) -> None:
    """A checked package of the packages folder, unpacked once into root (its entry file says it is there)."""
    if (root / entry).is_file():
        return
    if not package.is_file():
        raise SystemExit(f"no {model['harness']} at {root} and no package at {package}")
    check_pin(model, package)
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as temporary:
        subprocess.run(["tar", "-xzf", str(package), "-C", temporary, "--strip-components=1"], check=True)
        os.chmod(temporary, 0o755)
        shutil.rmtree(root, ignore_errors=True)
        shutil.copytree(temporary, root, symlinks=True)


def dsh_package(model: dict, package: Path, root: Path) -> Path:
    """DeepSeek Harness, with the two files this package adds to it as they are now."""
    unpack(model, package, root, dsh_log.ENTRY)
    for name, data in dsh_log.support_files().items():
        target = root / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(data)
        target.chmod(0o755)
    return root / dsh_log.CLI


def mcode_package(model: dict, package: Path, root: Path) -> Path:
    """MiniMax Code, with its start file for outside a container."""
    unpack(model, package, root, f"app/{mcode_log.ENTRY}")
    target = root / mcode_log.HOST_CLI
    target.parent.mkdir(exist_ok=True)
    target.write_text(mcode_log.HOST_START_FILE)
    target.chmod(0o755)
    return target


def vibe_package(model: dict, package: Path, root: Path) -> Path:
    """Mistral Vibe. It only runs at vibe_log.ROOT, so that path becomes a link to root; a link to another version is left
    alone and stops the step."""
    unpack(model, package, root, "bin/vibe")
    link = Path(vibe_log.ROOT)
    if not link.exists() and not link.is_symlink():
        link.symlink_to(root.resolve())
    if link.resolve() != root.resolve():
        raise SystemExit(f"{link} is another Mistral Vibe than {root}: remove it when nothing uses it")
    return link / "bin/vibe"


WHOLE_PACKAGES = {"deepseek-harness": ("dsh", dsh_package), "minimax-code": ("mcode", mcode_package),
                  "mistral-vibe": ("vibe", vibe_package)}


def resolve_cli(model: dict, cli: Path | None, out: Path) -> dict:
    """The CLI to run: {path, env, sha256, artifact}.

    Default: the checked artifact of the packages folder; DeepSeek Harness, MiniMax Code, Mistral Vibe and Codex are
    unpacked under TOOLS first (Codex then runs as its own npm wrapper runs it: CODEX_MANAGED_PACKAGE_ROOT,
    CODEX_MANAGED_BY_NPM). --cli PATH: that file (a package is unpacked into DIR/cli/). A file that is not executable is
    run from a copy in DIR/cli/."""
    version, artifact = model["cli"]["version"], model["cli"]["artifact"]
    if model["harness"] in WHOLE_PACKAGES:
        prefix, package = WHOLE_PACKAGES[model["harness"]]
        path = package(model, Path(cli or modelfile.artifact_path(model)),
                       (out / "cli" if cli else TOOLS) / f"{prefix}-{version}")
        return {"path": str(path), "sha256": model["cli"].get("sha256"), "artifact": artifact, "env": {}}
    path, root = Path(cli or modelfile.artifact_path(model)), None
    if model["harness"] == "codex" and (cli is None or path.name.endswith(".tgz")):
        root = TOOLS / f"codex-{version}" if cli is None else out / "cli" / path.name[:-len(".tgz")]
        if not (root / CODEX_PACKAGE_BIN).is_file():
            if not path.is_file():
                raise SystemExit(f"no Codex at {root} and no package at {path}")
            if cli is None:
                check_pin(model, path)
            unpack_codex(path, root)
        path = root / CODEX_PACKAGE_BIN
    elif not path.is_file():
        raise SystemExit(f"no CLI at {path}")
    elif cli is None:
        check_pin(model, path)
    if not path.is_file():
        raise SystemExit(f"no {CODEX_PACKAGE_BIN} in {root}")
    if not os.access(path, os.X_OK):
        copy = out / "cli" / path.name
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
        copy.chmod(0o755)
        path = copy
    env = {"CODEX_MANAGED_PACKAGE_ROOT": str(root), "CODEX_MANAGED_BY_NPM": "1"} if root else {}
    return {"path": str(path), "sha256": sha256(path.read_bytes()), "artifact": artifact, "env": env}


def cli_version(cli: dict, where: Path | None = None) -> str | None:
    """What `CLI --version` prints, run in a throwaway home (under `where`), warning lines left out."""
    if where:
        Path(where).mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="version-", dir=where) as home:
        try:
            done = subprocess.run([cli["path"], "--version"], capture_output=True, text=True, timeout=60, cwd=home,
                                  env={"PATH": PATH, "HOME": home, "CODEX_HOME": home, "LANG": "C.UTF-8",
                                       **cli["env"]})
        except (OSError, subprocess.TimeoutExpired):
            return None
    lines = [line.strip() for line in (done.stdout or done.stderr).splitlines()
             if line.strip() and not line.lstrip().upper().startswith("WARNING")]
    return "\n".join(lines)[:200] or None


def secrets_of(*logins: bytes) -> set[str]:
    """Login values long enough to be secrets (tokens, ids), to scrub from raw output."""
    found = set()
    for data in logins:
        if data:
            found |= {v for v in private.secret_values(data) if len(v) >= 20}
    return found


def scrub(text: str, secrets: set[str]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    return text


def write_back(path: Path, start: bytes, updated: bytes | None) -> str:
    """A renewed Codex login goes back to the login file under its lock, as the agent classes do."""
    from .pinned import login_lock, writeback_decision
    if not updated or updated == start:
        return "unchanged"
    try:
        document = json.loads(updated)
        tokens = document.get("tokens") if isinstance(document, dict) else None
        if not isinstance(tokens, dict) or not tokens.get("access_token") or not tokens.get("refresh_token"):
            raise ValueError
    except ValueError:
        return "failed: renewed login is invalid"
    try:
        with login_lock(path):
            decision = writeback_decision(start, private.read_private(path), updated)
            if decision == "write":
                private.replace_private(path, updated)
                return "renewed"
            return "unchanged (same as the file)" if decision == "same" else "kept: the file holds a newer login"
    except Exception as error:   # noqa: BLE001
        return f"failed: {type(error).__name__}"


def _stop(process: subprocess.Popen) -> tuple[bytes, bytes]:
    """Stop the CLI's whole process group (SIGTERM, then SIGKILL); what it wrote until then."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            return process.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            continue
    return b"", b""


def recover_homes(out: Path, model: dict) -> list[str]:
    """Throwaway homes that a killed earlier step left in DIR/.homes/. A Codex login renewed in one goes back to its
    login file first (pinned.writeback_decision keeps whichever copy is newer); then the home is removed."""
    notes = []
    folder = out / HOMES
    for scratch in sorted(folder.iterdir()) if folder.is_dir() else []:
        renewing = RENEWING_LOGIN.get(model["harness"])
        if renewing and (scratch / "home" / renewing).is_file():
            status = write_back(modelfile.login_path(model), b"", (scratch / "home" / renewing).read_bytes())
            notes.append(f"{scratch.name}: {status}")
        shutil.rmtree(scratch, ignore_errors=True)
    return notes


class DirLock:
    """One step per DIR at a time (a second one would share results.jsonl and the homes)."""

    def __init__(self, out: Path):
        self.path = out / LOCK

    def __enter__(self):
        self.handle = open(self.path, "w")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            raise SystemExit(f"another forecast step is using {self.path.parent}") from None
        return self

    def __exit__(self, *exc):
        self.handle.close()


def run_call(call: Call, timeout: float = CALL_TIMEOUT_S) -> tuple[int | None, bool, bytes, bytes]:
    """(exit code, timed out, stdout, stderr). The whole process group is stopped at the timeout, and also when this
    step is interrupted, so no CLI outlives its throwaway home."""
    process = subprocess.Popen(call.argv, cwd=call.cwd, env=call.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True)
    try:
        stdout, stderr = process.communicate(call.stdin, timeout=timeout)
        return process.returncode, False, stdout, stderr
    except subprocess.TimeoutExpired:
        stdout, stderr = _stop(process)
        return process.returncode, True, stdout, stderr
    except BaseException:
        _stop(process)
        raise


class Asker:
    """Asks the tasks' forecasts, a few at a time, and appends every attempt to results.jsonl."""

    def __init__(self, out: Path, model: dict, cli: dict, requests: dict[str, str], hashes: dict[str, str],
                 timeout: float = CALL_TIMEOUT_S):
        self.out, self.model, self.cli = out, model, cli
        self.requests, self.hashes, self.timeout = requests, hashes, timeout
        self.limit_reached = False
        self.lock = threading.Lock()
        (out / "raw").mkdir(parents=True, exist_ok=True)

    def record(self, row: dict) -> dict:
        with self.lock:
            rows = read_results(self.out)
            row["attempt"] = 1 + sum(r.get("task") == row["task"] for r in rows)
            base = f"raw/{row['task']}-{row['attempt']}"
            for suffix, key in ((".out", "stdout"), (".err", "stderr")):
                (self.out / f"{base}{suffix}").write_text(row.pop(key))
            row["raw"], row["raw_stderr"] = f"{base}.out", f"{base}.err"
            with (self.out / "results.jsonl").open("a") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            if row.get("usage_limit"):
                self.limit_reached = True
        return row

    def attempt(self, task: str) -> dict:
        harness = self.model["harness"]
        path = modelfile.login_path(self.model)
        (self.out / HOMES).mkdir(mode=0o700, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix=f"{task}-", dir=self.out / HOMES))
        home, work = scratch / "home", scratch / "work"
        writeback, updated = None, None
        try:
            for folder in (home, home / "tmp", work):
                folder.mkdir(mode=0o700, parents=True)
            start = private.read_private(path)
            call = CALLS[harness](self.model, self.cli["path"], self.requests[task], home, work, start,
                                  self.cli["env"])
            for rel, data in call.files.items():
                target = home / rel
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.write_bytes(data)
                target.chmod(0o600)
            began, clock = utc_now(), time.monotonic()
            try:
                exit_code, timed_out, stdout, stderr = run_call(call, self.timeout)
            finally:   # every exit path: a renewed Codex login that never got back would void the stored one
                renewing = RENEWING_LOGIN.get(harness)
                if renewing:
                    renewed = home / renewing
                    updated = renewed.read_bytes() if renewed.is_file() else None
                    writeback = write_back(path, start, updated)
            seconds = round(time.monotonic() - clock, 1)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        out_text, err_text = stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
        outcome = OUTCOMES[harness](out_text)
        secrets = secrets_of(start, updated)
        row = {"task": task, "start_utc": began, "end_utc": utc_now(), "seconds": seconds,
               "exit_code": exit_code, **judge(outcome, exit_code, timed_out, err_text),
               "tool_calls": outcome.tool_calls, "model_seen": outcome.model_seen,
               "request_sha256": self.hashes[task], "stdout": scrub(out_text, secrets), "stderr": scrub(err_text, secrets)}
        if writeback is not None:
            row["login_writeback"] = writeback
        return row

    def ask(self, task: str) -> str:
        """Ask one task until it counts, fails TRIES times, or the account's limit is reached. Returns its status."""
        while status(task, read_results(self.out)) == "ask":
            if self.limit_reached:
                return "waiting"
            row = self.record(self.attempt(task))
            print(f"{task} {row['attempt']}: "
                  + (f"{row['minutes']:g} min" if row["counted"] else f"not counted ({row['reason']})"), flush=True)
        return status(task, read_results(self.out))

    def ask_all(self, tasks: list[str], workers: int) -> None:
        with ThreadPoolExecutor(max(1, workers)) as pool:
            list(pool.map(self.ask, tasks))


def read_task_file(path: Path) -> list[str]:
    names = []
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.append(line)
    return list(dict.fromkeys(names))


def describe(call: Call) -> str:
    """A command for --dry-run: the arguments, and the environment's names only."""
    return f"{shlex.join(call.argv)}  (env: {' '.join(sorted(call.env))}; home files: {' '.join(sorted(call.files)) or '-'})"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("model", help="a model file's name (models/MODEL.json)")
    parser.add_argument("--out", required=True, type=Path, help="the forecast folder (requests, results, seal)")
    parser.add_argument("--tasks", type=Path, help="task ids, one per line (default: every task in the manifest)")
    parser.add_argument("--workers", type=int, default=4, help="forecasts asked at once")
    parser.add_argument("--runs", type=Path, help="the runs folder: a task this model has a run folder of is refused")
    parser.add_argument("--dry-run", action="store_true", help="write the requests, print the commands, run nothing")
    parser.add_argument("--cli", type=Path, help="the CLI to run (default: the model file's pinned artifact)")
    args = parser.parse_args(argv)
    try:
        model = modelfile.load(args.model)
    except ValueError as error:
        parser.error(str(error))
    tasks = read_task_file(args.tasks) if args.tasks else task_list.task_ids()
    entries = {task: task_list.entry(task) for task in tasks}
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    with DirLock(out):
        requests = {task: build_request(task, entries[task], task_list.task_dir(task)) for task in tasks}
        hashes = write_requests(out, requests)
        rows = read_results(out)
        refused = ran_tasks(args.runs, model["name"], tasks) if args.runs else set()
        todo = [t for t in tasks if t not in refused and status(t, rows) == "ask"]
        print(f"{len(tasks)} tasks: {len(todo)} to ask, {sum(status(t, rows) == 'counted' for t in tasks)} counted, "
              f"{sum(status(t, rows) == 'missing' for t in tasks)} missing, {len(refused)} refused (already run)",
              flush=True)
        if args.dry_run:
            cli = str(args.cli or modelfile.artifact_path(model))
            for task in todo:
                call = CALLS[model["harness"]](model, cli, requests[task], Path("<home>"), Path("<empty folder>"), b"<login>")
                print(f"{task}: {describe(call)} < {out / 'requests' / (task + '.txt')}")
            return 0
        private.read_private(modelfile.login_path(model))     # stops here when it cannot be read
        for note in recover_homes(out, model):
            print(f"left by an earlier step: {note}", flush=True)
        cli = resolve_cli(model, args.cli, out)
        record = {"path": cli["path"], "artifact": cli["artifact"], "sha256": cli["sha256"],
                  "version": cli_version(cli, out / HOMES)}
        try:
            Asker(out, model, cli, requests, hashes).ask_all(todo, args.workers)
        finally:
            sealed = seal(out, model, refused, record)
            print(f"sealed {out / 'seal.json'}: {sealed['counts']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
