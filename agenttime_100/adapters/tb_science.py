"""Terminal-Bench Science v0.1.0: seven tasks (tbsci-<name>).

    python -m adapters.tb_science

Downloads the repository at the pinned commit into sources/tb-science if it is not there, checks each task against the
digest the release's own dataset.toml publishes, copies the files Harbor publishes for it, and removes "You have 28800
seconds to complete this task." Every other file is left as it is, so limits on programs inside a task stay.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

from adapters.common import SOURCES, of_benchmark
from adapters.native import content_hash, fetch_git, install

REPO = "https://github.com/harbor-framework/terminal-bench-science"
COMMIT = "f81afac4f11048e77a15dfc8fb1dbfb897fea0ce"     # tag v0.1.0


def published_digests(source: Path) -> dict[str, str]:
    """name -> sha256 digest, from the release's dataset manifest."""
    manifest = tomllib.loads((source / "tasks" / "dataset.toml").read_text())
    return {t["name"].split("/", 1)[1]: t["digest"].removeprefix("sha256:") for t in manifest["tasks"]}


def find_task(source: Path, name: str) -> Path:
    found = [p.parent for p in (source / "tasks").glob(f"*/*/{name}/task.toml")]
    if len(found) != 1:
        raise SystemExit(f"{name}: expected one task folder under {source}/tasks/<domain>/<field>/, found {found}")
    return found[0]


def build(source: Path) -> list[str]:
    digests, done = published_digests(source), []
    for task in of_benchmark("terminal-bench-science"):
        folder = find_task(source, task["upstream_id"])
        if content_hash(folder) != digests.get(task["upstream_id"]):
            raise SystemExit(f"{task['id']}: files differ from the digest in dataset.toml")
        install(folder, task["id"])
        done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build(fetch_git(REPO, COMMIT, SOURCES / "tb-science")))
