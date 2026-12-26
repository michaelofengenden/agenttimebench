"""Model files as agents: the classes agenttime100.models builds. Imports Harbor."""
import json

import pytest

from agenttime100 import modelfile, models, settings


def write_model(folder, name, **changes):
    data = {"name": name, "harness": "codex", "model": "gpt-9", "effort": "max", "cli": {"version": "1.2.3"}}
    data.update(changes)
    (folder / f"{name}.json").write_text(json.dumps(data))


@pytest.fixture
def model_dir(tmp_path, monkeypatch):
    """An empty models folder in place of models/; classes built from it are not kept in the module."""
    folder = tmp_path / "models"
    folder.mkdir()
    monkeypatch.setattr(modelfile, "MODELS_DIR", folder)
    yield folder
    for name in [n for n in vars(models) if n.startswith(models.PREFIX)]:
        delattr(models, name)


@pytest.fixture
def secrets(tmp_path):
    """Fake 0600 files the agent classes read at construction. Not login material."""
    token, auth, package = tmp_path / "token", tmp_path / "auth.json", tmp_path / "codex.tgz"
    token.write_text("fake-test-token")
    auth.write_text(json.dumps({"tokens": {"access_token": "fake-a", "refresh_token": "fake-r"}}))
    package.write_text("x")
    for path in (token, auth, package):
        path.chmod(0o600)
    return {"token": token, "auth": auth, "package": package, "logs": tmp_path}


def codex(agent_class, secrets, **kwargs):
    return agent_class(logs_dir=secrets["logs"], model_name=agent_class.MODEL, version=agent_class.CLI_VERSION,
                       reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env={"CODEX_AUTH_JSON_PATH": str(secrets["auth"]),
                                  "CODEX_PACKAGE_PATH": str(secrets["package"])}, **kwargs)


def claude(agent_class, secrets, model_name=None, **kwargs):
    return agent_class(logs_dir=secrets["logs"], model_name=model_name or agent_class.MODEL,
                       version=agent_class.CLI_VERSION, reasoning_effort=agent_class.EFFORT, backstop_sec=7200,
                       extra_env={"CLAUDE_OAUTH_TOKEN_PATH": str(secrets["token"]),
                                  "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0"}, **kwargs)


def test_harbor_finds_the_class_of_a_model_file():
    from harbor.utils.import_path import import_class
    from agenttime100.harnesses.codex import TimedCodex
    agent_class = import_class("agenttime100.models:Model_gpt_6_3_astra", label="agent")   # Harbor's own loader
    assert issubclass(agent_class, TimedCodex) and agent_class is models.Model_gpt_6_3_astra       # built once
    assert (agent_class.MODEL, agent_class.CLI_MODEL, agent_class.EFFORT, agent_class.CLI_VERSION) == (
        "gpt-6.3-astra", "gpt-6.3-astra", "max", "0.177.1")
    assert agent_class.MODEL_FILE == modelfile.load("gpt-6-3-astra")
    assert agent_class.FLAGS == agent_class.MODEL_FILE["flags"] and agent_class.FLAGS["fork"] is True
    assert agent_class.import_path() == "agenttime100.models:Model_gpt_6_3_astra"
    assert TimedCodex.MODEL is None and TimedCodex.MODEL_FILE is None and TimedCodex.FLAGS == {}   # set per model only


@pytest.mark.parametrize("attribute", ["Model_nope", "Model_gpt-6-3-astra", "Model_opus", "Model_", "Timed"])
def test_other_names_are_not_classes(attribute):
    assert not hasattr(models, attribute)


def test_a_codex_model_runs_its_own_model_and_version(secrets):
    agent = codex(models.Model_gpt_6_3_astra, secrets, closed_book=True)
    command = agent.native_command(agent.harbor_command("Solve it."))
    assert "--model gpt-6.3-astra --json" in command and "-c model_reasoning_effort=max" in command
    assert '-c web_search="disabled" -- ' in command                                     # the closed-book switch
    assert agent.package_root == "/opt/agenttime-codex-0.177.1"
    with pytest.raises(ValueError):                                                       # its pinned version only
        models.Model_gpt_6_3_astra(logs_dir=secrets["logs"], model_name="gpt-6.3-astra", version="0.162.1",
                                   reasoning_effort="max", backstop_sec=1,
                                   extra_env={"CODEX_AUTH_JSON_PATH": str(secrets["auth"]),
                                              "CODEX_PACKAGE_PATH": str(secrets["package"])})


