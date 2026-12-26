"""Terminal-Bench 4.1: eleven tasks (terminal-02 to terminal-16).

    python -m adapters.terminal_bench

Downloads the release at the pinned commit into sources/terminal-bench if it is not there. A task folder is the release's
environment/, tests/ and task.toml, and its instruction.md without "You have 28800 seconds to complete this task." The
reference solution stays out of the folder.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from adapters.common import SOURCES, fresh_folder, of_benchmark, register
from adapters.native import fetch_git

REPO = "https://github.com/harbor-framework/terminal-bench"
COMMIT = "4070d6cef56a7d20cb5dc98d5e10ada88a6b9440"     # tag v4.1.0
LIMIT = re.compile(r"You have \d+ seconds to complete this task\.")


def build(source: Path) -> list[str]:
    done = []
    for task in of_benchmark("terminal-bench"):
        folder, target = source / "tasks" / task["upstream_id"], fresh_folder(task["id"])
        for part in ("environment", "tests"):
            shutil.copytree(folder / part, target / part, symlinks=True)
        shutil.copyfile(folder / "task.toml", target / "task.toml")
        (target / "instruction.md").write_text(LIMIT.sub("", (folder / "instruction.md").read_text()))
        register(task["id"])
        done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build(fetch_git(REPO, COMMIT, SOURCES / "terminal-bench")))
