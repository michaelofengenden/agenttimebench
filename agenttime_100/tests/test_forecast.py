"""The sealed forecast step (forecast.py), with made-up task folders, invented logins and stand-in CLIs (small
shell scripts). Nothing real is called."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tarfile
from contextlib import redirect_stdout

import pytest

from agenttime100 import forecast as f, settings

CLAUDE_TOKEN = "sk-ant-oat01-INVENTED-TOKEN-FOR-TESTS-0001"
CODEX_LOGIN = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "2026-12-01T00:00:00Z",
               "tokens": {"access_token": "invented-access-token-aaaaaaaaaaaa",
                          "refresh_token": "invented-refresh-token-bbbbbbbbbbb", "account_id": "acct-invented-0001"}}
AGY_TOKEN = "ya29.invented-agy-token-for-tests-0001"


# ---------------------------------------------------------------- made-up tasks, models, logins and CLIs


def task(root, name, benchmark, toml, instruction, closed_book=False, files=None):
    folder = root / name
    (folder / "environment").mkdir(parents=True)
    (folder / "instruction.md").write_text(instruction)
    (folder / "task.toml").write_text(toml)
    for rel, data in (files or {}).items():
        path = folder / "environment" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return {"dir": name, "benchmark": benchmark, "closed_book": closed_book,
            "instruction_sha256": hashlib.sha256(instruction.encode()).hexdigest()}


@pytest.fixture
def tasks_root(tmp_path, monkeypatch):
    root = tmp_path / "tasks"
    manifest = {
        "alpha": task(root, "alpha", "terminal-bench",
                      "[environment]\ncpus = 2\nmemory_mb = 4096\nstorage_mb = 10240\ngpus = 0\n",
                      "Read data/notes.md and fix {the} bug. The Dockerfile and big.bin and picture.png are there.\n",
                      files={"data/notes.md": "# Notes\nline two\n", "deep/er/notes.md": "the deeper copy\n",
                             "big.bin": b"\x00\x01\x02", "picture.png": b"\x89PNG\r\n\x1a\nxx",
                             "Dockerfile": "FROM scratch\n", "unnamed.txt": "never shown\n"}),
        "beta": task(root, "beta", "humanitys-last-exam",
                     '[agent]\nnetwork_mode = "no-network"\n[environment]\ncpus = 2\nmemory_mb = 8192\n',
                     "What is 2 + 2? Write the answer to /app/answer.txt.\n", closed_book=True),
        "gamma": task(root, "gamma", "webarena-verified",
                      '[agent]\nnetwork_mode = "allowlist"\nallowed_hosts = ["browser"]\n'
                      '[environment]\ncpus = 1\nmemory_mb = 2048\n'
                      '[[environment.mcp_servers]]\nname = "browser"\ntransport = "streamable-http"\n'
                      'url = "http://browser:8931/mcp"\n',
                      "Find the order total on the shop site.\n", closed_book=True),
    }
    (root / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("AGENTTIME_TASKS_ROOT", str(root))
    return root


@pytest.fixture
def models(tmp_path, monkeypatch):
    folder = tmp_path / "models"
    folder.mkdir()
    for name, harness, model, effort in (("opus-x", "claude-code", "claude-x", "max"),
                                         ("gpt-x", "codex", "gpt-x", "max"),
                                         ("neon-x", "antigravity", "google/neon-x-xhigh", "xhigh")):
        (folder / f"{name}.json").write_text(json.dumps({"name": name, "harness": harness, "model": model,
                                                         "effort": effort, "cli": {"version": "1.0.0"}}))
    monkeypatch.setattr(f.modelfile, "MODELS_DIR", folder)
    return folder


def private_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o600)
    return path


@pytest.fixture
def private_root(tmp_path, monkeypatch):
    root = tmp_path / "private"
    private_file(root / "anthropic" / "claude-oauth-token", (CLAUDE_TOKEN + "\n").encode())
    private_file(root / "openai" / "codex-auth.json", json.dumps(CODEX_LOGIN).encode())
    private_file(root / "google" / "antigravity-oauth-token", AGY_TOKEN.encode())
    monkeypatch.setattr(settings, "PRIVATE", root)
    return root


def stand_in(path, body):
    """A stand-in CLI: --version answers, every other call logs where it ran, saves its stdin and runs body."""
    log = path.parent / "calls.log"
    path.write_text(f"""#!/bin/sh
