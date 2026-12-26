"""Harbor Index 1.0: ten tasks (hindex-<name>), one per source benchmark.

    python -m adapters.harbor_index

Downloads harbor-index/harbor-index-1.0 from the Harbor Hub at the pinned dataset digest into sources/harbor-index if it
is not there (with Harbor's own `harbor download`, which only fetches files), checks each task against its digest in
tasks.json, copies it, and removes "You have up to 20 minutes (1200 seconds) to complete this task." or its like.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from adapters.common import SOURCES, of_benchmark
from adapters.native import content_hash, install

DATASET = "harbor-index/harbor-index-1.0"
DIGEST = "9d4514cb93f6fafd9cf8ff352c784495ab675176c7f09671db523bd19b663584"     # version 1.0.0, revision 1


def fetch(dest: Path) -> Path:
    """The dataset's task folders, downloaded once."""
    folder = dest / DATASET.split("/")[1]
    if not folder.exists():
        subprocess.run(["harbor", "download", f"{DATASET}@sha256:{DIGEST}", "--output-dir", str(dest), "--export"],
                       check=True, stdin=subprocess.DEVNULL)
    return folder


def build(folder: Path) -> list[str]:
    done = []
    for task in of_benchmark("harbor-index"):
        source = folder / task["upstream_id"]
        if content_hash(source) != task["upstream_digest"].removeprefix("sha256:"):
            raise SystemExit(f"{task['id']}: files differ from the pinned digest {task['upstream_digest']}")
        install(source, task["id"])
        done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build(fetch(SOURCES / "harbor-index")))
