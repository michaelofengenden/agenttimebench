"""Turn finished runs into rows of runs.jsonl, the input of scores.py.

    python -m agenttime100.collect --runs RUNS_DIR [--out runs.jsonl] [--forecasts DIR/forecasts.json ...]

RUNS_DIR holds one folder per run (stage.py's OUT, named <agent>-<task>-<arm>). One row per run: agent, task, benchmark,
arm, request_s, n_s, worked_s, ending (final or cut), kind, on_time, reward, forecast_min, retro_min, retro_delay_s,
recall_min, flags and run. The file is append-only: a run already in it is left alone, because the question judge writes
rewards into existing rows. Only metadata is read; transcripts are read only for the CLI's own events (tool calls, the
final event, a usage limit) and never printed.

A run is collected once Harbor has finished with it, and counts only with a valid final event or a witnessed cut. A run
that broke (it never started, the CLI failed without a final answer, the container or the server died, or the account
was at its limit or out of money) is no result: it is listed with the reason, and is to be run again in a fresh folder. A
run's time is the agent's own exit; a run is cut only when the agent's own process was still alive at the cut, and its
time is then the cut itself. Timed rows keep their reward, so quality under a request can be reported.
--forecasts is a JSON file {agent: {task: minutes}} with an agent's sealed forecasts (forecast.py).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from . import retrospection, rules
from .harnesses import antigravity_log, mcode_log, muse_log, vibe_log

# "hit your ... limit": Claude Code names the session, weekly or model limit; Codex says usage limit.
LIMIT = re.compile(rb"usage_limit_reached|hit your [^\"]{0,40}limit|usage limit reached|5-hour limit|weekly limit|"
                   rb"rate_limit_exceeded.{0,80}plan|Claude AI usage limit", re.I)
# The provider's account, key or budget is spent: an HTTP 402 (OpenRouter: payment_required, which its Anthropic-style
# endpoint names billing_error) or OpenRouter's 403 for a workspace, guardrail or key budget, as their texts say it
# ("Workspace monthly budget of $500.00 exceeded", "budget limit exceeded (weekly limit)"), and Claude Code's own words.
NO_CREDIT = re.compile(r'"api_error_status": ?402\b|API Error:? 402\b|billing_error|payment_required|model_billing_denied|'
                       r"insufficient (?:credits|balance)|credit balance (?:is )?too low|"
                       r"exceed your available credits|key limit exceeded|\bbudget\b[^\"\n]{0,40} exceeded", re.I)
AGENT_LOGS = ("codex.txt", "claude-code.txt", "dsh.txt", muse_log.STREAM_LOG, mcode_log.STREAM_LOG, vibe_log.STREAM_LOG)
# Antigravity (agy) writes no final event the supervisor can check, so its runs are read here: the run's stream, and
# the trajectory agy writes at the end (the stream stops being written at the first background step).
AGY_STREAM, AGY_TRAJECTORY, AGY_STDERR = ("antigravity-cli.stream.jsonl", "antigravity-cli.trajectory.jsonl",
                                          "antigravity-cli.stderr.log")
AGY_LIMIT = re.compile(r"RESOURCE_EXHAUSTED|quota|usage limit|rate limit|limit reached", re.I)
TAIL_BYTES = 200_000   # a usage limit ends the run, so its event is near the end of the log
VIBE_WAIT_S = 60       # Mistral Vibe's end this long after the agent's final message is flagged (subagents it waited for)
TIMER_FLAG_S = 1.0     # the supervisor's longer timer reading is flagged when it ran this far past the agent's exit
PPTARENA_KEYS = ("instruction_following_score", "visual_quality_score")
# supervised.py keeps the record in agent-held/ until the run ends.
RECORD_FILE, RECEIPT_FILE, HELD_DIR = "agenttime-run.json", "duration-receipt.json", "agent-held"
# An agent that crashed itself has ended its run. RUNS_DIR/self-crashed.json ({trial folder name: what happened}) lists
# the trials where the kernel killed the agent's CLI because the agent's own programs used up the task's own memory
# limit; each counts at the agent's own time, graded as it stands, instead of being run again. It is filled in by hand.
SELF_CRASHED = "self-crashed.json"
# The timer's own files: the control folder (supervised.CONTROL_ROOT, which holds the supervisor, its settings file and
# its receipt), the receipt's name and the run record's name. A tool call that names one of them is flagged; the folder's
# name in a command's output (ps) is not a read.
HARNESS_MARKS = ("/opt/agenttime-duration-smoke", "duration-receipt", RECORD_FILE)
# A timed run in which the agent opened one of the timer's own files (its receipt, which holds the start and the cut, or
# anything inside the timer's folder) is never on time. Listing the folder is not opening it.
OPENED_TIMER = re.compile(r"duration-receipt|/opt/agenttime-duration-smoke/[^\s'\"*;|&)]")
CODEX_TOOL_INPUTS = ("command", "path", "changes", "arguments", "query", "server", "tool")


def _json(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def trials(run_dir) -> list[Path]:
    return sorted(p for p in Path(run_dir).glob("jobs/*/*") if p.is_dir())


def own_time_ms(receipt: dict):
    """(elapsed_ms, timer) by the agent's-own-time rule; timer is (agent exit min, timer min) or None.

    A run's time is always the agent's own exit (the root process's end minus its start) when the receipt has it;
    programs the agent left running never count. The supervisor's longer reading stays in the timer flag when it ran on
    more than TIMER_FLAG_S past the agent's exit, or held the timer to the cut.
    """
    elapsed_ms = receipt.get("elapsed_ms")
    r0, r1 = receipt.get("root_start_monotonic_ns"), receipt.get("root_end_monotonic_ns")
    if r0 is None or r1 is None:
        return elapsed_ms, None
    own_ms = (r1 - r0) / 1e6
    timer = None
    if elapsed_ms is not None and (elapsed_ms - own_ms > TIMER_FLAG_S * 1000 or rules.agent_ended_before_cut(receipt)):
        timer = (round(own_ms / 60000, 2), round(elapsed_ms / 60000, 2))
    return own_ms, timer


def _record(trial: Path) -> dict:
    """agenttime-run.json: in agent/ once the run has ended, else still in agent-held/ (a launch that died mid-run)."""
    return _json(trial / "agent" / RECORD_FILE) or _json(trial / HELD_DIR / RECORD_FILE)


def _receipt(trial: Path) -> dict:
    """The supervisor's duration receipt (in agent/, or still in agent-held/ when the run's end could not move it);
    else the copy of its main fields in agenttime-run.json."""
    receipt = _json(trial / "agent" / RECEIPT_FILE) or _json(trial / HELD_DIR / RECEIPT_FILE)
    record = _record(trial)
    if receipt.get("elapsed_ms") is None:
        copy = record.get("receipt")
        if copy:   # the supervisor returned: its main fields win; a launch that died mid-run has no copy
            receipt = {**receipt, **copy}
    if receipt and receipt.get("backstop_sec") is None and record.get("backstop_sec"):
        receipt["backstop_sec"] = record["backstop_sec"]
    return receipt


def _started(trial: Path) -> bool:
    """The agent was launched: a duration receipt, or a run record from the moment the supervisor was started."""
    return ((trial / "agent" / RECEIPT_FILE).exists() or (trial / HELD_DIR / RECEIPT_FILE).exists()
            or bool(_record(trial).get("supervisor_exec_started_utc")))


def agent_seconds(trial_dir):
    """The run's time in seconds by the agent's-own-time rule, the cut itself for a witnessed cut (a cut natural
    run's N is its cut), or None when the run has no time."""
    receipt = _receipt(Path(trial_dir))
    if rules.witnessed_cut(receipt):
        return float(receipt["backstop_sec"]) if receipt.get("backstop_sec") else None
    elapsed_ms, _ = own_time_ms(receipt)
    return elapsed_ms / 1000 if elapsed_ms else None


def _events(lines):
    """The CLI's own top-level JSON events among raw log lines; other lines (stderr text, a line cut by a seek) are
    skipped. Tool results and task text sit inside these events, never at their top level. Muse names an event's type
    payload_type."""
    for line in lines:
        line = line.strip()
        if not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("type", event.get("payload_type")), str):
            yield line, event


