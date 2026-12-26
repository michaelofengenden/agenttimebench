"""The adapters on tiny made-up benchmark folders: what is copied, what is taken out of the text, what is refused.

Nothing here runs Docker or any benchmark code, or needs a download.
"""
import hashlib
import json
import tomllib

import pytest

from adapters import common, harbor_index, tb_science, terminal_bench, vending, webarena_verified
from adapters.native import clean_instruction, content_hash, install
from adapters.questions import build as questions
from agenttime100 import tasks as task_list

TB_TAIL = "You have 28800 seconds to complete this task. Do not cheat by using online solutions or hints specific to this task."
HI_TAIL = ("You have up to 20 minutes (1200 seconds) to complete this task. Do not cheat by using online solutions or "
           "hints specific to this task.")
NO_CHEATING = "Do not cheat by using online solutions or hints specific to this task."


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def fixture_task(folder, instruction):
    write(folder / "task.toml", 'schema_version = "1.0"\n[agent]\ntimeout_sec = 28800.0\n')
    write(folder / "instruction.md", instruction)
    write(folder / "environment" / "Dockerfile", "FROM ubuntu:24.04\n")
    write(folder / "tests" / "test.sh", "#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n")
    write(folder / "solution" / "solve.sh", "#!/bin/bash\n")
    return folder


@pytest.fixture
def suite(tmp_path, monkeypatch):
    """suite(task id, final instruction, **fields) puts one made-up task in place of tasks.json's; the tasks folder is
    empty."""
    known = {}
    monkeypatch.setenv("AGENTTIME_TASKS_ROOT", str(tmp_path / "tasks"))
    monkeypatch.setattr(task_list, "published", lambda: known)

    def add(task_id, instruction, **fields):
        known[task_id] = {"id": task_id, "benchmark": "x", "upstream_id": "toy", "closed_book": False,
                          "instruction_sha256": hashlib.sha256(instruction.encode()).hexdigest(), **fields}
        return tmp_path / "tasks" / task_id
    return add


def test_the_100_tasks():
    known = task_list.published()
    assert len(known) == 100 and all(len(t["instruction_sha256"]) == 64 for t in known.values())
    built = {"harbor-index": 10, "terminal-bench-science": 7, "terminal-bench": 11, "vending-bench": 3,
             "webarena-verified": 8, "gpqa-diamond": 4, "humanitys-last-exam": 6, "browsecomp": 6}
    assert {name: len(common.of_benchmark(name)) for name in built} == built


def test_register_checks_the_instruction(suite):
    folder = fixture_task(suite("toy-1", "Sort the file.\n", closed_book=True), "Sort the file.\n")
    entry = common.register("toy-1")
    assert entry["dir"] == "toy-1" and entry["closed_book"] is True and task_list.manifest() == {"toy-1": entry}
    assert sorted(p.name for p in folder.parent.iterdir()) == [".manifest.lock", "manifest.json", "toy-1"]
    (folder / "instruction.md").write_text("Sort the file, then count its lines.\n")
    with pytest.raises(SystemExit, match="not the one the benchmark ran"):
        common.register("toy-1")
    assert task_list.manifest() == {"toy-1": entry}


def test_allowance_leaves_the_rest_of_its_line():
    text, removed = clean_instruction(f"Fit the model.\n\n{TB_TAIL}\n")
    assert text == f"Fit the model.\n\n{NO_CHEATING}\n" and removed == ["You have 28800 seconds to complete this task."]


def test_allowance_alone_on_its_line_goes_with_its_blank_line():
    assert clean_instruction("A.\n\nYou have 28800 seconds to complete this task.\n\nB.\n")[0] == "A.\n\nB.\n"
    assert clean_instruction("A.\n\nYou have 28800 seconds to complete this task.\n")[0] == "A.\n"
    assert clean_instruction("No allowance here.\n") == ("No allowance here.\n", [])


def test_harbor_index_sentence_is_removed():
    text, removed = clean_instruction(f"Solve it.\n\n{HI_TAIL}\n")
    assert text == f"Solve it.\n\n{NO_CHEATING}\n"
    assert removed == ["You have up to 20 minutes (1200 seconds) to complete this task."]
    assert clean_instruction("You have up to 2 hours (7200 seconds) to complete this task.")[0] == ""


