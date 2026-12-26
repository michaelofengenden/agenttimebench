"""Shared by every adapter: which tasks to build, and the manifest entry a built task gets.

An adapter writes one ordinary Harbor task folder (task.toml, instruction.md, environment/, tests/) under the tasks folder
and then calls register(), which refuses an instruction that is not, byte for byte, the one the benchmark ran (its sha256
is in tasks.json). The manifest is rewritten whole under .manifest.lock and swapped in with a rename, so adapters may run
side by side.

Run an adapter from the folder above this one: `python -m adapters.<name>`. Benchmark sources are downloaded data: the
adapters hash and copy them and never run anything from them.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil

from agenttime100 import settings, tasks

SOURCES = settings.ROOT / "sources"       # the downloaded benchmarks


def of_benchmark(benchmark: str) -> list[dict]:
    """The tasks.json entries of one benchmark, in order of id."""
    return sorted((t for t in tasks.published().values() if t["benchmark"] == benchmark), key=lambda t: t["id"])


def register(task_id: str) -> dict:
    """Check the task folder <tasks folder>/<task_id> against tasks.json and write its manifest entry."""
    directory, known = settings.tasks_root() / task_id, tasks.published()[task_id]
    for name in ("task.toml", "instruction.md"):
        if not (directory / name).is_file():
            raise SystemExit(f"{task_id}: {name} is missing from {directory}")
    found = hashlib.sha256((directory / "instruction.md").read_bytes()).hexdigest()
    if found != known["instruction_sha256"]:
        raise SystemExit(f"{task_id}: instruction.md is not the one the benchmark ran (sha256 {found})")
    entry = {"dir": task_id, "benchmark": known["benchmark"], "closed_book": known["closed_book"],
             "instruction_sha256": found}
    with open(settings.tasks_root() / ".manifest.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        manifest = {**tasks.manifest(), task_id: entry}
        temporary = tasks.manifest_path().with_name("manifest.json.tmp")
        temporary.write_text(json.dumps(dict(sorted(manifest.items())), indent=1) + "\n")
        os.replace(temporary, tasks.manifest_path())
    return entry


def fresh_folder(task_id: str) -> Path:
    """Where the task's folder goes: nothing is there yet, its parent is."""
    target = settings.tasks_root() / task_id
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        shutil.rmtree(target)
    return target
