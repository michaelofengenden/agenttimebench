"""Where things are kept on the machine that runs the benchmark. Each folder can be set with an environment variable."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _folder(variable: str, default: Path) -> Path:
    return Path(os.environ.get(variable) or default).expanduser()


# The login files, <maker>/<file name> (modelfile.HARNESSES), each a regular file of yours with mode 0600.
PRIVATE = _folder("AGENTTIME_PRIVATE", Path("~/.agenttime/private"))
# The pinned CLIs and packages that go into the task containers (packages/).
PACKAGES = _folder("AGENTTIME_PACKAGES", Path("~/.agenttime/packages"))


def tasks_root() -> Path:
    """The Harbor task folders and their manifest.json (adapters/common.py writes both)."""
    return _folder("AGENTTIME_TASKS_ROOT", ROOT / "tasks")