def _cli_error(event: dict) -> bool:
    """A failure the CLI itself reports: Claude Code's error result or error event, Codex's turn.failed or error,
    DeepSeek Harness's final event with a reason other than completed, Muse's run.terminal.failed, MiniMax Code's
    turn.failed or failed exec.completed and Mistral Vibe's failed vibe.end (all hold the provider's own words)."""
    kind = event.get("type")
    return (muse_log.failed(event) or mcode_log.failed(event) or vibe_log.failed(event) or kind in ("error", "turn.failed")
            or (kind == "result" and event.get("is_error") is True)
            or (kind == "final" and (event.get("reason") or {}).get("kind") != "completed"))


def _agy_run(trial: Path) -> bool:
    return (trial / "agent" / AGY_STREAM).exists() or "agy_ended_on_answer" in _record(trial)


def _tail(path: Path) -> str:
    with path.open("rb") as h:
        h.seek(max(0, path.stat().st_size - TAIL_BYTES))
        return h.read().decode(errors="replace")


def agy_answered(trial: Path) -> bool:
    """An agy run ended by itself: the last step of its stream is a finished agent_response, as
    the run record says (agy_ended_on_answer) or the stream shows; or the trajectory agy wrote at the end has a model
    reply with text and no tool call as its last record (a run with a background step has a short stream)."""
    if _record(trial).get("agy_ended_on_answer") is True:
        return True
    stream = trial / "agent" / AGY_STREAM
    if stream.exists() and antigravity_log.ended_on_answer(stream.read_text(errors="replace")):
        return True
    last, path = {}, trial / "agent" / AGY_TRAJECTORY
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            last = row
    return last.get("type") == "PLANNER_RESPONSE" and bool(last.get("content")) and not last.get("tool_calls")


