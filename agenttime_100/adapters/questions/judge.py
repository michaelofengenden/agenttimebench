"""Grade the question runs after the fact: GPQA by letter match, Humanity's Last Exam and BrowseComp by GPT-6 Luna.

    python -m adapters.questions.judge --rows runs.jsonl --runs RUNS_DIR --work DIR [--dry]

RUNS_DIR is the folder collect.py read (one folder per run, named by the row's "run"). DIR keeps one small grading record
per run and must be outside this package. Needs the files data.py lists, and pyarrow for HLE.

Every row of a question run that has no "graded" field is graded. The answer is the agent's final message of a completed
turn, read from the run's own log (answer.py's rule); the reference comes from the benchmark's own file, read at grading
time and never written anywhere:
- GPQA: the order of the choices is recovered from the question text and the benchmark's row, then the answer's explicit
  "The correct answer is (X)" is compared with the right letter. A missing or ambiguous claim scores 0 (status
  "unavailable").
- HLE and BrowseComp: the benchmark's own judge prompt (HLE's JUDGE_PROMPT with its answer schema, BrowseComp's
  GRADER_TEMPLATE after "You are a helpful assistant.") goes to gpt-6-luna at medium effort (luna.py): yes 1, no 0.
A judgement that does not parse, a run sent once already without a grade, and a run that ended by itself but whose answer
cannot be read are held for a person and printed. Prints ids and counts only, never questions, references or answers.
"""
from __future__ import annotations

import argparse
from itertools import permutations
import json
import os
from pathlib import Path
import re
import tempfile

from adapters.questions import answer as answer_file, data, luna
from adapters.questions.build import BENCHMARKS, GPQA_OPTIONS, IMAGE_LINE, gpqa_text
from agenttime100 import settings, tasks
from agenttime100.harnesses import antigravity_log, dsh_log, mcode_log, muse_log, vibe_log

AGY_STREAM = "antigravity-cli.stream.jsonl"
BROWSECOMP_SYSTEM = "You are a helpful assistant."
# HLE's ExtractedAnswer (run_judge_results.py) as the strict JSON schema OpenAI's own client makes of it.
HLE_SCHEMA = {"title": "ExtractedAnswer", "type": "object", "properties": {
    "extracted_final_answer": {"title": "Extracted Final Answer", "type": "string"},
    "reasoning": {"title": "Reasoning", "type": "string"},
    "correct": {"enum": ["yes", "no"], "title": "Correct", "type": "string"},
    "confidence": {"title": "Confidence", "type": "integer"},
    "strict": {"const": True, "title": "Strict", "type": "boolean"}},
    "required": ["extracted_final_answer", "reasoning", "correct", "confidence", "strict"], "additionalProperties": False}


_SIGNAL = re.compile(r'\bthe correct answer is\b|\b(?:(?:my|the)\s+)?final\s+answer\s*(?::|\bis\b)|\banswer\s*:|\b(?:my|the)\s+answer\s+is\s+(?=\(?(?-i:[ABCD])\)?(?:\W|$))', re.I)
_LINE = re.compile(r'The correct answer is\s+(?:\(([ABCD])\)|([ABCD]))(?=$|\s|\.)(.*)', re.I)
_SECONDARY = re.compile(r'\b(?:(?:my|the)\s+)?(?:final\s+)?answer\s*(?::|\bis\b)\s+(?:\(([ABCD])\)|([ABCD]))(?=$|\s|[.,:])(.*)', re.I)


def _normalized(value):
    return ' '.join(value.strip().rstrip('.').split()).casefold()


def grade_choice(final_text, correct_choice, choices):
    if (type(correct_choice) is not str or correct_choice not in 'ABCD' or len(correct_choice) != 1
            or type(choices) is not dict or set(choices) != set('ABCD')
            or any(type(x) is not str or not x.strip() for x in choices.values())
            or len({_normalized(x) for x in choices.values()}) != 4):
        raise ValueError('Private reference or delivered choices unverified')
    unavailable = {'status':'unavailable','score':None,'reason':'missing_malformed_or_ambiguous_final_answer'}
    if type(final_text) is not str or not final_text.strip():
        return unavailable
    claims = []
    canonical_claims = 0
    for line in final_text.splitlines():
        if not _SIGNAL.search(re.sub(r'[*_`]', '', line)):
            continue
        line = line.strip()
        if line.startswith('**') and line.endswith('**'):
            line = line[2:-2].strip()
        match = _LINE.fullmatch(line)
        if match is None:
            secondary = _SECONDARY.search(re.sub(r'[*_`]', '', line))
            if secondary is None or re.search(r'\b(?:or|and)\s+\(?[ABCD]\)?\b|[/|]\s*\(?[ABCD]\)?\b', secondary[3], re.I):
                return unavailable
            choice = (secondary[1] or secondary[2]).upper()
            tail = secondary[3].strip()
            if tail not in ('', '.') and _normalized(tail) != _normalized(choices[choice]):
                if not tail.startswith(('.', ':')):
                    return unavailable
                if any(label != choice for label in re.findall(r'\b[ABCD]\b', tail)):
                    return unavailable
                if any(_normalized(option) in _normalized(tail) for label, option in choices.items() if label != choice):
                    return unavailable
            claims.append(choice)
            continue
        canonical_claims += 1
        choice = (match[1] or match[2]).upper()
        tail = match[3].strip()
        if tail not in ('', '.') and _normalized(tail) != _normalized(choices[choice]):
            return unavailable
        claims.append(choice)
    signal_text = re.sub(r'[*_`]', '', final_text)
    if not canonical_claims or len(claims) != len(_SIGNAL.findall(signal_text)) or len(set(claims)) != 1:
        return unavailable
    return {'status':'available','score':float(claims[0] == correct_choice),'reason':None}


