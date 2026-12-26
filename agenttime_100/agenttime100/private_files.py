"""Reading and replacing the login files: regular files of yours with mode 0600, never shown and never in a job file.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import stat
import tempfile


def check_private(path: Path) -> None:
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid()
            or stat.S_IMODE(meta.st_mode) != 0o600 or not 0 < meta.st_size <= 1024 * 1024):
        raise ValueError("credential must be a single 0600 regular file owned by this user")


def read_private(path: Path) -> bytes:
    check_private(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != os.getuid()
                or stat.S_IMODE(meta.st_mode) != 0o600 or not 0 < meta.st_size <= 1024 * 1024):
            raise ValueError("private credential metadata changed")
        return os.read(fd, meta.st_size + 1)
    finally:
        os.close(fd)


# Labels in a login file that are ordinary words. Hiding them would blank the same words out of a run's saved outputs.
PLAIN_WORDS = {"consumer", "Bearer", "bearer"}


def secret_values(data: bytes) -> set[str]:
    """Register the complete file and JSON string values, except PLAIN_WORDS, with Harbor's scrubber."""
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise ValueError("credential must be UTF-8") from None
    result = {text, text.strip()}
    def visit(value, nested=True):
        if isinstance(value, str) and value:
            result.add(value)
            result.add(value.strip())
            if nested and value.lstrip()[:1] in "{[":       # a file kept as text inside a bundle of files
                try:
                    visit(json.loads(value), nested=False)
                except ValueError:
                    pass
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    try:
        visit(json.loads(text))
    except ValueError:
        pass  # Antigravity's native seed may be an opaque text token.
    return {value for value in result if value and value not in PLAIN_WORDS}


def replace_private(path: Path, data: bytes) -> None:
    """Atomic, durable writeback at the original path, never in the job tree."""
    check_private(path)
    fd, temporary = tempfile.mkstemp(prefix=".refresh-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
