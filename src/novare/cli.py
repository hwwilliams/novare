"""The `novare` command."""

import argparse
import sys
from importlib.metadata import version
from pathlib import Path

from novare.check import check
from novare.repo import CannotRead, Repo


def main(args: list[str] | None = None) -> int:
    """Returns 0 when all is well, 1 when the repo has problems, and 2 when the command can't run."""
    parser = argparse.ArgumentParser(
        prog="novare", description="Deploys your Ansible playbooks after a merge."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('novare')}")
    commands = parser.add_subparsers(required=True, metavar="COMMAND")
    command = commands.add_parser("check", help="list where a repo breaks the layout Novare requires")
    command.add_argument(
        "repo", nargs="?", type=Path, default=Path(), help="the repo's folder (default: this one)"
    )
    command.set_defaults(run=run_check)
    options = parser.parse_args(args)
    try:
        return options.run(options)
    except CannotRead as err:
        print(f"novare: {err}", file=sys.stderr)
        return 2


def run_check(options: argparse.Namespace) -> int:
    problems = check(Repo(options.repo))
    if not problems:
        print("The repo follows the layout.")
        return 0
    for problem in problems:
        print(f"{problem.where}\n  {problem.what}\n  Fix: {problem.fix}\n")
    count = "1 problem" if len(problems) == 1 else f"{len(problems)} problems"
    print(f"{count} to fix before Novare can deploy this repo.")
    return 1
