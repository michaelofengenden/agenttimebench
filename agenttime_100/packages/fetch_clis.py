#!/usr/bin/env python3
"""Download every model file's pinned CLI into the packages folder, checked by its checksum.

    python -m packages.fetch_clis [MODEL ...]

For each model file whose cli has a url: download, compare the sha512 or sha256 with the model file's, then save the
file (or, with cli.extract, that one member of the tar archive) under the artifact name the model file resolves to,
read-only. cli.musl (its own url and checksum) is the same CLI for Alpine containers, saved beside it with -musl at the
end, where claude_code.py looks for it. A file already there is left alone, so models on the same CLI share it. DeepSeek
Harness, MiniMax Code and Mistral Vibe are built instead (build_dsh.sh, build_mcode.sh, build_vibe.sh). One line per
file.
"""
import argparse
import hashlib
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

from agenttime100 import modelfile, settings


def files(cli: dict) -> list:
    """[(file name, where it comes from and its checksum)] for a model file's cli."""
    return [(cli["artifact"], cli)] + ([(cli["artifact"] + "-musl", cli["musl"])] if cli.get("musl") else [])


def fetch(cli: dict, target: Path) -> str:
    if target.is_file():
        return "ok (already)"
    kind = "sha512" if cli.get("sha512") else "sha256"
    if not cli.get("url") or not cli.get(kind):
        return "MISSING: the model file has no url for it; build it"
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        part = Path(tmp) / "download"
        done = subprocess.run(["curl", "-fsSL", "--retry", "4", "-o", str(part), cli["url"]])
        if done.returncode != 0:
            return "FAILED: download"
        digest = hashlib.new(kind)
        with part.open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != cli[kind]:
            return f"FAILED: {kind} does not match the model file"
        if cli.get("extract"):
            with tarfile.open(part) as archive:
                member = archive.getmember(cli["extract"])
                if not member.isfile():
                    return "FAILED: cli.extract is not a plain file in the archive"
                source = archive.extractfile(member)
                out = Path(tmp) / "member"
                with out.open("wb") as f:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        f.write(block)
            part = out
            part.chmod(0o555)
        else:
            part.chmod(0o444)
        part.rename(target)
    return "ok"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("models", nargs="*", help="model files' names (default: all)")
    args = parser.parse_args(argv)
    settings.PACKAGES.mkdir(parents=True, exist_ok=True)
    failed = 0
    for name in args.models or modelfile.names():
        for file_name, cli in files(modelfile.load(name)["cli"]):
            result = fetch(cli, settings.PACKAGES / file_name)
            failed += not result.startswith("ok")
            print(f"{name}: {file_name} {result}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