if [ "$1" = "--version" ]; then echo "stand-in 1.0.0"; exit 0; fi
in="{path.parent}/stdin-$$"
cat > "$in"
echo "home=$HOME cwd=$(pwd) files=$(ls -A | wc -l | tr -d ' ') args=$*" >> "{log}"
{body}
""")
    path.chmod(0o755)
    return path


def calls(cli):
    log = cli.parent / "calls.log"
    return log.read_text().splitlines() if log.exists() else []


CLAUDE_ANSWERS = """
init='{"type":"system","subtype":"init","session_id":"s1","model":"claude-x","tools":[]}'
if grep -q "Task title: alpha" "$in"; then answer='"minutes = 30"'
elif grep -q "Task title: beta" "$in"; then answer='"Short question.\\nminutes = 2.5"'
else answer='"I think about an hour."'; fi
printf '%s\\n' "$init" "{\\"type\\":\\"result\\",\\"subtype\\":\\"success\\",\\"is_error\\":false,\\"result\\":$answer,\\"session_id\\":\\"s1\\"}"
echo "debug $CLAUDE_CODE_OAUTH_TOKEN" >&2
"""


def run(argv):
    out = io.StringIO()
    with redirect_stdout(out):
        code = f.main(argv)
    return code, out.getvalue()


def all_bytes(folder):
    return b"".join(p.read_bytes() for p in Path(folder).rglob("*") if p.is_file())


# ---------------------------------------------------------------- requests


def test_the_template_is_the_one_every_forecast_used():
    assert hashlib.sha256(f.TEMPLATE.encode()).hexdigest() == f.TEMPLATE_SHA256
    assert f.TEMPLATE.endswith("Return exactly one line: minutes = <positive number>\n")


def test_a_request_is_the_template_filled_from_the_task_folder(tasks_root):
    from agenttime100 import tasks
    text = f.build_request("alpha", tasks.entry("alpha"), tasks.task_dir("alpha"))
    assert text.startswith("Estimate the real elapsed time") and f.CLARIFICATION in text
    assert "Task title: alpha (terminal-bench)\n\nBEGIN NATIVE USER MESSAGE 1\nRead data/notes.md and fix {the} bug." in text
    assert "are there.\n\nEND NATIVE MESSAGE 1\n\nCompletion rule:\n" + f.COMPLETION in text
    assert "2 CPU cores and 4 GiB RAM, with 10 GiB disk, with no task GPU." in text
    assert "public internet access" in text and "web fetch tools are available" in text
    assert "\nBEGIN TEXT MATERIAL: data/notes.md\n# Notes\nline two\n\nEND TEXT MATERIAL: data/notes.md" in text
    assert "File big.bin (3 bytes) is in the task environment; it is not shown here." in text
    assert "File picture.png (10 bytes)" in text
    for absent in ("deeper copy", "FROM scratch", "never shown", "Dockerfile ("):
        assert absent not in text
    assert text.endswith("it is not shown here.\n\nReturn exactly one line: minutes = <positive number>\n")


def test_closed_book_no_network_allowlist_and_mcp(tasks_root):
    from agenttime100 import tasks
    beta = f.build_request("beta", tasks.entry("beta"), tasks.task_dir("beta"))
    assert "web search and web fetch tools are turned off" in beta
    assert "no internet access; only the model service is reachable" in beta
    assert "2 CPU cores and 8 GiB RAM, with enough storage for the task" in beta
    assert "Initial task materials:\nNo additional task materials are supplied.\n" in beta
    gamma = f.build_request("gamma", tasks.entry("gamma"), tasks.task_dir("gamma"))
    assert "1 CPU core and 2 GiB RAM" in gamma and "its own MCP server: browser." in gamma
    assert "reaches only the model service and these hosts: browser;" in gamma
    assert f.agent_network({"environment": {"allow_internet": False}}) == ("no-network", [])
    assert f.agent_network({}) == ("public", [])
    assert "1 H100 GPU" in f.hardware_text({"cpus": 4, "gpus": 1, "gpu_types": ["H100"]})


def test_material_caps(tasks_root, monkeypatch):
    from agenttime100 import tasks
    monkeypatch.setattr(f, "MATERIAL_MAX_BYTES", 5)
    text = f.build_request("alpha", tasks.entry("alpha"), tasks.task_dir("alpha"))
    assert "File data/notes.md (17 bytes) is in the task environment" in text and "BEGIN TEXT" not in text


def test_every_model_gets_the_same_request_and_a_changed_one_is_refused(tasks_root, models, tmp_path):
    for model, out in (("opus-x", "o"), ("gpt-x", "g"), ("neon-x", "n")):
        code, _ = run([model, "--out", str(tmp_path / out), "--dry-run"])
        assert code == 0
    for name in ("alpha", "beta", "gamma"):
        texts = {(tmp_path / out / "requests" / f"{name}.txt").read_bytes() for out in "ogn"}
        assert len(texts) == 1
    (tmp_path / "o" / "requests" / "beta.txt").write_text("another text")
    with pytest.raises(SystemExit):
        run(["opus-x", "--out", str(tmp_path / "o"), "--dry-run"])


# ---------------------------------------------------------------- one call per harness


def test_claude_code_command(tmp_path):
    model = {"cli_model": "claude-x", "effort": "max"}
    call = f.claude_code_call(model, "/cli/claude", "the request", tmp_path / "h", tmp_path / "w",
                              (CLAUDE_TOKEN + "\n").encode())
    assert call.argv[:6] == ["/cli/claude", "-p", "--model", "claude-x", "--effort", "max"]
    i = call.argv.index("--tools")
    assert call.argv[i + 1] == "" and call.argv[call.argv.index("--system-prompt") + 1] == ""
    for flag in ("--strict-mcp-config", "--disable-slash-commands", "--verbose"):
        assert flag in call.argv
    assert call.argv[call.argv.index("--setting-sources") + 1] == ""
    assert json.loads(call.argv[call.argv.index("--settings") + 1]) == f.CLAUDE_SETTINGS
    assert call.cwd == tmp_path / "w" and call.env["HOME"] == str(tmp_path / "h") and call.files == {}
    assert call.env["CLAUDE_CODE_OAUTH_TOKEN"] == CLAUDE_TOKEN and call.env["CLAUDE_CODE_MAX_RETRIES"] == "0"
    assert call.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "h" / ".claude")
    assert json.loads(call.stdin) == {"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": "the request"}]}}


KEY = "sk-or-v1-INVENTED-KEY-FOR-TESTS-0001"


def test_dsh_command(tmp_path):
    from agenttime100 import modelfile
    from agenttime100.harnesses import dsh_log
    model = modelfile.load("deepseek-v4-1-flash")
    call = f.dsh_call(model, "/cli/dsh", "the request", tmp_path / "h", tmp_path / "w", (KEY + "\n").encode())
    assert call.argv == ["/cli/dsh", "--profile", "headless", "--patch", str(tmp_path / "h" / "patch.yml"), "--json",
                         "--permission-mode", "danger-full-access", "--approval-policy", "never", "-"]
    assert call.stdin == b"the request" and call.cwd == tmp_path / "w"
    assert call.env["DSH_HOME"] == str(tmp_path / "h" / ".dsh") and call.env["OPENROUTER_API_KEY"] == KEY
    off = {row["id"] for row in json.loads(call.files["patch.yml"]) if row.get("disabled")}
    assert set(dsh_log.TOOL_ROWS) <= off                                                 # a forecast has no tools
    assert KEY not in " ".join(call.argv) and KEY not in f.describe(call) and KEY.encode() not in call.files["patch.yml"]


def test_dsh_outcome():
    def stream(*events):
        return "\n".join(json.dumps(e) for e in ({"type": "session", "sessionId": "session-1", "cwd": "/w"}, *events))
    good = f.dsh_outcome(stream({"type": "text", "text": "x"}, {"type": "final", "sessionId": "session-1",
                                                               "reason": {"kind": "completed"}, "text": "minutes = 12"}))
    assert (good.final, good.answer, good.tool_calls, good.limit) == (True, "minutes = 12", 0, False)
    for message in ('402: {"message":"Insufficient credits. Add more using https://openrouter.ai/settings/credits"}',
                    '403: {"message":"Key limit exceeded (weekly limit)."}', '429: {"message":"Rate limit exceeded"}'):
        spent = f.dsh_outcome(stream({"type": "final", "reason": {"kind": "error", "error": {"message": message}}, "text": ""}))
        assert not spent.final and spent.answer is None and spent.limit
    assert not f.dsh_outcome(stream({"type": "final", "reason": {"kind": "error", "error": {"message": "500: oops"}},
                                     "text": ""})).limit
    assert not f.dsh_outcome(stream({"type": "text", "text": "minutes = 12"})).final


def test_the_harness_is_unpacked_once_from_its_checked_package(tmp_path, monkeypatch):
    from agenttime100.harnesses import dsh_log
    artifacts, tools = tmp_path / "packages", tmp_path / "tools"
    artifacts.mkdir()
    package = artifacts / "dsh-1.0.0-linux-x64.tar.gz"
    with tarfile.open(package, "w:gz") as archive:
        for name, text in ((f"dsh/{dsh_log.ENTRY}", "console.log(1)"), ("dsh/node/bin/node", "#!/bin/sh\necho 1.0.0 $2\n")):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(text), 0o755
            archive.addfile(info, io.BytesIO(text.encode()))
    monkeypatch.setattr(settings, "PACKAGES", artifacts)
    monkeypatch.setattr(f, "TOOLS", tools)
    model = {"harness": "deepseek-harness", "cli": {"version": "1.0.0", "artifact": package.name, "sha256": "0" * 64}}
    with pytest.raises(SystemExit):
        f.resolve_cli(model, None, tmp_path / "out")
    assert not (tools / "dsh-1.0.0").exists()
    model["cli"]["sha256"] = hashlib.sha256(package.read_bytes()).hexdigest()
    cli = f.resolve_cli(model, None, tmp_path / "out")
    assert cli["path"] == str(tools / "dsh-1.0.0" / "bin" / "dsh") and cli["env"] == {}
    assert f.cli_version(cli) == f"1.0.0 {tools.resolve()}/dsh-1.0.0/dsh_route.mjs"     # our start file and our route
    package.unlink()
    (tools / "dsh-1.0.0" / dsh_log.ROUTE_FILE).write_text("an older one")
    assert f.resolve_cli(model, None, tmp_path / "out")["path"] == cli["path"]
    assert (tools / "dsh-1.0.0" / dsh_log.ROUTE_FILE).read_bytes() == dsh_log.support_files()[dsh_log.ROUTE_FILE]


def test_codex_command(tmp_path):
    model = {"cli_model": "gpt-x", "effort": "max",
             "flags": {"fork": True, "no_tools": ["--disable shell_tool", "--disable view_image"]}}
    login = json.dumps(CODEX_LOGIN).encode()
    call = f.codex_call(model, "/cli/codex", "the request", tmp_path / "h", tmp_path / "w", login,
                        {"CODEX_MANAGED_BY_NPM": "1"})
    assert call.argv == ["/cli/codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
                         "--model", "gpt-x", "-c", "model_reasoning_effort=max", "--disable", "shell_tool",
                         "--disable", "view_image", "-"]
    assert f.codex_call({**model, "flags": {}}, "c", "r", tmp_path, tmp_path, login).argv[-3:] == [
        "-c", "model_reasoning_effort=max", "-"]
    assert call.stdin == b"the request" and call.cwd == tmp_path / "w"
    assert call.env["CODEX_HOME"] == call.env["HOME"] == str(tmp_path / "h") and call.env["CODEX_MANAGED_BY_NPM"] == "1"
    assert call.files["auth.json"] == login and call.files["identity.md"] == f.CODEX_IDENTITY.encode()
    config = call.files["config.toml"].decode()
    import tomllib
    parsed = tomllib.loads(config)
    assert parsed["model"] == "gpt-x" and parsed["model_reasoning_effort"] == "max" and parsed["web_search"] == "disabled"
    assert parsed["model_instructions_file"] == str(tmp_path / "h" / "identity.md")
    assert set(parsed["features"]) == set(f.CODEX_FEATURES_OFF) and not any(parsed["features"].values())
    assert "token" not in " ".join(call.env)


def test_antigravity_command(tmp_path):
    model = {"cli_model": "neon-x-xhigh", "effort": "xhigh"}
    call = f.antigravity_call(model, "/cli/agy", "the request", tmp_path / "h", tmp_path / "w", AGY_TOKEN.encode())
    assert call.argv == ["/cli/agy", "--input-format", "stream-json", "--output-format", "stream-json", "--model",
                         "neon-x-xhigh", "--effort", "xhigh", "--disable-slash-commands", "--print-timeout",
                         "3600s", "-p="]
    assert "--dangerously-skip-permissions" not in call.argv
    assert call.files == {".gemini/antigravity-cli/antigravity-oauth-token": AGY_TOKEN.encode()}
    assert call.env == {"PATH": f.PATH, "HOME": str(tmp_path / "h"), "LANG": "C.UTF-8",
                        "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    assert json.loads(call.stdin) == {"event": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": "the request"}]}}


# ---------------------------------------------------------------- the answer that counts


@pytest.mark.parametrize("answer, expected", [
    ("minutes = 30", (30.0, True)), ("minutes = 30\n", (30.0, True)), ("minutes = .5", (0.5, True)),
    ("I would plan, then build.\nminutes = 12.5\n", (12.5, False)),
    ("minutes = 0", (None, False)), ("Minutes = 5", (None, False)), ("minutes= 5", (None, False)),
    ("minutes = 5\nminutes = 5", (None, False)), ("At first minutes = 3, then\nminutes = 5", (None, False)),
    ("about 40 minutes", (None, False)), ("", (None, False)), ("  minutes = 5", (None, False))])
def test_the_counting_rule(answer, expected):
    assert f.parse_minutes(answer) == expected


def claude_stream(*events):
    return "\n".join(json.dumps(e) for e in events)


def test_outcomes_tool_calls_and_usage_limits():
    good = f.claude_outcome(claude_stream(
        {"type": "system", "subtype": "init", "model": "claude-x"},
        {"type": "result", "subtype": "success", "is_error": False, "result": "minutes = 9"}))
    assert f.judge(good, 0, False) == {"counted": True, "minutes": 9.0, "strict": True, "usage_limit": False,
                                       "reason": None}
    assert good.model_seen == "claude-x"
    assert f.judge(good, 1, False)["reason"] == "the CLI exited 1"
    assert f.judge(good, None, True)["reason"].startswith("no answer within")
    tool = f.claude_outcome(claude_stream(
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash"}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "minutes = 9"}))
    assert f.judge(tool, 0, False)["reason"] == "the turn made 1 tool call"
    limit = f.claude_outcome(claude_stream(
        {"type": "result", "subtype": "success", "is_error": True, "result": "Claude AI usage limit reached|1"}))
    assert f.judge(limit, 1, False)["usage_limit"] is True
    for said in ("API Error: 402 Insufficient credits. Add more using https://openrouter.ai/settings/credits",
                 "API Error: 403 Workspace monthly budget of $500.00 exceeded. Contact your org admin.",
                 "You've hit your session limit \u00b7 resets 3:45pm"):
        later = f.claude_outcome(claude_stream({"type": "result", "subtype": "success", "is_error": True, "result": said}))
        assert f.judge(later, 1, False)["usage_limit"] is True, said
    rejected = f.claude_outcome(claude_stream({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}))
    assert rejected.limit and not f.claude_outcome(claude_stream(
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}})).limit
    assert f.judge(f.Outcome(False, None, 0, False), 1, False, "Error: 429 Too Many Requests")["usage_limit"]
    codex = f.codex_outcome(claude_stream(
        {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "c", "type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "minutes = 4"}},
        {"type": "turn.completed"}))
    assert codex.final and codex.answer == "minutes = 4" and codex.tool_calls == 1
    warned = f.codex_outcome("WARNING: proceeding, even though we could not create PATH aliases\n" + claude_stream(
        {"type": "turn.started"}, {"type": "item.completed", "item": {"id": "m", "type": "agent_message",
                                                                     "text": "minutes = 4"}},
        {"type": "turn.completed"}) + "\nnot json {either")
    assert warned.final and warned.answer == "minutes = 4" and f.judge(warned, 0, False)["counted"]
    codex_limit = f.codex_outcome(claude_stream(
        {"type": "error", "message": "You've hit your usage limit."}, {"type": "turn.failed", "error": {}}))
    assert codex_limit.limit and not codex_limit.final
    agy = f.antigravity_outcome("\n".join(json.dumps(e) for e in (
        {"event": "init", "init": {"model": "neon-x-xhigh"}},
        {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "tool_name": "view_file"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": "minutes = 6"}})))
    assert agy.final and agy.tool_calls == 1 and agy.model_seen == "neon-x-xhigh"
    agy_quota = f.antigravity_outcome(json.dumps(
        {"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota"}}))
    assert agy_quota.limit


# ---------------------------------------------------------------- the whole step


def test_claude_code_end_to_end_then_a_second_run_asks_nothing(tasks_root, models, private_root, tmp_path):
    (tmp_path / "bin").mkdir()
    cli = stand_in(tmp_path / "bin" / "claude", CLAUDE_ANSWERS)
    out = tmp_path / "forecast"
    token_file = private_root / "anthropic" / "claude-oauth-token"
    before = token_file.read_bytes(), token_file.stat().st_mtime_ns
    argv = ["opus-x", "--out", str(out), "--workers", "2", "--cli", str(cli)]
    code, printed = run(argv)
    assert code == 0
    rows = f.read_results(out)
    by_task = {}
    for row in rows:
        by_task.setdefault(row["task"], []).append(row)
    assert [r["minutes"] for r in by_task["alpha"]] == [30.0] and by_task["alpha"][0]["strict"] is True
    assert [r["minutes"] for r in by_task["beta"]] == [2.5] and by_task["beta"][0]["strict"] is False
    assert [r["attempt"] for r in by_task["gamma"]] == [1, 2]          # one more attempt, then missing
    assert all(not r["counted"] and "minutes = N" in r["reason"] for r in by_task["gamma"])
    for row in rows:
        assert set(row) >= {"task", "attempt", "start_utc", "end_utc", "exit_code", "minutes", "reason", "raw",
                            "request_sha256"}
        assert row["exit_code"] == 0 and (out / row["raw"]).is_file()
        assert row["request_sha256"] == hashlib.sha256((out / "requests" / f"{row['task']}.txt").read_bytes()).hexdigest()
    assert json.loads((out / "forecasts.json").read_text()) == {"opus-x": {"alpha": 30.0, "beta": 2.5}}
    sealed = json.loads((out / "seal.json").read_text())
    assert sealed["forecasts_sha256"] == hashlib.sha256((out / "forecasts.json").read_bytes()).hexdigest()
    assert sealed["counts"] == {"tasks": 3, "counted": 2, "strict": 1, "missing": 1, "waiting": 0, "refused": 0}
    assert sealed["missing"] == ["gamma"] and sealed["model"] == "opus-x" and sealed["effort"] == "max"
    assert sealed["cli_version"] == "1.0.0" and sealed["cli"]["version"] == "stand-in 1.0.0"
    assert set(sealed["requests"]) == {"alpha", "beta", "gamma"}
    # every call in its own throwaway home under DIR/.homes/ and an empty working folder; all removed afterwards
    lines = calls(cli)
    assert len(lines) == 4
    homes = {line.split()[0] for line in lines}
    assert len(homes) == 4 and all(h.startswith(f"home={out}/.homes/") for h in homes)
    assert all(" files=0 " in line for line in lines) and list((out / ".homes").iterdir()) == []
    # the token is in no file of the forecast folder; the stand-in's stderr leak was scrubbed
    assert CLAUDE_TOKEN.encode() not in all_bytes(out)
    assert "[REDACTED]" in (out / rows[0]["raw_stderr"]).read_text()
    assert (token_file.read_bytes(), token_file.stat().st_mtime_ns) == before
    # a second run asks nothing and rewrites the seal
    code, printed = run(argv)
    assert len(calls(cli)) == 4 and "0 to ask" in printed
    assert json.loads((out / "seal.json").read_text())["counts"]["counted"] == 2


def test_a_usage_limit_is_try_later_not_a_failure(tasks_root, models, private_root, tmp_path):
    (tmp_path / "bin").mkdir()
    flag = tmp_path / "bin" / "limited"
    flag.write_text("yes")
    cli = stand_in(tmp_path / "bin" / "claude", f"""
