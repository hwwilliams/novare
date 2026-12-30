"""The `novare` command."""

import argparse
import os
import signal
import sys
from importlib.metadata import version
from pathlib import Path

from novare import commands as queue_commands
from novare.changes import find_changes
from novare.check import Problem, check
from novare.commits import GitReadError, read_commits
from novare.plan import make_plan
from novare.queue import Queue, QueueError
from novare.repo import CannotRead, Repo
from novare.service import serve
from novare.settings import SettingsError, load_settings

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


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
    command = commands.add_parser("plan", help="show which runs a change calls for")
    command.add_argument("before", help="the earlier Git revision")
    command.add_argument("after", nargs="?", default="HEAD", help="the later Git revision (default: HEAD)")
    command.add_argument("--repo", type=Path, default=Path(), help="the repo's folder (default: this one)")
    command.set_defaults(run=run_plan)
    command = commands.add_parser("serve", help="watch a branch and run its playbooks")
    command.add_argument("settings", type=Path, help="the settings file (TOML)")
    command.set_defaults(run=run_serve)
    _add_queue_commands(commands)
    options = parser.parse_args(args)
    try:
        return options.run(options)
    except (CannotRead, GitReadError, QueueError, SettingsError, OSError) as err:
        print(f"novare: {_plain(str(err))}", file=sys.stderr)
        return 2


def _add_queue_commands(commands: argparse._SubParsersAction) -> None:
    def add(name: str, help: str, action, *, takes_run: bool = False) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help)
        command.add_argument("settings", type=Path, help="the settings file that `novare serve` uses")
        if takes_run:
            command.add_argument("number", type=_count, metavar="RUN", help="the run's number")
        command.set_defaults(run=run_queue_command, action=action)
        return command

    q = queue_commands
    add("status", "show what's queued and why it waits", lambda s, queue, o: q.status(queue, _print_line))
    add(
        "show",
        "show one run's hosts, reasons and changes",
        lambda s, queue, o: q.show(s, queue, o.number, _print_line),
        takes_run=True,
    )
    add(
        "log",
        "print the output of a run",
        lambda s, queue, o: q.log(s, queue, o.number, _print_output),
        takes_run=True,
    )
    command = add("history", "list recent runs", lambda s, queue, o: q.history(queue, o.limit, _print_line))
    command.add_argument("--limit", type=_count, default=20, help="how many runs (default: 20)")
    add(
        "approve",
        "let a waiting run start",
        lambda s, queue, o: q.approve(queue, o.number, _print_line),
        takes_run=True,
    )
    add(
        "retry",
        "run a failed run again",
        lambda s, queue, o: q.retry(queue, o.number, _print_line),
        takes_run=True,
    )
    add(
        "skip",
        "drop a run that hasn't succeeded",
        lambda s, queue, o: q.skip(queue, o.number, _print_line),
        takes_run=True,
    )
    add("pause", "start no more runs", lambda s, queue, o: q.pause(queue, _print_line))
    add("resume", "let runs start again", lambda s, queue, o: q.resume(queue, _print_line))


def _count(text: str) -> int:
    """A whole number from 1 up that SQLite can hold."""
    number = int(text)
    if not 0 < number < 2**63:
        raise argparse.ArgumentTypeError(f"{text} isn't a number from 1 up")
    return number


def run_queue_command(options: argparse.Namespace) -> int:
    settings = load_settings(options.settings)
    try:
        options.action(settings, Queue(settings.queue_file, create=False), options)
        sys.stdout.flush()  # Or a closed reader is only noticed at exit
    except BrokenPipeError:  # The reader, such as `head`, has all it wants
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0


def run_check(options: argparse.Namespace) -> int:
    problems = check(Repo(options.repo))
    if not problems:
        print("The repo follows the layout.")
        return 0
    return _print_problems(problems)


def run_serve(options: argparse.Namespace) -> int:
    settings = load_settings(options.settings)
    # systemd and Docker send SIGTERM, and a closed terminal sends SIGHUP. Treat them like Ctrl+C, so
    # the playbook is stopped too.
    previous = {number: signal.getsignal(number) for number in STOP_SIGNALS}
    try:
        for number, handler in previous.items():
            if handler != signal.SIG_IGN:  # nohup ignores SIGHUP on purpose
                signal.signal(number, _interrupt)
        serve(settings, _say)
    except KeyboardInterrupt:
        _say("Stopped.")
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 0


def _interrupt(number, frame) -> None:
    for other in STOP_SIGNALS:  # A second signal must not cut the cleanup short
        signal.signal(other, signal.SIG_IGN)
    raise KeyboardInterrupt


def _say(message: str) -> None:
    print("\n".join(map(_plain, message.split("\n"))), flush=True)


def _print_line(message: str) -> None:
    """One line, so a line break in a name from the repo can't start another."""
    print(_plain(message))


def _print_output(line: str) -> None:
    """A line of a run's output, which keeps its tabs."""
    print("\t".join(map(_plain, line.split("\t"))))


def _plain(text: str) -> str:
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


def _print_problems(problems: list[Problem]) -> int:
    for problem in problems:
        where, what, fix = map(_plain, (problem.where, problem.what, problem.fix))
        print(f"{where}\n  {what}\n  Fix: {fix}\n")
    count = "1 problem" if len(problems) == 1 else f"{len(problems)} problems"
    print(f"{count} to fix before Novare can deploy this repo.")
    return 1


def run_plan(options: argparse.Namespace) -> int:
    with read_commits(options.repo, options.before, options.after) as change:
        if problems := check(change.after):
            return _print_problems(problems)
        changes = find_changes(change.before, change.after, change.paths)
        runs = make_plan(change.before, change.after, changes)
    for run in runs:
        print(_plain(f"{run.policy} {run.playbook} on {', '.join(run.hosts)}"))
        for reason in run.reasons:
            print(f"  {_plain(reason)}")
        for step in run.steps:
            print(f"  {_plain(str(step))}")
    if changes.untied:
        print("Not part of any run:")
    for item in changes.untied:
        print("  " + _plain(f"{item.path}: {item.reason}"))
    if not runs and not changes.untied:
        print("Nothing to deploy.")
    return 0