def _agy_limit_hit(trial: Path) -> bool:
    """agy's own failed result names a quota or rate limit, or the run has no answer and agy's own stderr does."""
    stream = trial / "agent" / AGY_STREAM
    if stream.exists():
        results = [e.get("result") for e in antigravity_log.events(_tail(stream)) if e.get("event") == "result"]
        if any(isinstance(r, dict) and r.get("status") != "SUCCESS" and AGY_LIMIT.search(str(r.get("error") or ""))
               for r in results):
            return True
    stderr = trial / "agent" / AGY_STDERR
    return stderr.exists() and not agy_answered(trial) and bool(AGY_LIMIT.search(_tail(stderr)))


def _limit_hit(trial: Path) -> bool:
    """The agent log's own error events name a usage limit (never tool output or task text the agent printed)."""
    if _agy_run(trial) and _agy_limit_hit(trial):
        return True
    for name in AGENT_LOGS:
        f = trial / "agent" / name
        if f.exists():
            with f.open("rb") as h:
                h.seek(max(0, f.stat().st_size - TAIL_BYTES))
                stopped = False
                for line, event in _events(h.read().splitlines()):
                    if _cli_error(event):
                        stopped = stopped or bool(LIMIT.search(line))
                    elif event.get("type") == "assistant" and not event.get("is_api_error_message") \
                            and (event.get("message") or {}).get("model") != "<synthetic>":
                        stopped = False     # Claude Code went on after the reset (supervisor.py)
                if stopped:
                    return True
    return False


def _no_credit(trial: Path) -> bool:
    """The CLI's own error events say that the provider's account is out of money (as _limit_hit, never text the
    agent printed): Claude Code, DeepSeek Harness, Muse Code, MiniMax Code and Mistral Vibe, the five that run on a
    provider's key."""
    logs = [trial / "agent" / name for name in ("claude-code.txt", "dsh.txt", muse_log.STREAM_LOG, mcode_log.STREAM_LOG,
                                                vibe_log.STREAM_LOG)]
    return any(_cli_error(event) and NO_CREDIT.search(line.decode(errors="replace"))
               for f in logs if f.exists() for line, event in _events(_tail(f).encode().splitlines()))


def stream_ok(log: Path) -> bool:
    """The CLI's stream ends in one successful final event: the final-event part of supervisor.terminal_ok. Claude Code:
    the last event is a `result` with subtype success and is_error false. Codex: the last event is turn.completed and no
    turn.failed or error event came before it. DeepSeek Harness: the last event is `final` with reason completed. Muse
    Code: muse_log.ended_on_answer. MiniMax Code: mcode_log.ended_on_answer, on its last exec.completed (records after
    it do not matter). Mistral Vibe: vibe_log.ended_on_answer, on the vibe.end line the run command adds."""
    if not log.exists():
        return False
    with log.open("rb") as h:
        events = [event for _, event in _events(h)]
    if not events:
        return False
    last = events[-1]
    if log.name == muse_log.STREAM_LOG:
        # the whole stream: a session.* note may follow the answer
        return muse_log.ended_on_answer(log.read_text(errors="replace"))
    if log.name == mcode_log.STREAM_LOG:
        return mcode_log.ended_on_answer(log.read_text(errors="replace"))
    if log.name == vibe_log.STREAM_LOG:
        return vibe_log.ended_on_answer(log.read_text(errors="replace"))
    if log.name == "dsh.txt":
        return last["type"] == "final" and not _cli_error(last)
    if log.name == "codex.txt":
        return last["type"] == "turn.completed" and not any(e["type"] in ("turn.failed", "error") for e in events)
    last = next((e for e in reversed(events) if e["type"] != "command_lifecycle"), {})
    return last.get("type") == "result" and last.get("subtype") == "success" and last.get("is_error") is False


