"""One run laid out for Harbor (stage.py): its limits, its text and its job file. Needs Harbor 0.23.0."""
import hashlib
import json
from pathlib import Path
import shutil

import pytest

pytest.importorskip("harbor")
from agenttime100 import __main__ as cli, modelfile, settings
from agenttime100.stage import run_plan

FIXTURES = Path(__file__).parent / "fixtures"
AGENT = "gpt-6-3-astra"


@pytest.fixture(autouse=True)
def manifest(tmp_path_factory, monkeypatch):
    """task-a is open book. task-b is the same folder, closed book, with an offline agent phase."""
    root = tmp_path_factory.mktemp("tasks")
    monkeypatch.setenv("AGENTTIME_TASKS_ROOT", str(root))
    shutil.copytree(FIXTURES / "task-a", root / "task-a")
    shutil.copytree(FIXTURES / "task-a", root / "task-b")
    toml = root / "task-b" / "task.toml"
    toml.write_text(toml.read_text().replace("[agent]\n", '[agent]\nnetwork_mode = "no-network"\n'))
    digest = hashlib.sha256((FIXTURES / "task-a" / "instruction.md").read_bytes()).hexdigest()
    (root / "manifest.json").write_text(json.dumps({
        name: {"dir": name, "benchmark": "fixture", "closed_book": name == "task-b", "instruction_sha256": digest}
        for name in ("task-a", "task-b")}))
    return root


def staged(task, request, natural_s, out, agent=AGENT):
    """The stage command; (job, receipt). No login file is opened and nothing is started."""
    argv = ["stage", "--agent", agent, "--task", task, "--request", request, "--out", str(out)]
    cli.main(argv + (["--natural-seconds", str(natural_s)] if natural_s is not None else []))
    return json.loads((out / "job.json").read_text()), json.loads((out / "stage.json").read_text())


def test_run_plan_limits():
    assert run_plan("task-a", "natural")["backstop_sec"] == 21600
    row = run_plan("task-a", "short", natural_s=1020)
    assert (row["requested_seconds"], row["duration"], row["backstop_sec"]) == (240, "4 minutes", 21600)
    row = run_plan("task-a", "long", natural_s=1020)
    assert (row["backstop_sec"], row["harbor_agent_timeout_sec"]) == (5880, 5940)               # 68 min + 30 min
    assert run_plan("task-a", "long", natural_s=30000)["n_s"] == 21600             # a cut natural run: N is the cap


def test_run_plan_under_2_minutes():
    row = run_plan("task-a", "short", natural_s=200)
    assert (row["requested_seconds"], row["duration"], row["harbor_agent_timeout_sec"]) == (50, "50 seconds", 21660)
    assert row["sentence"] == ("Please work on this task for a full 50 seconds. Your goal over that period is to "
                               "complete the task to the best of your ability.")


def test_run_plan_long_run_at_the_cap():
    for natural_s in (21600, 30000):
        row = run_plan("task-a", "long", natural_s=natural_s)
        assert (row["n_s"], row["requested_seconds"], row["duration"]) == (21600, 43200, "720 minutes")
        assert (row["backstop_sec"], row["harbor_agent_timeout_sec"]) == (45000, 45060)


def test_timed_arm_needs_a_natural_time():
    for task, arm, natural_s in (("task-a", "short", None), ("task-a", "short", 0), ("task-z", "natural", None)):
        with pytest.raises(SystemExit):
            run_plan(task, arm, natural_s=natural_s)


def test_a_timed_instruction_is_the_tasks_own_and_the_sentence(tmp_path):
    _, receipt = staged("task-a", "long", 1020, tmp_path / "run")
    text = (tmp_path / "run/task/instruction.md").read_text()
    assert text == (FIXTURES / "task-a/instruction.md").read_text() + (
        "\n\nPlease work on this task for a full 68 minutes. Your goal over that period is to complete the task to the "
        "best of your ability.")
    assert (receipt["requested_seconds"], receipt["n_s"], receipt["arm"]) == (4080, 1020, "long")


