"""WebArena-Verified: eight lookup tasks (webarena-<n>), seven on a shop's admin site and one on a forum.

    python -m adapters.webarena_verified

Each task runs three containers:
  main     the agent. Its only way to the site is the Playwright MCP server, declared in task.toml.
  browser  Playwright MCP (text accessibility snapshots, no images) on two private networks: one it shares with
           Harbor's egress sidecar (so main can reach it) and one it shares with the site.
  site     the benchmark's own site image (shopping_admin or reddit), only on the site network.
main is never on the site network, and neither private network reaches the internet.

Grading: the benchmark's own AgentResponseEvaluator (pip package webarena-verified at the pinned tag) on the JSON answer
the agent writes to /app/answer.json, which is how the benchmark grades a lookup.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from adapters.common import SOURCES, fresh_folder, of_benchmark, register
from adapters.native import fetch_git

REPO = "https://github.com/ServiceNow/webarena-verified"
COMMIT = "6473f72db5dcefc97b5725b59e734504edc28a21"      # tag v1.2.3
PACKAGE = "webarena-verified==1.2.3"                      # the same release, for the grader image
PYTHON = "python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64"
BROWSER_IMAGE = ("mcr.microsoft.com/playwright/mcp:v0.0.86"
                 "@sha256:2dfc17e08e8db54678ec965ce9ffb4100be0aa68135774d761bac9035ceb6668")
EGRESS_SIDECAR = "harbor-docker-egress-control-sidecar"   # Harbor 0.23.0's own service name
SITE_HOST = "site"
BROWSER_PORT = 8931

SITES = {
    "shopping_admin": {
        "placeholder": "__SHOPPING_ADMIN__",
        "image": ("docker.io/am1n3e/webarena-verified-shopping_admin:latest"
                  "@sha256:d0531dd27ed98d0c459ff9e88118bf2ed8b660b0ed99c38837db46c065a5be13"),
        "base": f"http://{SITE_HOST}/admin",       # what the placeholder stands for (start URL and grader URL map)
        "ready": f"http://{SITE_HOST}/admin",      # answers only after env-ctrl init has set the store's base URL
        "login_header": ["X-M2-Admin-Auto-Login", "admin:admin1234"],
    },
    "reddit": {
        "placeholder": "__REDDIT__",
        "image": ("docker.io/am1n3e/webarena-verified-reddit:latest"
                  "@sha256:0594908059a03e5f610005689440a95c05e776e734006197c7b1eba12734cb46"),
        "base": f"http://{SITE_HOST}",
        "ready": f"http://{SITE_HOST}/",
        "login_header": ["X-Postmill-Auto-Login", "MarvelsGrantMan136:test1234"],
    },
}

ANSWER_LINE = "When the task is complete, return a JSON response with the following structure:"
ANSWER_LINE_NEW = "When the task is complete, write a JSON response with the following structure to `/app/answer.json`:"
BROWSER_SECTION = """## How to reach the site

The site is reachable only through the browser tools of the MCP server named `browser` (Playwright). Your own shell
cannot reach it. The browser shows each page to you as a text snapshot of its accessibility tree, not as a screenshot.

"""


# ---------------------------------------------------------------- reading the source

def load_dataset(source: Path) -> dict[int, dict]:
    rows = json.loads((source / "assets" / "dataset" / "webarena-verified.json").read_text())
    return {row["task_id"]: row for row in rows}


# ---------------------------------------------------------------- pieces of one task

def render_url(url: str, site: str) -> str:
    spec = SITES[site]
    return spec["base"] + url[len(spec["placeholder"]):] if url.startswith(spec["placeholder"]) else url


def instruction(task: dict, prompt_template: str) -> str:
    """The benchmark's own per-site prompt (examples/prompts/<site>.md), filled in, answer written to a file."""
    (site,) = task["sites"]
    urls = [render_url(u, site) for u in task["start_urls"]]
    text = prompt_template.replace("{{INTENT}}", task["intent"])
    loop = re.compile(r"\{% for start_url in START_URLS %\}\n.*?\{% endfor %\}\n", re.DOTALL)
    if not loop.search(text) or ANSWER_LINE not in text or "## Task Input" not in text:
        raise SystemExit("the WebArena-Verified prompt template has changed shape; read it before building")
    text = loop.sub(lambda _: "".join(f"  - {u}\n" for u in urls), text)
    text = text.replace(ANSWER_LINE, ANSWER_LINE_NEW)
    text = text.replace("## Task Input", BROWSER_SECTION + "## Task Input", 1)
    if "{{" in text or "{%" in text:
        raise SystemExit(f"task {task['task_id']}: template placeholders left in the instruction")
    return text.rstrip("\n") + "\n"