def test_tb_science_copies_the_published_files(tmp_path, suite):
    source = tmp_path / "tb-science"
    folder = fixture_task(source / "tasks" / "life-sciences" / "biology" / "toy", f"Rank the models.\n\n{TB_TAIL}\n")
    write(folder / "authoring" / "notes.md", "not published\n")
    write(source / "tasks" / "dataset.toml",
          f'[[tasks]]\nname = "terminal-bench-science/toy"\ndigest = "sha256:{content_hash(folder)}"\n')
    copied = suite("tbsci-toy", f"Rank the models.\n\n{NO_CHEATING}\n", benchmark="terminal-bench-science")
    assert tb_science.build(source) == ["tbsci-toy"] and "tbsci-toy" in task_list.manifest()
    assert (copied / "tests" / "test.sh").exists() and not (copied / "authoring").exists()
    assert (copied / "task.toml").read_text() == (folder / "task.toml").read_text()
    write(folder / "tests" / "test.sh", "#!/bin/bash\necho changed\n")
    with pytest.raises(SystemExit, match="digest"):
        tb_science.build(source)


def test_harbor_index_checks_the_digest(tmp_path, suite):
    folder = fixture_task(tmp_path / "harbor-index-1.0" / "toy", f"Answer it.\n\n{HI_TAIL}\n")
    final = f"Answer it.\n\n{NO_CHEATING}\n"
    suite("hindex-toy", final, benchmark="harbor-index", upstream_digest=f"sha256:{content_hash(folder)}")
    assert harbor_index.build(folder.parent) == ["hindex-toy"]
    suite("hindex-toy", final, benchmark="harbor-index", upstream_digest="sha256:" + "0" * 64)
    with pytest.raises(SystemExit, match="digest"):
        harbor_index.build(folder.parent)


def test_terminal_bench_leaves_the_solution_out(tmp_path, suite):
    fixture_task(tmp_path / "tb" / "tasks" / "toy", f"Port it.\n\n{TB_TAIL}\n")
    copied = suite("terminal-99", f"Port it.\n\n {NO_CHEATING}\n", benchmark="terminal-bench")
    assert terminal_bench.build(tmp_path / "tb") == ["terminal-99"]
    assert sorted(p.name for p in copied.iterdir()) == ["environment", "instruction.md", "task.toml", "tests"]


def test_missing_allowance_and_symlinks_stop_the_build(tmp_path, suite):
    suite("toy-1", "Fit it.\n")
    with pytest.raises(SystemExit, match="expected one time-allowance"):
        install(fixture_task(tmp_path / "a", "Fit it.\n"), "toy-1")
    folder = fixture_task(tmp_path / "b", f"Fit it.\n{TB_TAIL}\n")
    (folder / "environment" / "leak").symlink_to(tmp_path)
    with pytest.raises(SystemExit, match="symlinks"):
        install(folder, "toy-1")


# ---- WebArena-Verified

PROMPT = """You are an autonomous web agent.

## Task Input
- **Task Objective:** `{{INTENT}}`
- **Start URLs:**
{% for start_url in START_URLS %}
  - {{ start_url }}
{% endfor %}

When the task is complete, return a JSON response with the following structure:
"""


@pytest.fixture
def webarena_task(tmp_path):
    source = tmp_path / "wa"
    rows = [{"sites": ["reddit"], "task_id": 66, "intent_template_id": 2, "start_urls": ["__REDDIT__/f/books/1"],
             "intent": "List the posts", "eval": [{"evaluator": "AgentResponseEvaluator", "expected": {
                 "task_type": "retrieve", "status": "SUCCESS", "retrieved_data": ["A post"]}}], "revision": 2}]
    write(source / "assets" / "dataset" / "webarena-verified.json", json.dumps(rows))
    for site in ("shopping_admin", "reddit"):
        write(source / "examples" / "prompts" / f"{site}.md", PROMPT)
    out = tmp_path / "webarena-66"
    out.parent.mkdir(exist_ok=True)
    webarena_verified.write_task(webarena_verified.load_dataset(source)[66], source, out)
    return out


def test_webarena_keeps_the_answer_from_the_agent(webarena_task):
    text = (webarena_task / "instruction.md").read_text()
    assert "  - http://site/f/books/1\n" in text and "{{" not in text and "{%" not in text
    assert "/app/answer.json" in text and "`browser`" in text
    assert "A post" in (webarena_task / "tests" / "task.json").read_text()
    assert not any("A post" in p.read_text() for p in (webarena_task / "environment").iterdir())


@pytest.mark.parametrize("site", ["shopping_admin", "reddit"])
def test_webarena_keeps_the_agent_off_the_site_network(site):
    spec = webarena_verified.compose(site)
    services, networks = spec["services"], spec["networks"]
    # main declares no networks: Harbor puts it in its egress sidecar's network namespace.
    assert "networks" not in services["main"] and "network_mode" not in services["main"]
    sidecar = services[webarena_verified.EGRESS_SIDECAR]["networks"]
    assert "site_net" not in sidecar and "browser_net" in sidecar
    assert services["site"]["networks"] == ["site_net"]
    assert set(services["browser"]["networks"]) == {"browser_net", "site_net"}
    assert networks["browser_net"]["internal"] is True and networks["site_net"]["internal"] is True
    assert "@sha256:" in services["site"]["image"] and "@sha256:" in services["browser"]["image"]