def gpqa_reference(question_text: str, row: dict) -> tuple[str, dict]:
    """(right letter, {letter: option}) for the choice order the agent saw."""
    options = [row[k] for k in GPQA_OPTIONS]
    if any(type(x) is not str or not x for x in options) or len(set(options)) != 4:
        raise ValueError("GPQA row has unusable options")
    orders = [order for order in permutations(options) if gpqa_text(row, order) == question_text]
    if len(orders) != 1:
        raise ValueError("the question text is not the GPQA row's question")
    return "ABCD"[orders[0].index(row["Correct Answer"])], dict(zip("ABCD", orders[0]))


def grade_gpqa(answer_text: str, question_text: str, row: dict) -> dict:
    letter, choices = gpqa_reference(question_text, row)
    return grade_choice(answer_text, letter, choices)


def judge_messages(family: str, template: str, question: str, reference: str, response: str) -> list[dict]:
    """The benchmark's own judge request for one answer."""
    prompt = template.format(question=question, correct_answer=reference, response=response)
    if family == "hle":
        return [{"role": "user", "content": prompt}]
    if family == "browsecomp":
        return [{"role": "system", "content": BROWSECOMP_SYSTEM}, {"role": "user", "content": prompt}]
    raise ValueError(f"no judge for {family}")


def _no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("Non-finite JSON value")


def decision(family: str, text: str) -> float | None:
    """1.0 for yes, 0.0 for no, None when the judgement is malformed."""
    try:
        if family == "hle":
            fields = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
            if (type(fields) is not dict
                    or set(fields) != {"extracted_final_answer", "reasoning", "correct", "confidence", "strict"}
                    or type(fields["extracted_final_answer"]) is not str or type(fields["reasoning"]) is not str
                    or fields["correct"] not in ("yes", "no")
                    or type(fields["confidence"]) is not int or not 0 <= fields["confidence"] <= 100
                    or fields["strict"] is not True):
                return None
            return float(fields["correct"] == "yes")
        found = re.findall(r"^\s*correct\s*:\s*([^\r\n]*)", text, re.IGNORECASE | re.MULTILINE)
        if len(found) != 1 or found[0].strip().lower() not in ("yes", "no"):
            return None
        return float(found[0].strip().lower() == "yes")
    except (ValueError, TypeError, RecursionError):
        return None


def family_of(task: str | None) -> str | None:
    family = (task or "").split("-")[0]
    return family if family in BENCHMARKS else None


def to_grade(rows: list[dict]) -> list[dict]:
    return [row for row in rows if family_of(row.get("task")) and "graded" not in row]


def write_rows(path: Path, updates: dict) -> None:
    """Merge {run: fields} into the matching rows; every other line stays byte for byte. Atomic replace."""
    lines = Path(path).read_text().splitlines(keepends=True)
    out = []
    for line in lines:
        if line.strip():
            row = json.loads(line)
            if row.get("run") in updates:
                line = json.dumps({**row, **updates[row["run"]]}) + "\n"
        out.append(line)
    fd, name = tempfile.mkstemp(prefix=".runs-", dir=Path(path).parent)
    with os.fdopen(fd, "w") as handle:
        handle.writelines(out)
    os.replace(name, path)


def run_answer(runs: Path, run: str) -> str | None:
    """The run's final message: its agent log read by answer.py's completed-turn rule (Claude Code, Codex), or by
    the harness's own *_log.py; verifier/answer.txt only when the trial has no agent log."""
    trials = sorted(p for p in (Path(runs) / run).glob("jobs/*/*") if p.is_dir())
    for trial in trials:
        logs = [trial / "agent" / name for name in answer_file.LOGS if (trial / "agent" / name).is_file()]
        for log in logs:
            found = answer_file.final_message(log.name, log.read_text(errors="replace"))
            if found is not None:
                return found
        stream = trial / "agent" / AGY_STREAM
        if stream.is_file():
            found = antigravity_log.answer(stream.read_text(errors="replace"), fork=False)
            if found is not None:
                return found
        others = [(trial / "agent" / cli.STREAM_LOG, cli) for cli in (dsh_log, muse_log, mcode_log, vibe_log)]
        others = [(log, cli) for log, cli in others if log.is_file()]
        for log, cli in others:
            found = cli.final_text(log.read_text(errors="replace"))
            if found:
                return found
        saved = trial / "verifier" / "answer.txt"
        if not logs and not stream.is_file() and not others and saved.is_file():
            return saved.read_text(errors="replace")
    return None