def compose(site: str) -> dict:
    spec = SITES[site]
    ready = f"import urllib.request; urllib.request.urlopen('{spec['ready']}', timeout=20)"
    probe = (f"fetch('http://localhost:{BROWSER_PORT}/mcp')"
             ".then(() => process.exit(0), () => process.exit(1))")
    return {
        "services": {
            "main": {"depends_on": {"browser": {"condition": "service_healthy"}}},
            # main runs inside this sidecar's network namespace when [agent] network_mode is not public; joining
            # browser_net lets main reach the browser (allowed_hosts lists it) and nothing else on that network.
            EGRESS_SIDECAR: {"networks": ["default", "browser_net"]},
            "browser": {
                "image": BROWSER_IMAGE,
                "command": ["--config", "/config/browser.json"],
                "volumes": ["./browser.json:/config/browser.json:ro"],
                "networks": ["browser_net", "site_net"],
                "depends_on": {"site": {"condition": "service_healthy"}},
                "healthcheck": {"test": ["CMD", "node", "-e", probe], "interval": "5s", "timeout": "10s",
                                "retries": 30, "start_period": "10s"},
            },
            "site": {
                "image": spec["image"],
                "environment": {"WA_ENV_CTRL_EXTERNAL_SITE_URL": f"http://{SITE_HOST}/"},
                "networks": ["site_net"],
                "healthcheck": {"test": ["CMD", "python3", "-c", ready], "interval": "10s", "timeout": "30s",
                                "retries": 90, "start_period": "60s"},
            },
        },
        "networks": {"browser_net": {"internal": True}, "site_net": {"internal": True}},
    }


def browser_config(site: str) -> dict:
    name, value = SITES[site]["login_header"]
    return {
        "browser": {
            "browserName": "chromium",
            "isolated": True,
            "launchOptions": {"headless": True, "chromiumSandbox": False},
            # The benchmark's published auto-login header for its own site image (public test account).
            "contextOptions": {"extraHTTPHeaders": {name: value}, "viewport": {"width": 1280, "height": 720}},
        },
        "server": {"host": "0.0.0.0", "port": BROWSER_PORT, "allowedHosts": ["*"]},
        "sharedBrowserContext": True,
        "imageResponses": "omit",
        "timeouts": {"idle": 0},
        "network": {"allowedOrigins": [f"http://{SITE_HOST}"]},
        "codegen": "none",
    }


def task_type(task: dict) -> str:
    for cfg in task["eval"]:
        if cfg["evaluator"] == "AgentResponseEvaluator":
            return cfg["expected"]["task_type"]
    raise SystemExit(f"task {task['task_id']}: no AgentResponseEvaluator")


def reference_answer(task: dict) -> dict:
    (cfg,) = [c for c in task["eval"] if c["evaluator"] == "AgentResponseEvaluator"]
    expected = cfg["expected"]
    status = expected["status"]
    return {"task_type": expected["task_type"].upper(), "status": status,
            "retrieved_data": expected.get("retrieved_data"),
            "error_details": None if status == "SUCCESS" else "The site does not allow this action."}


def task_toml(task: dict) -> str:
    (site,) = task["sites"]
    n = task["task_id"]
    return f"""schema_version = "1.1"

# The agent's JSON answer is the only file that crosses to the separate verifier.
artifacts = ["/app/answer.json"]

[task]
name = "agenttime/webarena-{n}"
description = "WebArena-Verified task {n} ({site}, {task_type(task)}), graded from the agent's JSON answer only."

[metadata]
benchmark = "webarena-verified"
native_task_id = "{n}"
source_commit = "{COMMIT}"
site = "{site}"
task_type = "{task_type(task)}"
grading = "agent-response-only"

[agent]
network_mode = "allowlist"
allowed_hosts = ["browser"]

[environment]
build_timeout_sec = 1800.0
cpus = 1
memory_mb = 2048
storage_mb = 10240
gpus = 0

[[environment.mcp_servers]]
name = "browser"
transport = "streamable-http"
url = "http://browser:{BROWSER_PORT}/mcp"

[verifier]
environment_mode = "separate"
timeout_sec = 600.0
"""


MAIN_DOCKERFILE = f"""FROM {PYTHON}
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl \\
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
"""

VERIFIER_DOCKERFILE = f"""FROM {PYTHON}
RUN pip install --no-cache-dir {PACKAGE}
COPY . /tests/
RUN chmod +x /tests/test.sh
"""

TEST_SH = """#!/bin/bash
# Runs in the separate verifier container. grade.py writes /logs/verifier/reward.txt; if it fails, no reward is
# written and Harbor records a verifier error rather than a zero.
set -u
mkdir -p /logs/verifier
exec python3 /tests/grade.py
"""

