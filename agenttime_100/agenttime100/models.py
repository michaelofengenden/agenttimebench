"""The agent classes of model files (models/<name>.json, modelfile.py), for Harbor's import_path.

The stage step gives Harbor `agenttime100.models:Model_<name with underscores>` (modelfile.class_name). Harbor 0.23.0
imports this module and takes the class with a plain getattr (harbor/utils/import_path.py, import_symbol), so the
module's __getattr__ builds the class the first time it is asked for: a subclass of the harness's class
(modelfile.HARNESSES "module" and "base") whose class attributes are the model file's values. The class is then kept in
this module, so it is built once per process, and its __module__ and __name__ lead back to it.
"""
from __future__ import annotations

import importlib
import types

from . import modelfile

PREFIX = "Model_"


def harness_module(model: dict):
    return importlib.import_module(f"{__package__}.harnesses.{model['module']}")


def build(name: str) -> type:
    """A new agent class for models/<name>.json. ValueError when the file is wrong."""
    model = modelfile.load(name)
    base = getattr(harness_module(model), model["base"])
    class_name = modelfile.class_name(name)
    values = {"__module__": __name__, "__qualname__": class_name,
              "__doc__": (f"{model['label']}: {model['model']} at {model['effort']} effort in {model['harness']} "
                          f"{model['cli']['version']} (models/{name}.json)."),
              "MODEL": model["model"], "CLI_MODEL": model["cli_model"], "EFFORT": model["effort"],
              "CLI_VERSION": model["cli"]["version"], "FLAGS": model["flags"], "MODEL_FILE": model}
    return types.new_class(class_name, (base,), {}, lambda namespace: namespace.update(values))


def job_env(name: str) -> dict[str, str]:
    """What the job file tells the agent class: the login file's path, the pinned CLI's path (Claude Code finds its own
    by version) and what the harness always needs. Never a login itself."""
    model = modelfile.load(name)
    harness = harness_module(model)
    env = {**harness.REQUIRED_ENV, harness.TOKEN_PATH_ENV: str(modelfile.login_path(model))}
    if getattr(harness, "BINARY_PATH_ENV", None):
        env[harness.BINARY_PATH_ENV] = str(modelfile.artifact_path(model))
    return env


def __getattr__(attribute: str):
    name = attribute[len(PREFIX):].replace("_", "-")
    if not attribute.startswith(PREFIX) or modelfile.class_name(name) != attribute:
        raise AttributeError(f"module {__name__!r} has no attribute {attribute!r}")
    try:
        agent_class = build(name)
    except ValueError as error:
        raise AttributeError(f"{attribute}: {error}") from None
    globals()[attribute] = agent_class
    return agent_class