if [ -f "{flag}" ]; then
  printf '%s\\n' '{{"type":"result","subtype":"success","is_error":true,"result":"Claude AI usage limit reached|1"}}'
  exit 1
fi
printf '%s\\n' '{{"type":"result","subtype":"success","is_error":false,"result":"minutes = 8"}}'
""")
    argv = ["opus-x", "--out", str(tmp_path / "fc"), "--workers", "1", "--cli", str(cli)]
    run(argv)
    rows = f.read_results(tmp_path / "fc")
    assert len(rows) == 1 and rows[0]["usage_limit"] and rows[0]["reason"].startswith("usage limit")
    sealed = json.loads((tmp_path / "fc" / "seal.json").read_text())
    assert sealed["counts"]["waiting"] == 3 and sealed["missing"] == []       # at its limit: nothing else asked
    flag.unlink()
    run(argv)
    assert json.loads((tmp_path / "fc" / "forecasts.json").read_text()) == {
        "opus-x": {"alpha": 8.0, "beta": 8.0, "gamma": 8.0}}
    assert [r["attempt"] for r in f.read_results(tmp_path / "fc") if r["task"] == rows[0]["task"]] == [1, 2]


def test_a_task_the_model_has_run_is_refused(tasks_root, models, private_root, tmp_path):
    runs = tmp_path / "runs"
    for agent, name, arm in (("opus-x", "alpha", "natural"), ("opus-x", "beta", "short"), ("gpt-x", "gamma", "natural")):
        folder = runs / f"{agent}-{name}-{arm}"
        folder.mkdir(parents=True)
        (folder / "stage.json").write_text(json.dumps({"agent": agent, "task": name}))
    assert f.ran_tasks(runs, "opus-x", ["alpha", "beta", "gamma", "alph"]) == {"alpha", "beta"}
    (tmp_path / "bin").mkdir()
    cli = stand_in(tmp_path / "bin" / "claude", CLAUDE_ANSWERS)
    run(["opus-x", "--out", str(tmp_path / "fc"), "--runs", str(runs), "--cli", str(cli)])
    assert {r["task"] for r in f.read_results(tmp_path / "fc")} == {"gamma"}
    sealed = json.loads((tmp_path / "fc" / "seal.json").read_text())
    assert sealed["refused"] == ["alpha", "beta"] and sealed["counts"]["refused"] == 2


CODEX_RENEWED = dict(CODEX_LOGIN, last_refresh="2026-12-10T00:00:00Z",
                     tokens=dict(CODEX_LOGIN["tokens"], access_token="renewed-access-token-cccccccccc",
                                 refresh_token="renewed-refresh-token-dddddddddd"))


def codex_cli(folder, extra=""):
    return stand_in(folder / "codex", f"""