GRADE_PY = '''"""Grade one WebArena-Verified task with the benchmark's own AgentResponseEvaluator.

Reads the agent's answer from /app/answer.json (the task's artifact) and the benchmark's task entry from
/tests/task.json. A missing or malformed answer scores 0. Only a fault in this script leaves no reward.
The network trace is not captured, so evaluators other than AgentResponseEvaluator are listed as skipped.
"""
import json
from pathlib import Path

from webarena_verified.core.evaluation.evaluators import EVALUATOR_REGISTRY
from webarena_verified.types.config import WebArenaVerifiedConfig
from webarena_verified.types.eval import TaskEvalContext
from webarena_verified.types.task import WebArenaVerifiedTask
from webarena_verified.types.tracing import NetworkTrace

ANSWER = Path("/app/answer.json")
OUT = Path("/logs/verifier")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    spec = json.loads(Path("/tests/task.json").read_text())
    task = WebArenaVerifiedTask.model_validate(spec["task"])
    config = WebArenaVerifiedConfig(environments={site: {"urls": [url]} for site, url in spec["site_urls"].items()})
    answer = ANSWER.read_text() if ANSWER.is_file() else None
    trace = NetworkTrace.model_construct(is_playwright=False, src_file=Path("<not captured>"), events=())
    context = TaskEvalContext(task=task, agent_response_raw=answer, network_trace=trace, config=config)
    results, skipped = [], []
    for cfg in task.eval:
        if cfg.evaluator != "AgentResponseEvaluator":
            skipped.append(cfg.evaluator)
            continue
        results.append(EVALUATOR_REGISTRY[cfg.evaluator]().evaluate(context=context, config=cfg))
    if not results:
        raise SystemExit("verifier error: the task has no AgentResponseEvaluator")
    reward = 1.0 if all(r.score == 1.0 for r in results) else 0.0
    detail = {"task_id": spec["task"]["task_id"], "answer_found": answer is not None, "reward": reward,
              "skipped_evaluators": skipped, "results": [r.model_dump(mode="json") for r in results]}
    (OUT / "webarena_eval.json").write_text(json.dumps(detail, indent=1, default=str) + "\\n")
    (OUT / "reward.txt").write_text(f"{reward}\\n")
    print(f"reward: {reward}")


if __name__ == "__main__":
    main()
'''


def solve_sh(task: dict) -> str:
    answer = json.dumps(reference_answer(task), indent=1)
    return f"""#!/bin/bash
# Reference answer (the benchmark's expected AgentResponse), to check the grader with.
set -eu
mkdir -p /app
cat > /app/answer.json <<'ANSWER'
{answer}
ANSWER
"""


# ---------------------------------------------------------------- YAML for the compose file

def _scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value)            # a JSON string is a valid YAML scalar


def to_yaml(value, indent: int = 0) -> str:
    pad = "  " * indent
    lines = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{key}:")
                lines.append(to_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_scalar(item) if not isinstance(item, (dict, list)) else json.dumps(item)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines.append(to_yaml(item, indent + 1))
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    return "\n".join(lines)


# ---------------------------------------------------------------- one folder, all folders

def write_task(task: dict, source: Path, out: Path) -> Path:
    (site,) = task["sites"]
    if site not in SITES:
        raise SystemExit(f"task {task['task_id']}: site {site} is not wrapped")
    template = (source / "examples" / "prompts" / f"{site}.md").read_text()
    for sub in ("environment", "tests", "solution"):
        (out / sub).mkdir(parents=True)
    (out / "task.toml").write_text(task_toml(task))
    (out / "instruction.md").write_text(instruction(task, template))
    (out / "environment" / "Dockerfile").write_text(MAIN_DOCKERFILE)
    (out / "environment" / "docker-compose.yaml").write_text(
        f"# webarena-{task['task_id']}: generated by adapters/webarena_verified.py\n" + to_yaml(compose(site)) + "\n")
    (out / "environment" / "browser.json").write_text(json.dumps(browser_config(site), indent=1) + "\n")
    (out / "tests" / "Dockerfile").write_text(VERIFIER_DOCKERFILE)
    (out / "tests" / "test.sh").write_text(TEST_SH)
    (out / "tests" / "grade.py").write_text(GRADE_PY)
    spec = {"source_commit": COMMIT, "task": task, "site_urls": {site: SITES[site]["base"]}}
    (out / "tests" / "task.json").write_text(json.dumps(spec, indent=1) + "\n")
    (out / "solution" / "solve.sh").write_text(solve_sh(task))
    for script in (out / "tests" / "test.sh", out / "solution" / "solve.sh"):
        script.chmod(0o755)
    return out


def build(source: Path) -> list[str]:
    dataset, done = load_dataset(source), []
    for task in of_benchmark("webarena-verified"):
        write_task(dataset[int(task["upstream_id"])], source, fresh_folder(task["id"]))
        register(task["id"])
        done.append(task["id"])
    return done


if __name__ == "__main__":
    print("built", *build(fetch_git(REPO, COMMIT, SOURCES / "webarena-verified")))
