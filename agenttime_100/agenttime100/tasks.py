"""The tasks: tasks.json (which ones, from where) and the folders built from them.

tasks.json at the top of this package lists the 100 tasks and never changes. manifest.json in the tasks folder
(settings.tasks_root) lists the ones built on this machine; the adapters write it (adapters/common.py). An entry has dir
(relative to the tasks folder), benchmark, closed_book and instruction_sha256.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import settings


def published() -> dict[str, dict]:
    """{task id: its entry in tasks.json}."""
    return {task["id"]: task for task in json.loads((settings.ROOT / "tasks.json").read_text())["tasks"]}


def manifest_path() -> Path:
    return settings.tasks_root() / "manifest.json"


def manifest() -> dict:
    path = manifest_path()
    return json.loads(path.read_text()) if path.exists() else {}


def task_ids() -> list[str]:
    return sorted(manifest())


def entry(task: str) -> dict:
    row = manifest().get(task)
    if row is None:
        raise SystemExit(f"{task}: not in the task manifest {manifest_path()}; build it first (adapters/)")
    return row


def task_dir(task: str) -> Path:
    return settings.tasks_root() / entry(task)["dir"]
