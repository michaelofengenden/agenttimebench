"""Model files: everything a new model in a known harness needs, as one JSON file in models/.

A new model that runs in a harness this package already drives (Claude Code, Codex, Antigravity, DeepSeek Harness, Muse
Code, MiniMax Code, Mistral Vibe) is added by writing models/<name>.json; no code changes. The file's name is the agent's
name in run folders and records.

    {"name": "gpt-6-3-astra",              same as the file name: lowercase letters, digits, hyphens
     "label": "GPT-6.3 Astra (max)",       as shown in reports
     "harness": "codex",                   claude-code | codex | antigravity | deepseek-harness |
                                           muse-code | minimax-code | mistral-vibe
     "model": "gpt-6.3-astra",             the model id Harbor is given
     "cli_model": "gpt-6.3-astra",         optional: the id on the CLI's own --model flag (default: model without "x/")
     "effort": "max",
     "cli": {"version": "0.177.1",         the pinned CLI
             "url": "...", "sha512": "<hex>",     optional: where packages/fetch_clis.py downloads it and its checksum
                                                  (or "sha256")
             "musl": {"url": "...", "sha256": "<hex>"},   optional, Claude Code: its build for Alpine containers
             "extract": "antigravity",            optional: the one file to take out of a downloaded tar archive
             "artifact": "..."},                  optional: its file name in the packages folder
     "flags": {}}                          optional; per-model settings a harness class may read

Pure Python: no Harbor, no login file is opened here.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from . import settings

MODELS_DIR = settings.ROOT / "models"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
OPENROUTER = {"login": "openrouter/api-key", "api_hosts": ["openrouter.ai"]}
# harness -> the agent class a model file's class is made from, the login file under the private folder, the pinned CLI's
# file in the packages folder, and the hosts the CLI needs when a task's agent phase has no network.
HARNESSES = {
    "claude-code": {"module": "claude_code", "base": "TimedClaudeCode", "login": "anthropic/claude-oauth-token",
                    "artifact": "claude-{version}-linux-x64", "api_hosts": ["api.anthropic.com"]},
    "codex": {"module": "codex", "base": "TimedCodex", "login": "openai/codex-auth.json",
              "artifact": "codex-{version}-linux-x64.tgz", "api_hosts": ["chatgpt.com", "auth.openai.com"]},
    "antigravity": {"module": "antigravity", "base": "TimedAntigravity", "login": "google/antigravity-oauth-token",
                    "artifact": "agy-{version}-linux-amd64",
                    "api_hosts": ["cloudcode-pa.googleapis.com", "daily-cloudcode-pa.googleapis.com",
                                  "oauth2.googleapis.com", "www.googleapis.com", "lh3.googleusercontent.com"]},
    "deepseek-harness": {"module": "dsh", "base": "TimedDsh", "artifact": "dsh-{version}-linux-x64.tar.gz", **OPENROUTER},
    "muse-code": {"module": "muse", "base": "TimedMuseCode", "artifact": "muse-{version}-linux-x64", **OPENROUTER},
    "minimax-code": {"module": "mcode", "base": "TimedMiniMaxCode", "artifact": "mcode-{version}-linux-x64.tar.gz",
                     **OPENROUTER},
    "mistral-vibe": {"module": "vibe", "base": "TimedMistralVibe", "artifact": "vibe-{version}-linux-x64.tar.gz",
                     **OPENROUTER},
}
KEYS = {"name", "label", "harness", "model", "cli_model", "effort", "cli", "flags"}


def names(folder: Path | None = None) -> list[str]:
    """Every model file's name, sorted."""
    return sorted(p.stem for p in (folder or MODELS_DIR).glob("*.json"))


def check(data: dict, name: str) -> dict:
    """The model file's content with every default filled in; ValueError says what is wrong."""
    def bad(why):
        return ValueError(f"models/{name}.json: {why}")
    if not isinstance(data, dict):
        raise bad("not a JSON object")
    if set(data) - KEYS:
        raise bad(f"unknown keys {sorted(set(data) - KEYS)}")
    if not NAME.fullmatch(name) or data.get("name") != name:
        raise bad("name must equal the file name (lowercase letters, digits and hyphens)")
    harness = data.get("harness")
    if harness not in HARNESSES:
        raise bad(f"harness must be one of {sorted(HARNESSES)}")
    for key in ("model", "effort"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise bad(f"{key} is missing")
    cli = data.get("cli")
    if not isinstance(cli, dict) or not re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,39}", str(cli.get("version", ""))):
        raise bad("cli.version is missing")
    known = HARNESSES[harness]
    return {
        "name": name, "label": data.get("label") or name, "harness": harness, "model": data["model"],
        "cli_model": data.get("cli_model") or data["model"].rsplit("/", 1)[-1], "effort": data["effort"],
        "cli": {**cli, "version": str(cli["version"]),
                "artifact": cli.get("artifact") or known["artifact"].format(version=cli["version"])},
        "flags": dict(data.get("flags") or {}), "login": known["login"], "api_hosts": list(known["api_hosts"]),
        "module": known["module"], "base": known["base"],
    }


def load(name: str, folder: Path | None = None) -> dict:
    if not NAME.fullmatch(name):
        raise ValueError(f"{name!r} is not a model name")
    path = (folder or MODELS_DIR) / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"no model file {path}")
    try:
        data = json.loads(path.read_text())
    except ValueError as error:
        raise ValueError(f"models/{name}.json does not parse: {error}") from None
    return check(data, name)


def class_name(name: str) -> str:
    """The Python name of the model's agent class: gpt-6-3-astra -> Model_gpt_6_3_astra."""
    return "Model_" + name.replace("-", "_")


def login_path(model: dict) -> Path:
    return settings.PRIVATE / model["login"]


def artifact_path(model: dict) -> Path:
    return settings.PACKAGES / model["cli"]["artifact"]
