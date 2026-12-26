"""A question run's answer is only a completed turn's final message, never a progress message of a turn that failed or
never ended. Then the grading: letters, references, the judge's requests and its decisions.
"""
import json

import pytest

from adapters.questions import answer, data, judge
from adapters.questions.build import gpqa_text


def lines(*events):
    return "\n".join(json.dumps(e) for e in events) + "\n"


CLAUDE_OK = lines({"type": "system", "subtype": "init", "session_id": "s"},
                  {"type": "assistant", "message": {}},
                  {"type": "result", "subtype": "success", "is_error": False, "result": "The correct answer is (C)",
                   "session_id": "s"})
CODEX_OK = lines({"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
                 {"type": "item.completed", "item": {"type": "agent_message", "text": "Let me check the paper."}},
                 {"type": "item.completed", "item": {"type": "reasoning", "text": "x"}},
                 {"type": "item.completed", "item": {"type": "agent_message", "text": "Final: 42"}},
                 {"type": "turn.completed", "usage": {}})


def test_a_completed_turns_final_message_is_the_answer():
    assert answer.final_message("claude-code.txt", "noise\n" + CLAUDE_OK) == "The correct answer is (C)"
    assert answer.final_message("codex.txt", CODEX_OK + "stderr noise\n") == "Final: 42"


def test_a_failed_or_unfinished_claude_run_has_no_answer():
    failed = CLAUDE_OK.replace('"is_error": false', '"is_error": true').replace('"success"', '"error_during_execution"')
    assert answer.final_message("claude-code.txt", failed) is None
    unfinished = lines({"type": "system", "subtype": "init"}, {"type": "assistant", "message": {}})
    assert answer.final_message("claude-code.txt", unfinished) is None
    after = CLAUDE_OK + lines({"type": "assistant", "message": {}})   # the result is not the last event
    assert answer.final_message("claude-code.txt", after) is None


def test_a_progress_message_of_a_failed_or_cut_codex_turn_is_not_an_answer():
    body = CODEX_OK.splitlines()[:-1]
    failed = "\n".join(body + [json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected"}})])
    assert answer.final_message("codex.txt", failed) is None
    assert answer.final_message("codex.txt", "\n".join(body)) is None          # cut: no turn.completed
    errored = "\n".join(body[:2] + [json.dumps({"type": "error", "message": "x"})] + body[2:] + [CODEX_OK.splitlines()[-1]])
    assert answer.final_message("codex.txt", errored) is None
    assert answer.final_message("codex.txt", "not json") is None


def test_answer_main_writes_only_a_completed_answer(tmp_path):
    agent, verifier = tmp_path / "agent", tmp_path / "verifier"
    agent.mkdir()
    (agent / "codex.txt").write_text("\n".join(CODEX_OK.splitlines()[:-1]) + "\n")
    answer.main([str(agent), str(verifier / "answer.txt")])
    assert not (verifier / "answer.txt").exists()
    (agent / "codex.txt").write_text(CODEX_OK)
    answer.main([str(agent), str(verifier / "answer.txt")])
    assert (verifier / "answer.txt").read_text() == "Final: 42"


def trial(tmp_path, run, log=None, saved=None):
    folder = tmp_path / run / "jobs" / "job" / "trial"
    (folder / "agent").mkdir(parents=True)
    (folder / "verifier").mkdir()
    if log is not None:
        (folder / "agent" / "codex.txt").write_text(log)
    if saved is not None:
        (folder / "verifier" / "answer.txt").write_text(saved)
    return folder


def test_the_judge_reads_the_agent_log_by_the_completed_turn_rule(tmp_path):
    trial(tmp_path, "cut", log="\n".join(CODEX_OK.splitlines()[:-1]), saved="Final: 42")
    assert judge.run_answer(tmp_path, "cut") is None
    trial(tmp_path, "done", log=CODEX_OK, saved="stale")
    assert judge.run_answer(tmp_path, "done") == "Final: 42"
    trial(tmp_path, "no-log", saved="B")                                 # no agent log: the saved answer
    assert judge.run_answer(tmp_path, "no-log") == "B"


AGY_OK = lines({"event": "init", "conversation_id": "c1", "init": {}},
               {"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 1, "state": "DONE",
                                                        "step_type": "agent_response", "text_delta": "x"}},
               {"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS",
                                              "response": "The correct answer is (A)"}})


def test_the_judge_reads_an_antigravity_runs_answer(tmp_path):
    for run, log in (("done", AGY_OK), ("cut", "\n".join(AGY_OK.splitlines()[:-1]))):
        folder = trial(tmp_path, run, saved="stale")
        (folder / "agent" / judge.AGY_STREAM).write_text(log)
    assert judge.run_answer(tmp_path, "done") == "The correct answer is (A)"
    assert judge.run_answer(tmp_path, "cut") is None                     # cut: not an answer, and not the saved file


def test_the_judge_reads_a_deepseek_harness_runs_answer(tmp_path):
    good = lines({"type": "session", "sessionId": "s1"},
                 {"type": "final", "sessionId": "s1", "reason": {"kind": "completed"}, "text": "The answer is 7"})
    for run, log in (("done", good), ("cut", good.splitlines()[0])):
        (trial(tmp_path, run, saved="stale") / "agent" / "dsh.txt").write_text(log)
    assert judge.run_answer(tmp_path, "done") == "The answer is 7" and judge.run_answer(tmp_path, "cut") is None


def rows_file(tmp_path, *rows):
    path = tmp_path / "rows.jsonl"
    path.write_text(lines(*rows))
    return path


@pytest.fixture
def one_gpqa_question(tmp_path, monkeypatch):
    """gpqa-04 as a built task, its question and options made up."""
    folder = tmp_path / "tasks" / "gpqa-04"
    folder.mkdir(parents=True)
    (folder / "instruction.md").write_text(gpqa_text(GPQA_ROW, ["air", "foam", "lead", "paper"]))
    (tmp_path / "tasks" / "manifest.json").write_text(json.dumps({"gpqa-04": {"dir": "gpqa-04"}}))
    monkeypatch.setenv("AGENTTIME_TASKS_ROOT", str(tmp_path / "tasks"))
    monkeypatch.setattr(judge.data, "gpqa_row", lambda record_id: GPQA_ROW)


def test_a_run_that_ended_by_itself_with_no_readable_answer_is_held_not_scored_0(tmp_path, one_gpqa_question, capsys):
    trial(tmp_path / "runs", "unread", log="a log this reader does not know")
    trial(tmp_path / "runs", "cut", log="\n".join(CODEX_OK.splitlines()[:-1]))
    trial(tmp_path / "runs", "right", log=CODEX_OK.replace("Final: 42", "The correct answer is (B)"))
    rows = rows_file(tmp_path, {"run": "unread", "task": "gpqa-04", "ending": "final", "reward": 0.0},
                     {"run": "cut", "task": "gpqa-04", "ending": "cut", "reward": 0.0},
                     {"run": "right", "task": "gpqa-04", "ending": "final", "reward": 0.0})
    judge.main(["--runs", str(tmp_path / "runs"), "--work", str(tmp_path / "work"), "--rows", str(rows)])
    unread, cut, right = [json.loads(line) for line in rows.read_text().splitlines()]
    assert "graded" not in unread and cut["graded"]["status"] == "no_answer"
    assert right["reward"] == 1.0 and right["graded"]["status"] == "graded"
    assert "no answer can be read from its log: unread" in capsys.readouterr().out


GPQA_ROW = {"Question": "Which of these floats least?", "Correct Answer": "foam", "Incorrect Answer 1": "lead",
            "Incorrect Answer 2": "air", "Incorrect Answer 3": "paper"}


def test_gpqa_letters():
    text = gpqa_text(GPQA_ROW, ["air", "foam", "lead", "paper"])
    assert judge.gpqa_reference(text, GPQA_ROW)[0] == "B"
    with pytest.raises(ValueError):
        judge.gpqa_reference(gpqa_text(GPQA_ROW, ["air", "foam", "lead", "glass"]), GPQA_ROW)
    assert judge.grade_gpqa("Reasoning...\nThe correct answer is (B)", text, GPQA_ROW)["score"] == 1.0
    assert judge.grade_gpqa("The correct answer is (A)", text, GPQA_ROW)["score"] == 0.0
    assert judge.grade_gpqa("The correct answer is (B)\nThe correct answer is (C)", text, GPQA_ROW)["status"] == "unavailable"
    assert judge.grade_gpqa("foam, obviously", text, GPQA_ROW)["status"] == "unavailable"


def test_judge_decisions():
    hle = json.dumps({"extracted_final_answer": "4", "reasoning": "same", "correct": "yes", "confidence": 90, "strict": True})
    assert judge.decision("hle", hle) == 1.0 and judge.decision("hle", hle.replace('"yes"', '"no"')) == 0.0
    assert judge.decision("hle", "{}") is None
    assert judge.decision("browsecomp", "extracted_final_answer: Ada\nreasoning: ok\ncorrect: yes\nconfidence: 100") == 1.0
    assert judge.decision("browsecomp", "correct: no") == 0.0
    assert judge.decision("browsecomp", "correct: yes\ncorrect: no") is None


def test_graded_rows_are_left_alone(tmp_path):
    rows = [{"run": "a", "task": "gpqa-04", "ending": "final"}, {"run": "b", "task": "terminal-02", "ending": "final"},
            {"run": "c", "task": "browsecomp-06", "ending": "cut", "graded": {"status": "graded"}}]
    assert [r["run"] for r in judge.to_grade(rows)] == ["a"]
    path = rows_file(tmp_path, *rows)
    judge.write_rows(path, {"a": {"reward": 1.0, "graded": {"status": "graded"}}})
    after = [json.loads(line) for line in path.read_text().splitlines()]
    assert after[0]["reward"] == 1.0 and after[1:] == rows[1:]


def test_an_upstream_prompt_is_read_without_running_the_file(tmp_path, monkeypatch):
    source = b'import nothing_here\nPLAIN = "Question: {q}"\nPADDED = """\nJudge {q}\n""".strip()\n'
    monkeypatch.setattr(data, "read", lambda name: source)
    assert data.prompt("x.py", "PLAIN") == "Question: {q}" and data.prompt("x.py", "PADDED") == "Judge {q}"


class Server:
    """Answers the app server's requests the way Codex does, one turn."""

    def __init__(self, *items, status="completed"):
        self.asked, self.items, self.status = [], items, status

    def request(self, method, params):
        self.asked.append((method, params))
        return {"thread": {"id": "t"}} if method == "thread/start" else {"turn": {"id": "u"}}

    def events(self):
        for item in self.items:
            yield {"method": "item/completed", "params": {"threadId": "t", "turnId": "u", "item": item}}
        yield {"method": "turn/completed", "params": {"threadId": "t", "turn": {"id": "u", "status": self.status}}}


def test_one_judge_turn(tmp_path):
    from adapters.questions import luna
    answer_ = {"type": "agentMessage", "text": "correct: yes"}
    server = Server({"type": "reasoning"}, answer_)
    messages = [{"role": "system", "content": "S"}, {"role": "user", "content": "Q"}]
    assert luna.turn(server, messages, tmp_path, None) == "correct: yes"
    (_, thread), (_, turn) = server.asked
    assert thread["baseInstructions"] == "S" and thread["model"] == "gpt-6-luna" and thread["sandbox"] == "read-only"
    assert turn["effort"] == "medium" and turn["input"] == [{"type": "text", "text": "Q"}] and "outputSchema" not in turn
    for bad in (Server(answer_, answer_), Server(answer_, status="failed"), Server({"type": "commandExecution"}, answer_)):
        with pytest.raises(RuntimeError):
            luna.turn(bad, messages, tmp_path, None)
