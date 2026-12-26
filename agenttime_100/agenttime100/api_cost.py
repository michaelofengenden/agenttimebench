"""What each run would cost at public API prices, from the token counts in its own logs.

    python -m agenttime100.api_cost RUNS_DIR OUT.json

OUT.json maps each run to {usd, how, check?}. Counted: the agent's own work on the task, its helpers included. Not
counted: the forecast and the questions asked after the run. Calls above 272,000 input tokens cost more on GPT, so GPT
is priced call by call.
"""
import glob
import json
from multiprocessing import Pool
import os
from pathlib import Path
import sys

# Dollars per million tokens, list prices read on 25 December 2026 (openrouter.ai/api/v1/models; DeepSeek:
# api-docs.deepseek.com, off-peak). write_1h and write_5m: a prompt cache kept for an hour or for five minutes.
PRICES = {
    "claude-fable-5-2": {"in": 8, "out": 40, "read": .2, "write_5m": 10, "write_1h": 16},
    "claude-opus-5-6": {"in": 4, "out": 20, "read": .2, "write_5m": 5, "write_1h": 8},
    "claude-opus-5-5": {"in": 4, "out": 20, "read": .2, "write_5m": 5, "write_1h": 8},
    "claude-opus-5": {"in": 5, "out": 25, "read": .5, "write_5m": 6.25, "write_1h": 10},
    "gpt-6-3-astra": {"in": 8, "out": 40, "read": .4, "write": 10, "long": {"in": 16, "out": 60, "read": .8, "write": 20}},
    "gpt-6-2-sol": {"in": 2, "out": 10, "read": .1, "write": 2.5, "long": {"in": 4, "out": 15, "read": .2, "write": 5}},
    "gemini-4-neon": {"in": 3, "out": 15, "read": .15},
    "minimax-m4": {"in": .8, "out": 3.1, "read": .05},
    "mistral-5-flash": {"in": .21, "out": .6, "read": .025},
    "muse-ember-1-1": {"in": .07, "out": .35, "read": .002},
    "deepseek-v4-1-flash": {"in": .15, "out": .6, "read": .003},
}
LONG = 272_000


def lines(path, *need):
    with open(path, errors="replace") as f:
        for line in f:
            if all(word in line for word in need):
                try:
                    yield json.loads(line)
                except ValueError:
                    pass


def price(p, fresh, read, out, **writes):
    return (fresh * p["in"] + read * p["read"] + out * p["out"] + sum(n * p[k] for k, n in writes.items())) / 1e6


def claude_messages(folder):
    """{message id: (time, usage, model)} over every session file, each message once with its fullest usage."""
    found = {}
    for path in glob.glob(f"{folder}/sessions/projects/**/*.jsonl", recursive=True):
        for line in lines(path, '"usage"', '"assistant"'):
            m = line.get("message") or {}
            u, mid = m.get("usage"), m.get("id")
            if u and mid and (mid not in found or (u.get("output_tokens") or 0) > (found[mid][1].get("output_tokens") or 0)):
                found[mid] = (line.get("timestamp"), u, m.get("model"))
    return found


def claude_usd(agent, u, model=None):
    p = PRICES.get((model or "").replace(".", "-")) or PRICES[agent]
    w = u.get("cache_creation") or {}
    hour = w.get("ephemeral_1h_input_tokens") or 0
    five = w.get("ephemeral_5m_input_tokens") or 0
    if not hour + five:
        hour = u.get("cache_creation_input_tokens") or 0
    return price(p, u.get("input_tokens") or 0, u.get("cache_read_input_tokens") or 0, u.get("output_tokens") or 0,
                 write_1h=hour, write_5m=five)


def claude(agent, folder):
    log = f"{folder}/claude-code.txt"
    said = [r["total_cost_usd"] for r in lines(log, '"total_cost_usd"', '"result"') if r.get("type") == "result"]
    seen = {(r.get("message") or {}).get("id") for r in lines(log, '"assistant"') if r.get("type") == "assistant"}
    messages = claude_messages(folder)
    usd = sum(claude_usd(agent, u, model) for mid, (_, u, model) in messages.items() if mid in seen)
    whole = sum(claude_usd(agent, u, model) for _, u, model in messages.values())
    if said and max(said) >= usd:
        return {"usd": max(said), "how": "claude code total", "check": usd, "whole": whole}
    return {"usd": usd, "how": "session messages", "check": max(said, default=None), "whole": whole}   # cut, or gone on


