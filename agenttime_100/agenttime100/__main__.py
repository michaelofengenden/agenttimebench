"""python -m agenttime100 {plan,stage}

plan    list the tasks you have built, with their benchmark and the natural run's hidden cut
stage   write a Harbor task folder and job.json for one run; start it with
        harbor run --config OUT/job.json --yes --quiet
"""
from __future__ import annotations

import argparse

from . import modelfile, stage


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m agenttime100", description=__doc__.split("\n\n", 1)[1],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan", help="list the tasks and their natural cut")
    p = commands.add_parser("stage", help="stage one Harbor run")
    p.add_argument("--task", required=True, help="a task id from the task manifest")
    p.add_argument("--agent", required=True, choices=modelfile.names(), help="a model file's name (models/)")
    p.add_argument("--request", required=True, choices=stage.ARMS)
    p.add_argument("--natural-seconds", type=float, help="N, the agent's own natural runtime (short and long only)")
    p.add_argument("--task-dir", help="task folder (default: the one the manifest names)")
    p.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    if args.command == "plan":
        return stage.plan()
    print(stage.stage(args.task, args.agent, args.request, args.out, args.natural_seconds, args.task_dir))


if __name__ == "__main__":
    main()