def _write_once(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=1, sort_keys=True)


def question_text(task: str) -> str:
    """The question as the agent got it, without the line that names its image."""
    return (tasks.task_dir(task) / "instruction.md").read_text().removesuffix(IMAGE_LINE)


def grade_run(row: dict, runs: Path, work: Path, dry: bool = False) -> dict | None:
    """The row's new fields, or None when the run is held (or, with dry, not sent)."""
    folder = work / row["run"]
    if (folder / "grade.json").is_file():
        grade = json.loads((folder / "grade.json").read_text())
        return grade if grade["graded"]["status"] != "held" else None
    if (folder / "intent.json").is_file():
        return None                       # sent once already with no grade: a person decides
    task, family = row["task"], family_of(row["task"])
    asked, upstream_id = question_text(task), tasks.published()[task]["upstream_id"]
    response = run_answer(runs, row["run"])
    if family == "gpqa":
        method, gpqa_row = "gpqa letter match", data.gpqa_row(upstream_id)
        if response is None:
            fields = {"reward": 0.0, "graded": {"status": "no_answer", "method": method}}
        else:
            result = grade_gpqa(response, asked, gpqa_row)
            fields = {"reward": result["score"] or 0.0,
                      "graded": {"status": "graded" if result["status"] == "available" else "unavailable",
                                 "method": method, "reason": result["reason"]}}
        if not dry:
            _write_once(folder / "grade.json", fields)
        return fields
    if family == "hle":
        hle = data.hle_row(upstream_id)
        question, reference, whole = hle["question"], hle["answer"], hle["question"]
        template = data.prompt("hle_run_judge_results.py", "JUDGE_PROMPT")
    else:
        question, reference = data.browsecomp_row(upstream_id)
        whole = data.prompt("browsecomp_eval.py", "QUERY_TEMPLATE").format(Question=question)
        template = data.prompt("browsecomp_eval.py", "GRADER_TEMPLATE")
    if whole != asked:
        raise SystemExit(f"{task}: the instruction is not the benchmark's question")
    method = f"{luna.MODEL} ({luna.EFFORT}), {family}'s own judge prompt"
    if response is None:
        fields = {"reward": 0.0, "graded": {"status": "no_answer", "method": method}}
        if not dry:
            _write_once(folder / "grade.json", fields)
        return fields
    messages = judge_messages(family, template, question, reference, response)
    if dry:
        return None
    _write_once(folder / "intent.json", {"run": row["run"], "task": task, "family": family})
    score = decision(family, luna.complete(messages, HLE_SCHEMA if family == "hle" else None))
    if score is None:
        fields = {"graded": {"status": "held", "method": method, "reason": "judgement_unparsed"}}
    else:
        fields = {"reward": score, "graded": {"status": "graded", "method": method}}
    _write_once(folder / "grade.json", fields)
    return fields if score is not None else None


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rows", type=Path, required=True, help="the runs.jsonl collect.py wrote")
    parser.add_argument("--runs", type=Path, required=True, help="the runs folder collect.py read")
    parser.add_argument("--work", type=Path, required=True, help="grading records, outside this package")
    parser.add_argument("--dry", action="store_true", help="check files, references and requests; send nothing")
    args = parser.parse_args(argv)
    work = args.work.resolve()
    if work == settings.ROOT or settings.ROOT in work.parents:
        raise SystemExit("--work must be outside the package")
    rows = [json.loads(line) for line in args.rows.read_text().splitlines() if line.strip()]
    todo = to_grade(rows)
    updates, held, unread = {}, [], []
    for row in todo:
        # A run that ended by itself gave an answer. If none can be read here, the reader is at fault, so the run waits
        # for a person instead of scoring 0.
        if row.get("ending") == "final" and run_answer(args.runs, row["run"]) is None:
            unread.append(row["run"])
            continue
        fields = grade_run(row, args.runs, work, dry=args.dry)
        if fields is None:
            held.append(row["run"])
        else:
            updates[row["run"]] = fields
    if updates and not args.dry:
        write_rows(args.rows, updates)
    status = {}
    for fields in updates.values():
        status[fields["graded"]["status"]] = status.get(fields["graded"]["status"], 0) + 1
    print(f"{len(todo)} question runs without a grade; {'checked' if args.dry else 'written'}: {status}")
    for run in held:
        print(f"{'ready to send' if args.dry else 'held'}: {run}")
    for run in unread:
        print(f"held, it ended by itself but no answer can be read from its log: {run}")


if __name__ == "__main__":
    main()