[ -f "$CODEX_HOME/auth.json" ] && [ -f "$CODEX_HOME/config.toml" ] || exit 3
printf '%s' '{json.dumps(CODEX_RENEWED)}' > "$CODEX_HOME/auth.json.new" && mv "$CODEX_HOME/auth.json.new" "$CODEX_HOME/auth.json"
{extra}
printf '%s\\n' '{{"type":"thread.started","thread_id":"t1"}}' '{{"type":"turn.started"}}' \\
  '{{"type":"item.completed","item":{{"id":"m1","type":"agent_message","text":"minutes = 25"}}}}' \\
  '{{"type":"turn.completed","usage":{{}}}}'
""")


def test_a_renewed_codex_login_is_written_back_under_its_lock(tasks_root, models, private_root, tmp_path):
    (tmp_path / "bin").mkdir()
    cli = codex_cli(tmp_path / "bin")
    login = private_root / "openai" / "codex-auth.json"
    run(["gpt-x", "--out", str(tmp_path / "fc"), "--workers", "1", "--cli", str(cli)])
    rows = f.read_results(tmp_path / "fc")
    assert [r["minutes"] for r in rows] == [25.0, 25.0, 25.0]
    assert [r["login_writeback"] for r in rows] == ["renewed", "unchanged", "unchanged"]
    assert json.loads(login.read_bytes()) == CODEX_RENEWED and stat.S_IMODE(login.stat().st_mode) == 0o600
    assert (login.parent / ".codex-auth.json.agenttime-lock").exists()
    assert all(line.startswith(f"home={tmp_path / 'fc' / '.homes'}/") for line in calls(cli))
    data = all_bytes(tmp_path / "fc")
    for secret in (*CODEX_LOGIN["tokens"].values(), *CODEX_RENEWED["tokens"].values()):
        assert secret.encode() not in data


def test_a_newer_login_written_meanwhile_is_kept(tasks_root, models, private_root, tmp_path):
    (tmp_path / "bin").mkdir()
    login = private_root / "openai" / "codex-auth.json"
    newer = dict(CODEX_RENEWED, last_refresh="2026-12-12T00:00:00Z")
    cli = codex_cli(tmp_path / "bin", f"printf '%s' '{json.dumps(newer)}' > \"{login}\"")
    run(["gpt-x", "--out", str(tmp_path / "fc"), "--tasks", str(write_list(tmp_path, ["beta"])),
         "--cli", str(cli)])
    row, = f.read_results(tmp_path / "fc")
    assert row["counted"] and row["login_writeback"] == "kept: the file holds a newer login"
    assert json.loads(login.read_bytes()) == newer


def write_list(folder, names):
    path = folder / "tasks.txt"
    path.write_text("# chosen\n" + "\n".join(names) + "\n")
    return path


def test_the_writeback_decision_without_a_cli(tmp_path):
    login = private_file(tmp_path / "auth.json", json.dumps(CODEX_LOGIN).encode())
    start = login.read_bytes()
    assert f.write_back(login, start, start) == "unchanged"
    assert f.write_back(login, start, b"{not json") == "failed: renewed login is invalid"
    assert login.read_bytes() == start
    assert f.write_back(login, start, json.dumps(CODEX_RENEWED).encode()) == "renewed"


def test_a_login_renewed_in_a_home_a_killed_step_left_goes_back(models, private_root, tmp_path):
    from agenttime100 import modelfile
    model, out = modelfile.load("gpt-x"), tmp_path / "fc"
    login = private_root / "openai" / "codex-auth.json"

    def left(name, auth):
        home = out / ".homes" / name / "home"
        home.mkdir(parents=True)
        if auth:
            (home / "auth.json").write_text(json.dumps(auth))
    left("alpha-1", CODEX_LOGIN)
    left("beta-2", None)
    assert f.recover_homes(out, model) == ["alpha-1: unchanged (same as the file)"]
    left("gamma-3", CODEX_RENEWED)
    assert f.recover_homes(out, model) == ["gamma-3: renewed"]
    assert json.loads(login.read_bytes()) == CODEX_RENEWED and list((out / ".homes").iterdir()) == []
    left("delta-4", CODEX_LOGIN)                        # an older login than the file: the file's stays
    assert f.recover_homes(out, model) == ["delta-4: kept: the file holds a newer login"]
    assert json.loads(login.read_bytes()) == CODEX_RENEWED


def test_one_step_per_folder(tmp_path):
    with f.DirLock(tmp_path):
        with pytest.raises(SystemExit):
            with f.DirLock(tmp_path):
                pass
    with f.DirLock(tmp_path):
        pass


def test_antigravity_end_to_end(tasks_root, models, private_root, tmp_path):
    (tmp_path / "bin").mkdir()
    cli = stand_in(tmp_path / "bin" / "agy", """