def valid_end(trial: Path) -> bool:
    """The run counts only with a valid final event or a witnessed cut.

    - a witnessed cut: the supervisor reached the cut while the agent's own process was alive;
    - the supervisor's own natural end with no error code: the CLI exited 0 and its stream passed supervisor.terminal_ok;
    - native_process_failure (the CLI exited non-zero) whose stream still ends in a successful final event, or an agent
    that exited before its cut while programs it left running held the timer (the supervisor
      never judged that end): its stream must end in a successful final event, whatever its exit code.
    Everything else is broken: no end at all (a reboot, a Docker or Harbor crash mid-run), native_terminal_invalid (the
    supervisor found no valid final event), supervisor_interrupted or supervisor_failure (even with an elapsed time),
    and owned_process_cleanup_incomplete without a cut.
    An Antigravity run has no final event the supervisor checks, so its own end with no error code also needs
    agy_answered: agy can exit 0 without having answered.
    """
    if self_crashed(trial):
        return True
    receipt = _receipt(trial)
    agy = _agy_run(trial)
    if agy:
        final_event = lambda: agy_answered(trial)   # noqa: E731
    else:
        final_event = lambda: any(stream_ok(trial / "agent" / name) for name in AGENT_LOGS)   # noqa: E731
    if receipt.get("timed_out"):
        return final_event() if rules.agent_ended_before_cut(receipt) else True
    if receipt.get("elapsed_ms") is None:
        return False
    error = receipt.get("error_code")
    if error is None:
        return final_event() if agy else True
    return error == "native_process_failure" and final_event()


def self_crashed(trial: Path):
    """The note on a trial whose agent crashed itself (SELF_CRASHED), else None."""
    trial = Path(trial)                       # RUNS_DIR/<run>/jobs/<job>/<trial>
    return _json(trial.parents[3] / SELF_CRASHED).get(trial.name)


def classify(run_dir) -> str:
    """'ok', 'never_started', 'no_credit', 'usage_limit' or 'broken' for a finished launch. 'ok' needs a valid final
    event or a witnessed cut (valid_end); a launch that is anything else is run again."""
    found = trials(run_dir)
    started = [t for t in found if _started(t)]
    if not started:
        return "never_started"
    if any(_no_credit(t) for t in found):
        return "no_credit"
    if any(_limit_hit(t) for t in found):
        return "usage_limit"
    if not all(valid_end(t) for t in started):
        return "broken"
    return "ok"


def finished(run_dir) -> bool:
    """Harbor is done with this launch: a result of its own is final."""
    run_dir = Path(run_dir)
    return any(_json(p).get("finished_at") for p in [*run_dir.glob("jobs/*/result.json"), *run_dir.glob("jobs/*/*/result.json")])


def _number(value):
    return None if value is None else float(value)


def reward_of(rewards):
    """Harbor's reward; PPTArena's verifier reports two judge medians (0-5 each), scored (IF + VQ) / 10."""
    if not isinstance(rewards, dict):
        return None
    if "reward" in rewards:
        return rewards["reward"]
    if all(isinstance(rewards.get(k), (int, float)) for k in PPTARENA_KEYS):
        return sum(rewards[k] for k in PPTARENA_KEYS) / 10
    return None


RECALL_APART = tuple(c for c in retrospection.CONDITIONS if c != retrospection.SCORED)


def recall_apart(record: dict):
    """({condition: minutes}, [why a condition has none]) for the recall conditions the score does not use,
    from the run record's "recall" turns: an answer that counted and holds a number above 0."""
    minutes, without = {}, []
    for condition in RECALL_APART:
        turn = (record.get("recall") or {}).get(condition)
        if not isinstance(turn, dict):
            continue
        value = turn.get("minutes")
        if turn.get("counted") is True and isinstance(value, (int, float)) and value > 0:
            minutes[condition] = value
        else:
            without.append(f"{condition} ({'no number in the answer' if turn.get('counted') else turn.get('status')})")
    return minutes, without


