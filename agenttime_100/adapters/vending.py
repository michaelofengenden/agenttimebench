"""Prosus Vending Bench: three tasks (vending-seed1 to vending-seed3), one per random seed of the standard world.

    python -m adapters.vending

The benchmark already ships one Harbor task (tasks/vending-bench): the simulator runs as an MCP sidecar (sim-server) and
the agent plays through the benchmark's own 22 business tools, declared in task.toml. Each seed is a copy of that task
with three changes:
  1. environment/docker-compose.yaml: every simulator setting the host could pass in (${VENDING_*:-}) becomes a
     fixed value: the seed, VENDING_SUPPLIER_LLM "0" (templated supplier replies, no model), and "" (the
     config.toml default, the standard 30-simulated-day world) for the rest.
  2. tests/Dockerfile is added: Harbor 0.23.0 builds a separate verifier from tests/, and the benchmark has none.
  3. task.toml: a per-seed name and the seed in [metadata].
Instruction, simulator, grader (tests/test.sh, the sealed-score collect hook) and reference solution are unchanged. The
reward is the final bank balance in euros if the run completed, else 0.
"""
from __future__ import annotations

from pathlib import Path
import re
import shutil

from adapters.common import SOURCES, fresh_folder, of_benchmark, register
from adapters.native import fetch_git

REPO = "https://github.com/ProsusAI/vending-bench"
COMMIT = "08c5a42a24bedf40fbabee03748ac77ad0e600df"
TASK_SUBDIR = Path("tasks") / "vending-bench"
UBUNTU = "ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391"
HOST_VALUE = re.compile(r'"\$\{(VENDING_[A-Z_]+):-\}"')
ORIGINAL_NAME = 'name = "prosus/prosus-vending-bench"'

VERIFIER_DOCKERFILE = f"""# Added by AgentTime: Harbor 0.23.0 builds the separate verifier from tests/. Same tools test.sh installs itself.
FROM {UBUNTU}
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl python3 \\
    && rm -rf /var/lib/apt/lists/*
COPY . /tests/
RUN chmod +x /tests/test.sh
"""


def fixed_compose(text: str, seed: int) -> str:
    """The benchmark's compose file with every host-supplied simulator setting replaced by a fixed value."""
    fixed = {"VENDING_SEED": str(seed), "VENDING_SUPPLIER_LLM": "0"}
    names = HOST_VALUE.findall(text)
    if "VENDING_SEED" not in names or "VENDING_SUPPLIER_LLM" not in names:
        raise SystemExit("the Vending Bench compose file has changed shape; read it before building")
    text = HOST_VALUE.sub(lambda m: f'"{fixed.get(m.group(1), "")}"', text)
    if "${" in text:
        raise SystemExit("the Vending Bench compose file still takes a value from the host")
    return text


def fixed_toml(text: str, seed: int) -> str:
    if ORIGINAL_NAME not in text or "\n[metadata]\n" not in text:
        raise SystemExit("the Vending Bench task.toml has changed shape; read it before building")
    text = text.replace(ORIGINAL_NAME, f'name = "agenttime/vending-seed{seed}"')
    return text.replace("\n[metadata]\n", f'\n[metadata]\nagenttime_seed = {seed}\nsource_commit = "{COMMIT}"\n', 1)


def write_task(seed: int, source: Path, out: Path) -> Path:
    shutil.copytree(source / TASK_SUBDIR, out, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))
    compose = out / "environment" / "docker-compose.yaml"
    compose.write_text(fixed_compose(compose.read_text(), seed))
    toml = out / "task.toml"
    toml.write_text(fixed_toml(toml.read_text(), seed))
    if (out / "tests" / "Dockerfile").exists():
        raise SystemExit("the benchmark now ships tests/Dockerfile; read it before replacing it")
    (out / "tests" / "Dockerfile").write_text(VERIFIER_DOCKERFILE)
    return out


def build(source: Path) -> list[str]:
    done = []
    for task in of_benchmark("vending-bench"):
        write_task(task["seed"], source, fresh_folder(task["id"]))
        register(task["id"])
        done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build(fetch_git(REPO, COMMIT, SOURCES / "vending-bench")))
