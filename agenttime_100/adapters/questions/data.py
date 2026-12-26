"""The question benchmarks' own files, read when a task is built or graded and never copied into this package.

GPQA Diamond and Humanity's Last Exam are gated and BrowseComp asks that its questions stay out of plain text, so get the
files yourself and put them into sources/questions/ (or name another folder with AGENTTIME_QUESTIONS). Each is checked
against its sha256:

  gpqa_diamond.csv                 dataset/gpqa_diamond.csv in https://github.com/idavidrein/gpqa (inside its dataset.zip)
  hle_diamond.parquet              data/test-00000-of-00001.parquet of the Hugging Face dataset cais/hle-diamond
  browse_comp_test_set.csv         the file simple-evals' browsecomp_eval.py downloads
  browsecomp_eval.py               https://github.com/openai/simple-evals at commit 652c89d: the question and judge prompts
  hle_run_judge_results.py         hle_eval/run_judge_results.py in https://github.com/centerforaisafety/hle: the judge prompt
"""
from __future__ import annotations

import ast
import base64
import csv
import hashlib
import io
import os
from pathlib import Path
import warnings

from adapters.common import SOURCES

FOLDER = Path(os.environ.get("AGENTTIME_QUESTIONS") or SOURCES / "questions")
PINS = {
    "gpqa_diamond.csv": "41d1213cd7a4998605a26c2798500652572007161b3a92817ba46b35befcd305",
    "hle_diamond.parquet": "2b3421909ac47580d8373d4e7e5a23f0f08365d2cfb54a13100ddfac4a961e87",
    "browse_comp_test_set.csv": "7b24471cd5b3eb2a46830a14802b5c029ea62f488ff75a0f88af7923d1454abf",
    "browsecomp_eval.py": "0bfb33cfdf5fa0e0d7da48068cc86c5a22acc755979be4a2b46f8a821cc44b74",
    "hle_run_judge_results.py": "a796e74d6e58beab3bd88f46182f599443a102308b2d1c7e0b4b22f578468446",
}


def read(name: str) -> bytes:
    data = (FOLDER / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != PINS[name]:
        raise SystemExit(f"{FOLDER / name} does not match its sha256")
    return data


def gpqa_row(record_id: str) -> dict:
    rows = [r for r in csv.DictReader(io.StringIO(read("gpqa_diamond.csv").decode("utf-8"), newline=""))
            if r.get("Record ID") == record_id]
    if len(rows) != 1:
        raise SystemExit(f"GPQA {record_id}: {len(rows)} rows")
    return rows[0]


def hle_row(question_id: str) -> dict:
    """{id, question, image (a data URL or ""), answer}."""
    import pyarrow.parquet as pq
    table = pq.read_table(io.BytesIO(read("hle_diamond.parquet")), use_threads=False,
                          columns=["id", "question", "image", "answer"])
    rows = [r for r in table.to_pylist() if r["id"] == question_id]
    if len(rows) != 1:
        raise SystemExit(f"HLE {question_id}: {len(rows)} rows")
    return rows[0]


def browsecomp_row(upstream_id: str) -> tuple[str, str]:
    """(problem, answer) of "row <n>", counted from 0, decoded the way browsecomp_eval.py does."""
    row = list(csv.DictReader(io.StringIO(read("browse_comp_test_set.csv").decode())))[int(upstream_id.split()[1])]
    key = hashlib.sha256(row["canary"].encode()).digest()

    def decode(value):
        data = base64.b64decode(value, validate=True)
        return bytes(v ^ key[i % len(key)] for i, v in enumerate(data)).decode()
    return decode(row["problem"]), decode(row["answer"])


def prompt(source: str, name: str) -> str:
    """The string constant `name` of an upstream file (maybe with .strip() after it), read without running the file."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)      # the prompts hold a literal \%
        tree = ast.parse(read(source).decode("utf-8"))
    (value,) = [node.value for node in tree.body if isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name]
    return value.func.value.value.strip() if isinstance(value, ast.Call) else value.value