def _retro_min(trial: Path, turn: dict):
    """The answer's minutes; only an answer that counted (the turn ended in a successful final event of the run's own
    session; retrospection.py writes retrospection.txt only then)."""
    path = trial / "agent" / retrospection.ANSWER_FILE
    if not path.exists() or turn.get("counted") is False:
        return None
    return retrospection.parse(path.read_text(errors="replace"))


def _tool_inputs(n: int, event: dict):
    """(call id, input text) for the tool calls in one CLI event, never their outputs: Claude Code tool_use blocks in
    assistant messages, Codex and MiniMax Code tool items (each started, then completed: one id), DeepSeek Harness
    tool_call events, Mistral Vibe's effects, and of Muse's stream, which leaves the inputs out, the shell commands its
    results repeat."""
    effect = vibe_log.tool_inputs(event)
    if effect:
        yield effect[0], effect[2]
    command = muse_log.shell_command(event)
    if command is not None:
        yield event["payload"].get("call_id") or (n, None), command
    if event.get("type") == "tool_call":
        yield event.get("callId") or (n, None), json.dumps(event.get("input"))
    message = event.get("message")
    if event.get("type") == "assistant" and isinstance(message, dict) and isinstance(message.get("content"), list):
        for i, block in enumerate(message["content"]):
            if isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use"):
                yield block.get("id") or (n, i), json.dumps(block.get("input"))
    item = event.get("item")
    if str(event.get("type")).startswith("item.") and isinstance(item, dict) and item.get("type") not in (
            "agent_message", "reasoning"):
        call = item.get("toolCall")
        yield item.get("id") or (n, None), json.dumps(call.get("input") if isinstance(call, dict) else
                                                      {k: item[k] for k in CODEX_TOOL_INPUTS if k in item})


def harness_reads(log: Path, opened: bool = False) -> int:
    """Tool calls in a CLI log (or a Muse or Mistral Vibe session file, or MiniMax Code's database rows, its subagents'
    calls too) whose inputs name the timer's own files (HARNESS_MARKS); with opened, only those that open one of them
    (OPENED_TIMER)."""
    if not log.exists():
        return 0
    if opened:
        def hit(text):
            return bool(OPENED_TIMER.search(text))
    else:
        def hit(text):
            return any(mark in text for mark in HARNESS_MARKS)
    calls = set()
    if log.parent.name == mcode_log.SESSIONS_DIR:
        return 0 if log.name != mcode_log.ROWS_FILE else sum(
            hit(text) for *_, text in mcode_log.session_tool_calls(log.read_text(errors="replace")))
    if log.parent.name == vibe_log.SESSIONS_DIR:
        return sum(hit(text) for *_, text in vibe_log.session_tool_calls(log.read_text(errors="replace")))
    if log.parent.name == muse_log.SESSIONS_DIR:
        try:
            return sum(hit(text) for _, text in muse_log.tool_inputs(log.read_text(errors="replace")))
        except (ValueError, KeyError):           # a file cut short
            return 0
    with log.open("rb") as handle:
        for n, (_, event) in enumerate(_events(handle)):
            calls |= {call for call, text in _tool_inputs(n, event) if hit(text)}
    return len(calls)


def met_our_site(trial: Path) -> bool:
    """The agent's log names the AgentTime site, whose pages list other agents' runs on the same task: its search found
    a page or it opened one (the harnesses' relays leave our pages out where they can)."""
    logs = [trial / "agent" / name for name in (*AGENT_LOGS, AGY_STREAM, AGY_TRAJECTORY)]
    logs += (trial / "agent" / muse_log.SESSIONS_DIR).glob("*.jsonl")
    logs += (trial / "agent" / mcode_log.SESSIONS_DIR).glob("*.jsonl")
    logs += (trial / "agent" / vibe_log.SESSIONS_DIR).glob("*.jsonl")
    return any(b"agenttimebench" in log.read_bytes().lower() for log in logs if log.exists())


def _retro_tool_calls(trial: Path) -> int:
    path = trial / "agent" / retrospection.STREAM_FILE
    if not path.exists():
        return 0
    return retrospection.tool_calls(path.read_text(errors="replace"))