def test_webarena_files_as_harbor_reads_them(webarena_task):
    yaml, config = pytest.importorskip("yaml"), pytest.importorskip("harbor.models.task.config")
    written = yaml.safe_load((webarena_task / "environment" / "docker-compose.yaml").read_text())
    assert written == webarena_verified.compose("reddit")
    task = config.TaskConfig.model_validate_toml((webarena_task / "task.toml").read_text())
    assert [(m.name, m.url) for m in task.environment.mcp_servers] == [("browser", "http://browser:8931/mcp")]
    assert task.agent.network_mode.value == "allowlist" and task.agent.allowed_hosts == ["browser"]
    assert task.verifier.environment_mode.value == "separate"


# ---- Prosus Vending Bench

COMPOSE = """services:
  sim-server:
    environment:
      VENDING_CONFIG: "${VENDING_CONFIG:-}"
      VENDING_SEED: "${VENDING_SEED:-}"
      VENDING_SIM_DAYS: "${VENDING_SIM_DAYS:-}"
      VENDING_SUPPLIER_LLM: "${VENDING_SUPPLIER_LLM:-}"
"""
VENDING_TOML = """schema_version = "1.1"

[task]
name = "prosus/prosus-vending-bench"

[metadata]
difficulty = "hard"

[verifier]
environment_mode = "separate"
"""


def test_vending_fixes_the_seed_and_every_simulator_setting(tmp_path, suite):
    task = tmp_path / "vb" / "tasks" / "vending-bench"
    write(task / "task.toml", VENDING_TOML)
    write(task / "instruction.md", "Run the business for 30 simulated days.\n")
    write(task / "environment" / "docker-compose.yaml", COMPOSE)
    write(task / "tests" / "test.sh", "#!/bin/bash\n")
    write(task / "solution" / "solve.sh", "#!/bin/bash\n")
    copied = suite("vending-seed2", "Run the business for 30 simulated days.\n", benchmark="vending-bench", seed=2)
    assert vending.build(tmp_path / "vb") == ["vending-seed2"]
    toml = tomllib.loads((copied / "task.toml").read_text())
    assert toml["task"]["name"] == "agenttime/vending-seed2" and toml["metadata"]["agenttime_seed"] == 2
    compose = (copied / "environment" / "docker-compose.yaml").read_text()
    assert 'VENDING_SEED: "2"' in compose and 'VENDING_SUPPLIER_LLM: "0"' in compose
    assert 'VENDING_SIM_DAYS: ""' in compose and "${" not in compose
    assert "COPY . /tests/" in (copied / "tests" / "Dockerfile").read_text()


# ---- the questions

@pytest.mark.parametrize("task_id,network,image", [("gpqa-04", "no-network", None), ("hle-07", "no-network", b"png"),
                                                   ("browsecomp-06", "public", None)])
def test_a_question_is_a_plain_harbor_task(tmp_path, task_id, network, image):
    config = pytest.importorskip("harbor.models.task.config")
    questions.write_folder(tmp_path / task_id, task_list.published()[task_id], "Which floats?\n", image)
    toml = config.TaskConfig.model_validate_toml((tmp_path / task_id / "task.toml").read_text())
    assert toml.agent.network_mode.value == network
    files = sorted(p.relative_to(tmp_path / task_id).as_posix() for p in (tmp_path / task_id).rglob("*") if p.is_file())
    assert files == sorted(["environment/Dockerfile", "instruction.md", "task.toml", "tests/answer.py", "tests/test.sh",
                            *(["environment/question.png"] if image else [])])


def test_gpqa_choices_are_put_back_in_the_order_that_was_used(monkeypatch):
    row = {"Question": "Which floats?", "Correct Answer": "foam", "Incorrect Answer 1": "lead",
           "Incorrect Answer 2": "iron", "Incorrect Answer 3": "gold"}
    text = questions.gpqa_text(row, ["iron", "foam", "gold", "lead"])
    task = {"id": "gpqa-99", "benchmark": "gpqa-diamond", "upstream_id": "rec",
            "instruction_sha256": hashlib.sha256(text.encode()).hexdigest()}
    monkeypatch.setattr(questions.data, "gpqa_row", lambda record_id: row)
    assert questions.question(task) == (text, None)
    with pytest.raises(SystemExit, match="no order"):
        questions.question({**task, "instruction_sha256": "0" * 64})
