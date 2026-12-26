"""Model files (modelfile.py); pure, no Harbor."""
import json

import pytest

from agenttime100 import modelfile, settings


def write(folder, file_name, **changes):
    data = {"name": file_name, "harness": "codex", "model": "gpt-9", "effort": "max", "cli": {"version": "1.2.3"}}
    data.update(changes)
    name = file_name
    (folder / f"{name}.json").write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
    return folder


def test_defaults_are_filled_in(tmp_path):
    model = modelfile.load("gpt-9", write(tmp_path, "gpt-9"))
    assert model["label"] == "gpt-9" and model["cli_model"] == "gpt-9"
    assert model["cli"] == {"version": "1.2.3", "artifact": "codex-1.2.3-linux-x64.tgz"}
    assert modelfile.login_path(model) == settings.PRIVATE / "openai" / "codex-auth.json"
    assert modelfile.artifact_path(model) == settings.PACKAGES / "codex-1.2.3-linux-x64.tgz"
    assert modelfile.class_name("gpt-6-3-astra") == "Model_gpt_6_3_astra"


def test_a_provider_prefix_is_dropped_for_the_cli(tmp_path):
    write(tmp_path, "neon", harness="antigravity", model="google/gemini-4-neon-xhigh", effort="xhigh")
    model = modelfile.load("neon", tmp_path)
    assert model["cli_model"] == "gemini-4-neon-xhigh" and model["cli"]["artifact"] == "agy-1.2.3-linux-amd64"
    assert modelfile.login_path(model).name == "antigravity-oauth-token"


@pytest.mark.parametrize("changes", [
    {"harness": "kimi"}, {"model": ""}, {"effort": None}, {"cli": {}}, {"surprise": 1}, {"name": "other"}])
def test_a_wrong_file_is_refused(tmp_path, changes):
    with pytest.raises(ValueError):
        modelfile.load("gpt-9", write(tmp_path, "gpt-9", **changes))


def test_missing_broken_and_badly_named_files(tmp_path):
    with pytest.raises(ValueError):
        modelfile.load("gpt-9", tmp_path)
    (tmp_path / "gpt-9.json").write_text("{")
    with pytest.raises(ValueError):
        modelfile.load("gpt-9", tmp_path)
    with pytest.raises(ValueError):
        modelfile.load("../gpt-9", tmp_path)


def test_the_shipped_model_files_load():
    assert {"gpt-6-3-astra", "gemini-4-neon", "claude-opus-5-6"} <= set(modelfile.names())
    for name in modelfile.names():
        assert modelfile.load(name)["name"] == name
    assert modelfile.load("gpt-6-3-astra")["cli"]["version"] == "0.177.1"
    assert modelfile.load("gemini-4-neon")["cli_model"] == "gemini-4-neon-xhigh"
    assert modelfile.load("claude-opus-5-5")["cli"] == modelfile.load("claude-fable-5-2")["cli"]      # one pinned CLI


def test_deepseek_runs_in_its_own_makers_harness():
    deepseek = modelfile.load("deepseek-v4-1-flash")
    assert deepseek["harness"] == "deepseek-harness" and deepseek["effort"] == "max"
    assert deepseek["cli_model"] == deepseek["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert deepseek["api_hosts"] == ["openrouter.ai"]
    assert modelfile.login_path(deepseek) == settings.PRIVATE / "openrouter" / "api-key"
    assert modelfile.artifact_path(deepseek).name == "dsh-0.3.0-rc.2-linux-x64.tar.gz"