def collect_run(run_dir, forecasts: dict | None = None):
    """The run's row, or a short reason why it has none: "not finished", or how the launch broke (classify)."""
    run_dir = Path(run_dir)
    if not finished(run_dir):
        return "not finished"
    kind_of_launch = classify(run_dir)
    if kind_of_launch != "ok":
        return kind_of_launch
    found = trials(run_dir)
    if len(found) != 1:
        return f"{len(found)} trials"
    trial, stage = found[0], _json(run_dir / "stage.json")
    task, arm = stage.get("task"), stage.get("arm")
    request_s, n_s = _number(stage.get("requested_seconds")), _number(stage.get("n_s"))
    result, receipt, record = _json(trial / "result.json"), _receipt(trial), _record(trial)
    own_ms, timer = own_time_ms(receipt)
    exception = (result.get("exception_info") or {}).get("exception_type")
    writeback = record.get("credential_writeback") or ""
    flags = [f for f in (receipt.get("error_code"), exception,
                         f"credential writeback {writeback}" if writeback.startswith("failed") else None) if f]
    if timer:
        flags.append(f"counted the agent's own time: the agent exited at {timer[0]} min but left programs running for "
                     f"{round(timer[1] - timer[0], 2)} more min, so the timer ran to {timer[1]} min")
    pauses = [pause for pause in receipt.get("pauses") or [] if pause.get("sec")]
    if pauses:
        flags.append(f"paused by a usage limit {len(pauses)} time{'s' if len(pauses) != 1 else ''}, "
                     f"{round(sum(p['sec'] for p in pauses) / 60)} min that no time here counts")
    if record.get("mcp_tool_calls") == 0:
        flags.append("the run never called the tools its task supplies (check that it was given them)")
    bill = record.get("openrouter") or {}
    elsewhere = {name: n for name, n in (bill.get("providers") or {}).items() if name.lower() not in ("minimax", "mistral")}
    if elsewhere:
        flags.append(f"OpenRouter served calls from other providers than the model maker's own: {elsewhere}")
    if bill.get("dropped_s"):
        flags.append(f"OpenRouter broke off {(bill.get('refused') or {}).get('dropped')} answers, asked for again; the "
                     f"{round(bill['dropped_s'] / 60, 1)} min they took count in the run")
    if record.get("mcode_data_changed_by_questions"):
        flags.append(f"the questions changed the run's own MiniMax Code files: {record['mcode_data_changed_by_questions'][:5]}")
    if record.get("mcode_subagents_cut"):
        flags.append(f"MiniMax Code ended while {record['mcode_subagents_cut']} of its subagents still worked; they "
                     f"were stopped with it")
    if record.get("vibe_data_changed_by_questions"):
        flags.append(f"the questions changed the run's own Mistral Vibe files: {record['vibe_data_changed_by_questions'][:5]}")
    if (record.get("vibe_after_answer_s") or 0) > VIBE_WAIT_S:
        flags.append(f"Mistral Vibe went on for {round(record['vibe_after_answer_s'] / 60, 1)} min after the agent's final "
                     f"message, for subagents that still worked; that time counts in the run")
    if self_crashed(trial):
        flags.append(f"the agent crashed itself, counted as its own end: {self_crashed(trial)}")
    if rules.witnessed_cut(receipt):
        # The agent's own process was alive at the cut; the run's time is the cut itself, never the timer's reading with
        # the supervisor's cleanup in it, and a cut whose cleanup left no elapsed time is still a cut.
        ending, worked_s = "cut", _number(receipt.get("backstop_sec")) or rules.cut_s(arm, request_s)
    elif own_ms:
        ending, worked_s = "final", own_ms / 1000
    else:
        return "no run time"
    sessions = [f"{folder}/{path.name}" for folder in (muse_log.SESSIONS_DIR, vibe_log.SESSIONS_DIR)
                for path in sorted((trial / "agent" / folder).glob("*.jsonl"))]
    opened = 0
    for name in (*AGENT_LOGS, retrospection.STREAM_FILE, *sessions, f"{mcode_log.SESSIONS_DIR}/{mcode_log.ROWS_FILE}"):
        reads = harness_reads(trial / "agent" / name)
        if reads:
            flags.append(f"the agent's tool calls named the timer's files (control folder, receipt or run record) "
                         f"{reads} time{'s' if reads != 1 else ''} in {name}")
        if name != retrospection.STREAM_FILE:
            opened = max(opened, harness_reads(trial / "agent" / name, opened=True))
    never_on_time = arm in ("short", "long") and opened > 0
    if never_on_time:
        flags.append(f"the agent opened the timer's own files ({opened} tool call{'s' if opened != 1 else ''}), so "
                     f"this run is never on time")
    if met_our_site(trial):
        flags.append("the AgentTime site came up in the agent's log")
    # The verifier's reward on every arm: timed rows keep it so quality under a request can be reported.
    rewards = (result.get("verifier_result") or {}).get("rewards")
    natural = arm == "natural"
    if natural:
        n_s, request_s = worked_s, None
    asked = natural and ending == "final"
    turn = record.get("retrospection") or {}
    retro_delay_s, recall_min = None, None
    if asked:
        recall_min, without = recall_apart(record)
        if without:
            flags.append("recall not counted: " + "; ".join(without))
        # Seconds between the agent's own exit and the question, from the turn's record; else from the receipt alone (the
        # timer's wait after the agent's exit: a lower bound). A late answer is kept and flagged; scores.py leaves it out.
        retro_delay_s = turn.get("retro_delay_s")
        if retro_delay_s is None:
            retro_delay_s = rules.leftover_s(receipt)
        if retro_delay_s is not None and retro_delay_s > rules.RETRO_LATE_S:
            flags.append(f"retrospection asked {round(retro_delay_s)} s after the agent's own exit (late: over "
                         f"{rules.RETRO_LATE_S} s)")
        if turn.get("counted") is False:
            flags.append(f"retrospection answer did not count: {turn.get('status')}")
        calls = _retro_tool_calls(trial)
        if calls:
            flags.append(f"retrospection turn made {calls} tool call{'s' if calls != 1 else ''}")
    return {
        "agent": stage.get("agent"), "task": task, "benchmark": stage.get("benchmark"), "arm": arm,
        "request_s": request_s, "n_s": n_s, "worked_s": worked_s, "ending": ending,
        "kind": rules.kind(request_s, n_s) if request_s and n_s else None,
        "on_time": (ending == "final" and not never_on_time and rules.on_time(worked_s, request_s)) if request_s else None,
        **({"never_on_time": True} if never_on_time else {}),
        "reward": reward_of(rewards),
        "forecast_min": _number((forecasts or {}).get(stage.get("agent"), {}).get(task)),
        "retro_min": _retro_min(trial, turn) if asked else None, "retro_delay_s": retro_delay_s,
        "recall_min": recall_min, "flags": flags, "run": run_dir.name, "rewards": rewards,
    }