def codex(agent, folder):
    p, files = PRICES[agent], sorted(glob.glob(f"{folder}/sessions/**/rollout-*.jsonl", recursive=True), key=os.path.basename)
    usd, end, helpers = 0.0, None, 0
    for path in files:
        events = list(lines(path, '"timestamp"'))
        if not events:
            continue
        if end is None:
            end = events[-1]["timestamp"]
        elif events[0]["timestamp"] >= end:
            continue                                            # a looking-back question, asked after the run
        else:
            helpers += 1
        last = None
        for e in events:
            info = (e.get("payload") or {}).get("info") if (e.get("payload") or {}).get("type") == "token_count" else None
            if not info or info["total_token_usage"] == last:
                continue
            last, u = info["total_token_usage"], info["last_token_usage"]
            q = p["long"] if u["input_tokens"] > LONG else p
            write = u.get("cache_write_input_tokens") or 0
            usd += price(q, u["input_tokens"] - u["cached_input_tokens"] - write, u["cached_input_tokens"], u["output_tokens"], write=write)
    return {"usd": usd, "how": "codex calls", "helpers": helpers} if files else None


def neon(agent, folder):
    p, total, steps = PRICES[agent], None, {}
    for r in lines(f"{folder}/antigravity-cli.stream.jsonl", '"usage"'):
        if (r.get("result") or {}).get("usage"):
            total = r["result"]["usage"]
        s = r.get("step_update") or {}
        if s.get("usage"):
            steps[s.get("step_index", s.get("id", len(steps)))] = s["usage"]
    cost = lambda u: price(p, u.get("input_tokens") or 0, u.get("cache_read_tokens") or 0, u.get("output_tokens") or 0)
    by_step = sum(map(cost, steps.values()))
    if total:
        return {"usd": cost(total), "how": "antigravity total", "check": by_step}
    return {"usd": by_step, "how": "antigravity steps", "check": None}


def record(agent, folder):
    j = json.load(open(f"{folder}/agenttime-run.json"))
    t, bill = j.get("tokens"), (j.get("openrouter") or {}).get("cost_usd")
    usd = price(PRICES[agent], t["input"] - t["cached_input"], t["cached_input"], t["output"]) if t else None
    if bill is not None:
        return {"usd": bill, "how": "openrouter bill", "check": usd}
    calls = muse_calls(agent, folder) if agent.startswith("muse") else None
    if usd:
        return {"usd": usd, "how": "token totals", "check": calls}
    return {"usd": calls, "how": "session calls"}               # Muse Code writes no totals when the run is ended for it


def muse_calls(agent, folder):
    """The first session's own calls (the later sessions are looking-back questions), each once."""
    files = sorted(glob.glob(f"{folder}/muse-sessions/*.jsonl"))
    calls = {}
    for r in lines(files[0], '"goal_usage_attribution"', '"input_tokens"') if files else ():
        record = ((r.get("payload") or {}).get("event") or {}).get("record") or {}
        q = record.get("quantity") or {}
        if "input_tokens" in q:
            calls[record.get("usage_id") or r["id"]] = q
    return sum(price(PRICES[agent], q["input_tokens"] - q["cached_tokens"], q["cached_tokens"], q["output_tokens"]) for q in calls.values())


def deepseek(agent, folder):
    p, usd, seen = PRICES[agent], 0.0, set()
    for r in lines(f"{folder}/dsh.txt", '"usage"'):
        u, key = r.get("usage"), (r.get("turn"), r.get("step"), json.dumps(r.get("usage"), sort_keys=True))
        if r.get("type") == "status" and u and key not in seen:
            seen.add(key)
            usd += price(p, u.get("inputTokens") or 0, u.get("cacheReadTokens") or 0, u.get("outputTokens") or 0)
    return {"usd": usd, "how": "harness steps"}


def one(run_dir):
    agent, found = json.loads((run_dir / "stage.json").read_text())["agent"], None
    read = (claude if agent.startswith("claude") else codex if agent.startswith("gpt") else neon if agent.startswith("gemini")
            else deepseek if agent.startswith("deepseek") else record)
    for folder in run_dir.glob("jobs/*/*/agent"):
        try:
            got = read(agent, str(folder))
        except Exception as e:                                  # a run without a readable log is reported, never guessed
            got = {"usd": None, "how": f"{type(e).__name__}: {e}"[:200]}
        if got and (found is None or (got["usd"] or 0) > (found["usd"] or 0)):
            found = got
    return run_dir.name, found or {"usd": None, "how": "no log"}


if __name__ == "__main__":
    runs = sorted(path.parent for path in Path(sys.argv[1]).glob("*/stage.json"))
    with Pool() as pool:
        out = dict(pool.imap_unordered(one, runs, chunksize=4))
    Path(sys.argv[2]).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(len(out), "runs,", sum(1 for v in out.values() if not v["usd"]), "without a price")
