"""A benchmark that already ships Harbor tasks: check a task folder against its published digest, copy it, and take the
benchmark's own time allowance out of instruction.md. Used by harbor_index, tb_science and terminal_bench.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path

from adapters.common import fresh_folder, register
from agenttime100.clean import strip_time_limits

# The files Harbor publishes for a task (harbor/publisher/packager.py in Harbor 0.23). Copying exactly these keeps
# the copy equal to the Hub's task, and content_hash() reproduces the Hub's digest.
PUBLISHED_FILES = ("task.toml", "instruction.md", "README.md", "trajectory.json")
PUBLISHED_DIRS = ("environment", "tests", "solution", "steps")
IGNORED = re.compile(r"(^|/)(__pycache__|\.git)(/|$)|(^|/)\.DS_Store$|\.(pyc|swp|swo)$|~$")


def refuse_links(task_dir: Path) -> None:
    links = [p for p in task_dir.rglob("*") if p.is_symlink()]
    if links:
        raise SystemExit(f"{task_dir}: refusing a task folder with symlinks: {links[:3]}")


def published_files(task_dir: Path) -> list[Path]:
    def rel(p: Path) -> str:
        return p.relative_to(task_dir).as_posix()
    paths = [task_dir / name for name in PUBLISHED_FILES]
    for name in PUBLISHED_DIRS:
        paths += list((task_dir / name).rglob("*"))
    return sorted((p for p in paths if p.is_file() and not IGNORED.search(rel(p))), key=rel)


def content_hash(task_dir: Path) -> str:
    """Harbor's task digest: sha256 over 'relative path NUL file sha256 NEWLINE' for each published file, in order."""
    outer = hashlib.sha256()
    for f in published_files(task_dir):
        outer.update(f"{f.relative_to(task_dir).as_posix()}\0{hashlib.sha256(f.read_bytes()).hexdigest()}\n".encode())
    return outer.hexdigest()


def clean_instruction(text: str) -> tuple[str, list[str]]:
    """The instruction without the benchmark's time allowance, and the sentences removed.

    Works line by line, so whatever followed the allowance on its line keeps a line of its own instead of joining the
    paragraph above. A line that held only the allowance is dropped with the blank line before it."""
    kept: list[str] = []
    removed: list[str] = []
    for line in text.splitlines():
        new, gone = strip_time_limits(line)
        if gone:
            removed += gone
            new = new.strip()
            if not new:
                if kept and kept[-1].strip() == "":
                    kept.pop()
                continue
        kept.append(new)
    if not removed:
        return text, []
    return "\n".join(kept) + ("\n" if text.endswith("\n") else ""), removed


def install(source_dir: Path, task_id: str) -> dict:
    """Copy one task's published files to <tasks folder>/<task_id>, clean its instruction, register it. The instruction
    must carry exactly one allowance sentence, so a reworded allowance stops the build instead of reaching an agent."""
    source_dir = Path(source_dir)
    refuse_links(source_dir)
    dest = fresh_folder(task_id)
    for f in published_files(source_dir):
        target = dest / f.relative_to(source_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    instruction = dest / "instruction.md"
    text, removed = clean_instruction(instruction.read_text(encoding="utf-8"))
    if len(removed) != 1:
        raise SystemExit(f"{task_id}: expected one time-allowance sentence in instruction.md, removed {removed}")
    instruction.chmod(instruction.stat().st_mode | 0o200)
    instruction.write_text(text, encoding="utf-8")
    return register(task_id)


def fetch_git(url: str, commit: str, dest: Path) -> Path:
    """Check out `commit` of `url` at dest (downloaded once), and stop if dest is at any other commit or edited."""
    git = ["git", "-C", str(dest)]
    if not dest.exists():
        dest.mkdir(parents=True)
        subprocess.run(git + ["init", "-q"], check=True)
        subprocess.run(git + ["fetch", "-q", "--depth", "1", url, commit], check=True)
        subprocess.run(git + ["-c", "advice.detachedHead=false", "checkout", "-q", "FETCH_HEAD"], check=True)
    head = subprocess.run(git + ["rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    if head != commit:
        raise SystemExit(f"{dest} is at {head}, the pinned commit is {commit}")
    if subprocess.run(git + ["diff", "--quiet", "HEAD"]).returncode != 0:
        raise SystemExit(f"{dest} has local edits to tracked files; fetch it again")
    return dest