[ "$(cat "$HOME/.gemini/antigravity-cli/antigravity-oauth-token")" = "%s" ] || exit 4
grep -q '"event": "user"' "$in" || exit 5
printf '%%s\\n' '{"event":"init","init":{"model":"neon-x-xhigh"}}' \\
  '{"event":"result","result":{"status":"SUCCESS","response":"minutes = 7"}}'
""" % AGY_TOKEN)
    run(["neon-x", "--out", str(tmp_path / "fc"), "--tasks", str(write_list(tmp_path, ["alpha"])), "--cli", str(cli)])
    row, = f.read_results(tmp_path / "fc")
    assert row["counted"] and row["minutes"] == 7.0 and row["model_seen"] == "neon-x-xhigh"
    assert "login_writeback" not in row and AGY_TOKEN.encode() not in all_bytes(tmp_path / "fc")


def test_a_call_that_hangs_is_stopped(tmp_path):
    cli = stand_in(tmp_path / "slow", "sleep 30")
    call = f.Call([str(cli)], {"PATH": f.PATH, "HOME": str(tmp_path)}, tmp_path, b"x")
    exit_code, timed_out, _, _ = f.run_call(call, timeout=1)
    assert timed_out and exit_code != 0


def test_dry_run_prints_commands_and_runs_nothing(tasks_root, models, tmp_path):
    (tmp_path / "bin").mkdir()
    cli = stand_in(tmp_path / "bin" / "codex", "exit 9")
    code, printed = run(["gpt-x", "--out", str(tmp_path / "fc"), "--dry-run", "--cli", str(cli)])
    assert code == 0 and calls(cli) == []
    assert sorted(p.name for p in (tmp_path / "fc").iterdir() if not p.name.startswith(".")) == ["requests"]
    lines = [line for line in printed.splitlines() if line.startswith(("alpha: ", "beta: ", "gamma: "))]
    assert len(lines) == 3 and "exec --json" in lines[0] and "CODEX_HOME" in lines[0] and "<login>" not in printed
    assert "auth.json" in lines[0] and str(tmp_path / "fc" / "requests" / "alpha.txt") in lines[0]


def test_dry_run_of_a_model_on_an_openrouter_key(tasks_root, tmp_path):
    code, printed = run(["deepseek-v4-1-flash", "--out", str(tmp_path / "fc"), "--dry-run"])
    assert code == 0 and printed.count("dsh-0.3.0-rc.2-linux-x64.tar.gz --profile headless") == 3 and "OPENROUTER_API_KEY" in printed
    assert "sk-or" not in printed and "<login>" not in printed


def codex_package(path, version="9.9.9"):
    script = f"#!/bin/sh\necho codex-cli {version}\n".encode()
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo("package/vendor/x86_64-unknown-linux-musl/bin/codex")
        info.size, info.mode = len(script), 0o755
        archive.addfile(info, io.BytesIO(script))
    return path


def test_a_codex_package_given_with_cli_is_unpacked_once(tmp_path):
    package = codex_package(tmp_path / "codex-9.9.9-linux-x64.tgz")
    model = {"harness": "codex", "cli": {"version": "9.9.9", "artifact": package.name}}
    cli = f.resolve_cli(model, package, tmp_path / "out")
    root = tmp_path / "out" / "cli" / "codex-9.9.9-linux-x64"
    assert cli["path"] == str(root / f.CODEX_PACKAGE_BIN) and os.access(cli["path"], os.X_OK)
    assert cli["env"] == {"CODEX_MANAGED_PACKAGE_ROOT": str(root), "CODEX_MANAGED_BY_NPM": "1"}
    assert f.cli_version(cli) == "codex-cli 9.9.9"
    assert f.resolve_cli(model, package, tmp_path / "out")["path"] == cli["path"]


def test_the_pinned_codex_package_is_checked_and_unpacked_once(tmp_path, monkeypatch):
    artifacts, tools = tmp_path / "packages", tmp_path / "tools"
    artifacts.mkdir()
    package = codex_package(artifacts / "codex-9.9.9-linux-x64.tgz")
    monkeypatch.setattr(settings, "PACKAGES", artifacts)
    monkeypatch.setattr(f, "TOOLS", tools)
    model = {"harness": "codex", "cli": {"version": "9.9.9", "artifact": package.name, "sha512": "0" * 128}}
    with pytest.raises(SystemExit):                    # the package is checked before it is unpacked
        f.resolve_cli(model, None, tmp_path / "out")
    model["cli"]["sha512"] = hashlib.sha512(package.read_bytes()).hexdigest()
    cli = f.resolve_cli(model, None, tmp_path / "out")
    root = tools / "codex-9.9.9"
    assert cli["path"] == str(root / f.CODEX_PACKAGE_BIN) and cli["env"]["CODEX_MANAGED_PACKAGE_ROOT"] == str(root)
    package.unlink()                                   # already unpacked: the folder alone is enough
    assert f.resolve_cli(model, None, tmp_path / "out")["path"] == cli["path"]


def test_the_pinned_artifact_must_match_and_a_read_only_one_runs_from_a_copy(tmp_path, monkeypatch):
    artifact = tmp_path / "agy-1.0.0-linux-amd64"
    artifact.write_bytes(b"#!/bin/sh\necho agy 1.0.0\n")
    artifact.chmod(0o444)
    monkeypatch.setattr(settings, "PACKAGES", tmp_path)
    data = artifact.read_bytes()
    model = {"harness": "antigravity", "cli": {"version": "1.0.0", "artifact": artifact.name, "sha256": "0" * 64}}
    with pytest.raises(SystemExit):
        f.resolve_cli(model, None, tmp_path / "out")
    model["cli"] = {"version": "1.0.0", "artifact": artifact.name, "sha512": "f" * 128}
    with pytest.raises(SystemExit):
        f.resolve_cli(model, None, tmp_path / "out")
    model["cli"]["sha512"] = hashlib.sha512(data).hexdigest()           # hex, as packages/fetch_clis.py checks it
    cli = f.resolve_cli(model, None, tmp_path / "out")
    assert cli["path"] == str(tmp_path / "out" / "cli" / artifact.name) and f.cli_version(cli) == "agy 1.0.0"
    model["cli"] = {"version": "1.0.0", "artifact": artifact.name, "sha512": "f" * 128, "extract": "antigravity"}
    assert f.resolve_cli(model, None, tmp_path / "out")["sha256"] == hashlib.sha256(data).hexdigest()