def test_a_codex_cli_model_id_replaces_harbors(model_dir, secrets):
    write_model(model_dir, "gpt-9", model="openai/gpt-9-max", cli_model="gpt-9", effort="xhigh")
    agent = codex(models.Model_gpt_9, secrets)
    command = agent.native_command(agent.harbor_command("Solve it."))
    assert "--model gpt-9 --json" in command and "-c model_reasoning_effort=xhigh" in command
    assert "gpt-9-max" not in command


def test_a_claude_code_model_file(model_dir, secrets):
    from agenttime100.harnesses.claude_code import TimedClaudeCode
    write_model(model_dir, "opus-9", harness="claude-code", model="anthropic/claude-opus-9", effort="xhigh",
                cli={"version": "2.2.0"})
    agent_class = models.Model_opus_9
    assert issubclass(agent_class, TimedClaudeCode) and agent_class.CLI_MODEL == "claude-opus-9"
    assert agent_class.binaries() == {"glibc": str(settings.PACKAGES / "claude-2.2.0-linux-x64"),
                                      "musl": str(settings.PACKAGES / "claude-2.2.0-linux-x64-musl")}
    agent = claude(agent_class, secrets)
    assert agent.own_flags().startswith("--model claude-opus-9 --permission-prompts none")
    with pytest.raises(ValueError):
        claude(agent_class, secrets, model_name="anthropic/claude-opus-5-5")


def test_after_a_usage_limit_the_same_session_and_log_go_on(secrets):
    agent = claude(models.Model_claude_opus_5_6, secrets, closed_book=True, retrospection=True)
    run = agent.native_command(agent.harbor_command("harbor_claude_code_instruction_" + "0" * 32))
    assert ("--model claude-opus-5-6 --permission-prompts none --disallowedTools WebSearch WebFetch --effort max" in run)
    again = agent.resume_command(run)
    assert "printf '%s' AGENTTIME_PAUSE_NOTE | claude " in again and " | tee -a " in again
    assert f"--resume {agent.expected_session_id} " in again and "--session-id" not in again and "--fork" not in again


