"""The published numbers follow from records/ (rebuild_scores.py --quick), and the records agree with each other."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_the_published_numbers():
    done = subprocess.run([sys.executable, str(ROOT / "rebuild_scores.py"), "--quick", "--workers", "2"],
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0 and "equals published.json" in done.stdout, done.stdout + done.stderr


def test_every_run_belongs_to_a_task_and_a_model():
    tasks = {t["id"]: t for t in json.loads((ROOT / "tasks.json").read_text())["tasks"]}
    with open(ROOT / "records" / "runs.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(tasks) == 100 and len({r["run"] for r in rows}) == len(rows)
    for r in rows:
        assert r["run"] == f"{r['agent']}-{r['task']}-{r['arm']}" and r["benchmark"] == tasks[r["task"]]["benchmark"]
        assert (ROOT / "models" / f"{r['agent']}.json").is_file()


def test_the_seals():
    """Each seal's sha256 is that of the sealed file, and the runs carry the sealed minutes."""
    seals = json.loads((ROOT / "records" / "forecasts.json").read_text())["seals"]
    sealed = {}
    for seal in seals:
        text = json.dumps({seal["agent"]: seal["minutes"]}, indent=1, sort_keys=True) + "\n"
        assert hashlib.sha256(text.encode()).hexdigest() == seal["forecasts_sha256"]
        sealed.update({(seal["agent"], task): minutes for task, minutes in seal["minutes"].items()})
    with open(ROOT / "records" / "runs.csv", newline="") as f:
        for r in csv.DictReader(f):
            if r["arm"] == "natural" and (r["agent"], r["task"]) in sealed:
                assert float(r["forecast_min"]) == sealed[r["agent"], r["task"]]
