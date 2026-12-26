"""One run, laid out for Harbor: a copy of the task folder with the run's own instruction, and a job.json.

natural = the task's own instruction (its adapter already took the benchmark's time limits out), no time asked for, cut
silently at 6 hours. short and long = the same instruction, two newlines and the time sentence (rules.py), from the
agent's own natural runtime N: N/4 cut silently at 6 hours, 4N cut silently 30 minutes past the request. Harbor's own
agent timeout sits just past the cut, so it only ever ends a run that hangs.

The agent class gets closed_book (from the task manifest: its web tools are then off) and retrospection (true only for a
natural run) as keyword arguments. Start a staged run with

    harbor run --config OUT/job.json --yes --quiet
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import tomllib

from harbor.models.task.task import strip_canary

from . import modelfile, models, retrospection, rules
from .tasks import entry, task_dir, task_ids

HERE = Path(__file__).resolve().parent
ARMS = ("natural", "short", "long")
HARBOR_VERSION = "0.23.0"
SETUP_TIMEOUT_SEC = 900               # CLI install (untimed), Harbor's default is 360
HARBOR_MARGIN_SEC = 60                # a timed run's Harbor timeout sits this far past the cut; a natural run's sits
                                      # retrospection.HARBOR_PAST_CUT_SEC past it: room for the recall questions


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def code_hashes() -> dict[str, str]:
    """sha256 of every file of this package, for the run's receipt."""
    return {path.relative_to(HERE).as_posix(): sha(path.read_bytes())
            for path in sorted(HERE.rglob("*")) if path.suffix in (".py", ".mjs")}


def run_plan(task: str, arm: str, natural_s=None) -> dict:
    """One run's request and hidden cut. natural_s (N, seconds) is required for the timed arms."""
    if arm not in ARMS:
        raise SystemExit(f"{task}: the arm must be one of {ARMS}")
    plan = {"task": task, "arm": arm, "benchmark": entry(task)["benchmark"]}
    if arm == "natural":
        backstop = rules.NATURAL_CAP_S
        return {**plan, "requested_seconds": None, "duration": None, "sentence": None, "n_s": None,
                "natural_seconds": None, "backstop_sec": backstop,
                "harbor_agent_timeout_sec": backstop + retrospection.HARBOR_PAST_CUT_SEC}
    if natural_s is None:
        raise SystemExit(f"{task}: a {arm} run needs --natural-seconds, the agent's own natural runtime")
    try:
        natural = float(natural_s)
        requests = rules.requests_for(natural)
    except (TypeError, ValueError) as error:
        raise SystemExit(f"{task}: {error}") from None
    request = requests[f"{arm}_s"]
    backstop = rules.cut_s(arm, request)
    return {**plan, "requested_seconds": request, "duration": rules.duration_words(request),
            "sentence": rules.sentence(request), "n_s": requests["n_s"], "natural_seconds": natural,
            "backstop_sec": backstop, "harbor_agent_timeout_sec": backstop + HARBOR_MARGIN_SEC}


def plan() -> None:
    print("task\tbenchmark\tnatural_cut_s")
    for task in task_ids():
        row = run_plan(task, "natural")
        print(f"{task}\t{row['benchmark']}\t{row['backstop_sec']}")


def stage(task: str, agent: str, arm: str, out, natural_s=None, folder=None) -> Path:
    """Write OUT/task, OUT/job.json and OUT/stage.json (the run's receipt); the job file's path."""
    try:
        model = modelfile.load(agent)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    manifest = entry(task)
    source = Path(folder) if folder else task_dir(task)
    out = Path(out).resolve()
    if out.exists():
        raise SystemExit(f"{out} exists; every run gets a fresh directory")
    row = run_plan(task, arm, natural_s)
    agent_config = tomllib.loads((source / "task.toml").read_text()).get("agent", {})
    # A task whose agent phase is offline still lets the CLI reach its own model API, and nothing else.
    allowlist = model["api_hosts"] if agent_config.get("network_mode") in ("no-network", "allowlist") else None
    native = (source / "instruction.md").read_bytes()
    if sha(native) != manifest["instruction_sha256"] or b"\r" in native:
        raise SystemExit("instruction.md is not the instruction registered in the task manifest")
    class_name = modelfile.class_name(agent)
    agent_class = getattr(models, class_name)
    natural = arm == "natural"
    text = native.decode("utf-8")
    try:
        staged = text if natural else rules.timed_instruction(text, row["requested_seconds"])
    except ValueError as error:
        raise SystemExit(f"{task}: {error}") from None
    # What Harbor delivers: instruction.md with its leading canary lines dropped.
    delivered = strip_canary(staged)
    if delivered != strip_canary(text) + ("" if natural else "\n\n" + row["sentence"]):
        raise SystemExit("Harbor would change the staged instruction beyond its canary line")
    closed_book = bool(manifest["closed_book"])
    shutil.copytree(source, out / "task")
    (out / "task" / "instruction.md").write_bytes(staged.encode("utf-8"))
    job = {
        "job_name": f"{agent}-{task}-{arm}",
        "jobs_dir": str(out / "jobs"),
        "n_attempts": 1, "n_concurrent_trials": 1, "retry": {"max_retries": 0},
        "timeout_multiplier": 1, "agent_timeout_multiplier": 1,
        "environment": {"type": "docker", "delete": True},
        "verifier": {"disable": False},
        "tasks": [{"path": str(out / "task")}],
        "agents": [{
            "import_path": f"{models.__name__}:{class_name}", "model_name": agent_class.MODEL,
            # a harness that waits out a usage limit gets room for the wait
            "override_timeout_sec": row["harbor_agent_timeout_sec"] + getattr(agent_class, "USAGE_WAIT_SEC", 0),
            "override_setup_timeout_sec": SETUP_TIMEOUT_SEC,
            "kwargs": {"version": agent_class.CLI_VERSION, "reasoning_effort": agent_class.EFFORT,
                       "backstop_sec": row["backstop_sec"], "process_policy": agent_class.PROCESS_POLICY,
                       "closed_book": closed_book, "retrospection": natural},
            "env": models.job_env(agent),
            **({"extra_allowed_hosts": allowlist} if allowlist else {}),
        }],
    }
    receipt = {**row, "agent": agent, "agent_label": model["label"], "model": agent_class.MODEL,
               "effort": agent_class.EFFORT, "cli_version": agent_class.CLI_VERSION, "harbor_version": HARBOR_VERSION,
               "manifest_instruction_sha256": manifest["instruction_sha256"],
               "staged_instruction_sha256": sha(staged.encode()), "delivered_instruction_sha256": sha(delivered.encode()),
               "closed_book": closed_book, "retrospection": natural, "agent_api_allowlist": allowlist,
               "model_file_sha256": sha((modelfile.MODELS_DIR / f"{agent}.json").read_bytes()),
               "code_sha256": code_hashes()}
    (out / "job.json").write_text(json.dumps(job, indent=2) + "\n")
    (out / "stage.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    return out / "job.json"