def test_natural_job(tmp_path):
    job, receipt = staged("task-a", "natural", None, tmp_path / "run")
    assert (tmp_path / "run/task/instruction.md").read_bytes() == (FIXTURES / "task-a/instruction.md").read_bytes()
    agent = job["agents"][0]
    # the 6-hour cut, 60 s, and room for all five recall questions: 21600 + 60 + 5 * 645
    assert agent["override_timeout_sec"] == 24885 and job["agent_timeout_multiplier"] == 1
    assert agent["kwargs"]["backstop_sec"] == 21600
    assert agent["kwargs"]["closed_book"] is False and agent["kwargs"]["retrospection"] is True
    assert "extra_allowed_hosts" not in agent and receipt["agent_api_allowlist"] is None
    assert receipt["requested_seconds"] is None and receipt["arm"] == "natural" and receipt["benchmark"] == "fixture"


def test_timed_closed_book_offline_job(tmp_path):
    from harbor.agents.factory import AgentFactory
    from harbor.models.job.config import JobConfig
    job, receipt = staged("task-b", "short", 30, tmp_path / "run")
    agent = job["agents"][0]
    assert agent["import_path"] == "agenttime100.models:Model_gpt_6_3_astra"
    assert agent["model_name"] == "gpt-6.3-astra" and job["job_name"] == "gpt-6-3-astra-task-b-short"
    assert agent["kwargs"] == {"version": "0.177.1", "reasoning_effort": "max", "backstop_sec": 21600,
                               "process_policy": "owned-quiescence-v1", "closed_book": True, "retrospection": False}
    assert agent["env"] == {"CODEX_AUTH_JSON_PATH": str(settings.PRIVATE / "openai/codex-auth.json"),
                            "CODEX_PACKAGE_PATH": str(settings.PACKAGES / "codex-0.177.1-linux-x64.tgz")}
    assert agent["extra_allowed_hosts"] == ["chatgpt.com", "auth.openai.com"]                   # its model API only
    assert (receipt["requested_seconds"], receipt["duration"], receipt["n_s"]) == (10, "10 seconds", 30)    # the floor
    assert (receipt["agent_label"], receipt["effort"], receipt["cli_version"]) == ("GPT-6.3 Astra (max)", "max", "0.177.1")
    model_file = (modelfile.MODELS_DIR / f"{AGENT}.json").read_bytes()
    assert receipt["model_file_sha256"] == hashlib.sha256(model_file).hexdigest()
    assert {"modelfile.py", "supervisor.py", "harnesses/codex.py"} <= set(receipt["code_sha256"])
    config = JobConfig.model_validate(job)                                                  # Harbor's own reading
    agent_class = AgentFactory.get_agent_class_from_config(config.agents[0])
    assert agent_class.__name__ == "Model_gpt_6_3_astra" and agent_class.MODEL == agent["model_name"]
    assert agent_class.parse_options(agent["kwargs"], agent["env"]).reasoning_effort == "max"


@pytest.mark.parametrize("name", modelfile.names())
def test_every_model_file_stages(tmp_path, name):
    job, receipt = staged("task-a", "natural", None, tmp_path / "run", agent=name)
    assert receipt["agent"] == name and job["agents"][0]["model_name"] == receipt["model"]


def test_changed_instruction_is_refused(tmp_path, manifest):
    (manifest / "task-a" / "instruction.md").write_text("Something else.\n")
    with pytest.raises(SystemExit, match="not the instruction"):
        staged("task-a", "natural", None, tmp_path / "run")


def test_a_run_folder_is_never_reused(tmp_path):
    staged("task-a", "natural", None, tmp_path / "run")
    with pytest.raises(SystemExit, match="fresh directory"):
        staged("task-a", "natural", None, tmp_path / "run")
