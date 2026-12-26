"""The 16 GPQA Diamond, Humanity's Last Exam and BrowseComp questions as plain Harbor tasks (gpqa-04, hle-12,
browsecomp-06).

    python -m adapters.questions.build          (needs the files data.py lists, and pyarrow for HLE)

- instruction.md is the benchmark's own question prompt: GPQA's with its four choices in the order this benchmark used
  (the one whose text has the sha256 in tasks.json), HLE's question as it is, BrowseComp's QUERY_TEMPLATE.
- Two HLE questions (hle-07, hle-19) come with an image. It goes to /app/question.png and the instruction gains one line
  naming it.
- environment/Dockerfile: plain ubuntu:24.04 with python3 (for tests/answer.py) and the CA bundle.
- tests/test.sh saves the agent's final message as /logs/verifier/answer.txt and writes reward 0. Grading happens
  afterwards (judge.py), against answers that never enter a task folder.
- [agent] network_mode: "no-network" for GPQA and HLE (closed book; the stage step still lets the CLI reach its own
  model API), "public" for BrowseComp (live web).
"""
from __future__ import annotations

import base64
import hashlib
from itertools import permutations
import json
from pathlib import Path
import shutil

from adapters.common import fresh_folder, of_benchmark, register
from adapters.questions import data

IMAGE_PATH = "/app/question.png"
IMAGE_LINE = f"\n\nImage material: {IMAGE_PATH}"
BENCHMARKS = {"gpqa": "gpqa-diamond", "hle": "humanitys-last-exam", "browsecomp": "browsecomp"}
NETWORK = {"gpqa-diamond": "no-network", "humanitys-last-exam": "no-network", "browsecomp": "public"}
GPQA_PREFIX = "What is the correct answer to this question: "
GPQA_SUFFIX = '\n\nFormat your response as follows: "The correct answer is (insert answer here)"'
GPQA_OPTIONS = ("Correct Answer", "Incorrect Answer 1", "Incorrect Answer 2", "Incorrect Answer 3")
AGENT_TIMEOUT_SEC = 10800.0      # the stage step sets Harbor's real agent timeout per run
DOCKERFILE = """FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
"""
TEST_SH = """#!/bin/bash
# Grading happens after the run (adapters/questions/judge.py). Here the agent's final message is only saved.
mkdir -p /logs/verifier
echo 0 > /logs/verifier/reward.txt
python3 /tests/answer.py /logs/agent /logs/verifier/answer.txt || true
exit 0
"""


def gpqa_text(row: dict, order) -> str:
    choices = "\n".join(f"({label}) {option}" for label, option in zip("ABCD", order))
    return f"{GPQA_PREFIX}{row['Question']}\n\nChoices:\n{choices}{GPQA_SUFFIX}"


def question(task: dict) -> tuple[str, bytes | None]:
    """(instruction, image or None) of one tasks.json entry."""
    if task["benchmark"] == "gpqa-diamond":
        row = data.gpqa_row(task["upstream_id"])
        texts = [gpqa_text(row, order) for order in permutations([row[k] for k in GPQA_OPTIONS])]
        found = [t for t in texts if hashlib.sha256(t.encode()).hexdigest() == task["instruction_sha256"]]
        if len(found) != 1:
            raise SystemExit(f"{task['id']}: no order of the choices gives the instruction this benchmark used")
        return found[0], None
    if task["benchmark"] == "browsecomp":
        return data.prompt("browsecomp_eval.py", "QUERY_TEMPLATE").format(
            Question=data.browsecomp_row(task["upstream_id"])[0]), None
    row = data.hle_row(task["upstream_id"])
    if not row["image"]:
        return row["question"], None
    head, encoded = row["image"].split(",", 1)
    if head != "data:image/png;base64":
        raise SystemExit(f"{task['id']}: the image is not a PNG")
    return row["question"] + IMAGE_LINE, base64.b64decode(encoded, validate=True)


def task_toml(task: dict) -> str:
    return "\n".join(['schema_version = "1.4"', "", "[task]", f"name = {json.dumps('agenttime/' + task['id'])}",
                      f"description = {json.dumps(task['benchmark'] + ' question, wrapped as a plain Harbor task')}",
                      "", "[metadata]", f"benchmark = {json.dumps(task['benchmark'])}",
                      f"upstream_id = {json.dumps(task['upstream_id'])}",
                      "", "[agent]", f"timeout_sec = {AGENT_TIMEOUT_SEC}",
                      f"network_mode = {json.dumps(NETWORK[task['benchmark']])}", "", "[verifier]", "timeout_sec = 120.0",
                      "", "[environment]", "build_timeout_sec = 900.0", "cpus = 2", "memory_mb = 8192",
                      "storage_mb = 10240", ""])


def write_folder(target: Path, task: dict, text: str, image: bytes | None) -> None:
    (target / "environment").mkdir(parents=True)
    (target / "tests").mkdir()
    (target / "instruction.md").write_bytes(text.encode("utf-8"))
    dockerfile = DOCKERFILE
    if image is not None:
        (target / "environment" / "question.png").write_bytes(image)
        dockerfile += f"COPY question.png {IMAGE_PATH}\n"
    (target / "environment" / "Dockerfile").write_text(dockerfile)
    (target / "tests" / "test.sh").write_text(TEST_SH)
    (target / "tests" / "test.sh").chmod(0o755)
    shutil.copyfile(Path(__file__).with_name("answer.py"), target / "tests" / "answer.py")
    (target / "task.toml").write_text(task_toml(task))


def build(benchmarks=tuple(BENCHMARKS.values())) -> list[str]:
    done = []
    for benchmark in benchmarks:
        for task in of_benchmark(benchmark):
            write_folder(fresh_folder(task["id"]), task, *question(task))
            register(task["id"])
            done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build())