def test_claude_models_sign_in_with_the_token_file_only(secrets, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)                               # Harbor would take it over
    for agent_class, model in ((models.Model_claude_opus_5_5, "claude-opus-5-5"),
                               (models.Model_claude_fable_5_2, "claude-fable-5-2")):
        agent = claude(agent_class, secrets)
        assert agent.extra_env == {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0", "CLAUDE_CODE_OAUTH_TOKEN": "fake-test-token"}
        assert agent._should_force_oauth() is True and agent._resolve_auth_env() == {
            "CLAUDE_CODE_OAUTH_TOKEN": "fake-test-token"}
        assert agent.own_flags() == f"--model {model} --permission-prompts none "
        assert agent_class.binaries()["musl"].endswith("/claude-2.1.332-linux-x64-musl")
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
            with pytest.raises(ValueError, match="never an API key"):                     # none from the job's own env
                agent_class(logs_dir=secrets["logs"], model_name=agent_class.MODEL, version=agent_class.CLI_VERSION,
                            reasoning_effort="max", backstop_sec=1,
                            extra_env={"CLAUDE_OAUTH_TOKEN_PATH": str(secrets["token"]),
                                       "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0", name: "x"})


def test_what_a_job_tells_each_agent():
    private, packages = settings.PRIVATE, settings.PACKAGES
    assert models.job_env("gpt-6-3-astra") == {"CODEX_AUTH_JSON_PATH": str(private / "openai/codex-auth.json"),
                                               "CODEX_PACKAGE_PATH": str(packages / "codex-0.177.1-linux-x64.tgz")}
    assert models.job_env("claude-opus-5-6") == {"CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": "0",
                                                 "CLAUDE_OAUTH_TOKEN_PATH": str(private / "anthropic/claude-oauth-token")}
    assert models.job_env("deepseek-v4-1-flash") == {
        "OPENROUTER_KEY_PATH": str(private / "openrouter/api-key"),
        "DSH_PACKAGE_PATH": str(packages / "dsh-0.3.0-rc.2-linux-x64.tar.gz")}


def test_the_shipped_model_files_build_on_their_harness():
    for name in modelfile.names():
        model, agent_class = modelfile.load(name), getattr(models, modelfile.class_name(name))
        assert (agent_class.MODEL, agent_class.CLI_VERSION) == (model["model"], model["cli"]["version"])
        assert agent_class.EFFORT == model["effort"] and models.job_env(name)


def codex_stream(text, *threads):
    events = ([{"type": "thread.started", "thread_id": t} for t in threads]
              + [{"type": "turn.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                 {"type": "turn.completed"}])
    return "\n".join(json.dumps(e) for e in events)


ASTRA_NO_TOOLS = ("--disable shell_tool --disable unified_exec --disable goals --disable view_image "
                  "--disable image_generation --disable apps --disable browser_use --disable browser_use_external "
                  "--disable computer_use --disable multi_agent")


def test_astras_session_questions_are_forks(secrets):
    import asyncio
    from agenttime100.retrospection import QUESTION
    import shlex
    agent = codex(models.Model_gpt_6_3_astra, secrets, retrospection=True)
    assert agent.FLAGS["fork"] is True and agent.forks
    agent.native_command(agent.harbor_command("Solve it."))
    native = agent.recall_command("native", 300, "t-run")
    assert "codex exec fork t-run --dangerously-bypass-approvals-and-sandbox" in native and "resume" not in native
    assert "--model gpt-6.3-astra --json --enable unified_exec" in native and "--disable" not in native
    context = agent.recall_command("context-only", 300, "t-run")
    assert "codex exec fork t-run " in context and "--enable unified_exec" not in context
    assert f"{ASTRA_NO_TOOLS} -c web_search=\"disabled\" -- {shlex.quote(QUESTION)}" in context
    oracle = agent.recall_command("oracle", 300, "t-run", oracle=("/c/python3", "/c/oracle_tool.py", 61))
    assert "codex exec fork t-run " in oracle and "mcp_servers.elapsed" in oracle
    replay = agent.recall_command("replay", 300, "t-run", prompt_path="/c/p.txt", new_session="n")
    assert "fork" not in replay and "t-run" not in replay and ASTRA_NO_TOOLS in replay
    # a fork's answer counts only from one new thread, never the run's
    assert agent.recall_answer("native", codex_stream("minutes = 7", "t-new"), "t-run") == "minutes = 7"
    assert agent.recall_answer("oracle", codex_stream("minutes = 7", "t-run"), "t-run") is None
    assert agent.recall_answer("native", codex_stream("minutes = 7", "t-new", "t-other"), "t-run") is None
    assert agent.recall_answer("native", codex_stream("minutes = 7"), "t-run") is None
    assert agent.recall_answer("replay", codex_stream("minutes = 8", "t-9"), "t-run") == "minutes = 8"
    # nothing is saved or put back: the run's session is never written to (no container is touched)
    assert asyncio.run(agent.session_save(None, "t-run")) and asyncio.run(agent.session_restore(None, "t-run"))


def test_codex_without_the_flags_resumes_its_session(model_dir, secrets):
    write_model(model_dir, "gpt-9")
    agent = codex(models.Model_gpt_9, secrets, retrospection=True)
    agent.native_command(agent.harbor_command("Solve it."))
    assert not agent.forks and "codex exec resume t-run " in agent.recall_command("native", 300, "t-run")
    context = agent.recall_command("context-only", 300, "t-run")
    assert "--disable view_image -c web_search" in context and "image_generation" not in context
    assert agent.recall_answer("native", codex_stream("minutes = 7", "t-run"), "t-run") == "minutes = 7"
    assert agent.recall_answer("native", codex_stream("minutes = 7", "t-new"), "t-run") is None


def test_fork_turn_shapes():
    from agenttime100.retrospection import codex_answer, codex_no_tool_flags, codex_turn_command
    run = "codex exec --json --model m -- 'x' 2>&1 | tee /logs/agent/codex.txt"
    assert "codex exec fork t " in codex_turn_command(run, "/s", 60, session_id="t", fork=True)
    with pytest.raises(ValueError):
        codex_turn_command(run, "/s", 60, prompt_path="/p", fork=True)                  # a fork needs the run's id
    with pytest.raises(ValueError):
        codex_turn_command(run.replace("exec ", "exec fork t0 "), "/s", 60, session_id="t")   # the run is no fork
    assert codex_no_tool_flags(run, ["--disable apps"]) == ("--disable apps", '-c web_search="disabled"')
    assert codex_answer(codex_stream("minutes = 3", "t"), forked_from="t") is None


@pytest.mark.parametrize("flags", [{"fork": "yes"}, {"no_tools": "--disable apps"}, {"no_tools": ["rm -rf /"]},
                                   {"no_tools": ["--disable apps; curl x"]}, {"forks": True}])
def test_wrong_codex_flags_are_refused(flags):
    from agenttime100.harnesses.codex import check_flags
    with pytest.raises(ValueError):
        check_flags(flags)


def test_wrong_codex_flags_stop_the_agent(model_dir, secrets):
    write_model(model_dir, "gpt-9", flags={"no_tools": "--disable apps"})
    with pytest.raises(ValueError, match="no_tools"):
        codex(models.Model_gpt_9, secrets)