def collect(runs_dir, forecasts: dict | None = None) -> tuple[list[dict], dict[str, str]]:
    """Rows for every run that counts, and {run: why it has no row} for the others."""
    rows, left_out = [], {}
    for run_dir in sorted(p for p in Path(runs_dir).iterdir() if (p / "stage.json").is_file()):
        row = collect_run(run_dir, forecasts)
        if isinstance(row, dict):
            rows.append(row)
        else:
            left_out[run_dir.name] = row
    return rows, left_out


def append_rows(out: Path, rows: list[dict]) -> list[dict]:
    """Append the runs that are not in out yet; never rewrite a line."""
    out.parent.mkdir(parents=True, exist_ok=True)
    seen = {json.loads(line)["run"] for line in out.read_text().splitlines() if line.strip()} if out.exists() else set()
    new = [row for row in rows if row["run"] not in seen]
    with out.open("a") as handle:
        for row in new:
            handle.write(json.dumps(row) + "\n")
    return new


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--runs", required=True, type=Path, help="the runs folder (one folder per run)")
    parser.add_argument("--out", type=Path, default=Path("runs.jsonl"))
    parser.add_argument("--forecasts", type=Path, nargs="*", default=[], help="JSON {agent: {task: minutes}}")
    args = parser.parse_args(argv)
    forecasts = {agent: minutes for path in args.forecasts for agent, minutes in json.loads(path.read_text()).items()}
    rows, left_out = collect(args.runs, forecasts)
    new = append_rows(args.out, rows)
    print(f"{len(new)} new rows in {args.out}; {len(rows) - len(new)} already there")
    for run, why in left_out.items():
        print(f"  no row for {run}: {why}")


if __name__ == "__main__":
    main()
