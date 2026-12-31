"""The `novare` command."""

import argparse
import os
import signal
import sys
from importlib.metadata import version
from pathlib import Path

from novare import NovareError, commands
from novare.changes import find_changes
from novare.check import Problem, check
from novare.commands import plain
from novare.commits import read_commits
from novare.plan import make_plan
from novare.queue import Queue
from novare.repo import Repo
from novare.service import serve
from novare.settings import load_settings

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def main(args: list[str] | None = None) -> int:
    """Returns 0 when all is well, 1 when the repo has problems, and 2 when the command can't run."""
    parser = argparse.ArgumentParser(
        prog="novare", description="Deploys your Ansible playbooks after a merge."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('novare')}")
    subcommands = parser.add_subparsers(required=True, metavar="COMMAND")
    command = subcommands.add_parser("check", help="list where a repo breaks the layout Novare requires")
    command.add_argument(
        "repo", nargs="?", type=Path, default=Path(), help="the repo's folder (default: this one)"
    )
    command.set_defaults(run=run_check)
    command = subcommands.add_parser("plan", help="show which runs a change calls for")
    command.add_argument("before", help="the earlier Git revision")
    command.add_argument("after", nargs="?", default="HEAD", help="the later Git revision (default: HEAD)")
    command.add_argument("--repo", type=Path, default=Path(), help="the repo's folder (default: this one)")
    command.set_defaults(run=run_plan)
    # An option, so a command Novare prints, such as `novare resume`, works as typed
    settings = argparse.ArgumentParser(add_help=False)
    settings.add_argument(
        "--settings",
        type=lambda text: Path(os.path.expanduser(text)),
        default=os.environ.get("NOVARE_SETTINGS") or "novare.toml",
        help="the settings file (default: $NOVARE_SETTINGS, or else novare.toml)",
    )
    command = subcommands.add_parser("serve", parents=[settings], help="watch a branch and run its playbooks")
    command.set_defaults(run=run_serve)
    command = subcommands.add_parser(
        "web", parents=[settings], help="show the queue, history and output on a local web page"
    )
    command.add_argument(
        "--port", type=_port, default=8731, help="the page's port on this computer (default: 8731)"
    )
    command.set_defaults(run=run_web)
    _add_queue_commands(subcommands, settings)
    options = parser.parse_args(args)
    try:
        return options.run(options)
    except (NovareError, OSError) as err:
        print(f"novare: {plain(str(err))}", file=sys.stderr)
        return 2


def _add_queue_commands(subcommands: argparse._SubParsersAction, settings: argparse.ArgumentParser) -> None:
    def add(name: str, help: str, action) -> argparse.ArgumentParser:
        command = subcommands.add_parser(name, parents=[settings], help=help)
        command.set_defaults(run=run_queue_command, action=action)
        return command

    def add_for_run(name: str, help: str, action) -> None:
        command = add(name, help, lambda settings, queue, options: action(settings, queue, options.number))
        command.add_argument("number", type=int, metavar="RUN", help="the run's number")

    add("status", "show what's queued and why it waits", lambda _, queue, options: commands.status(queue))
    add_for_run("show", "show one run's hosts, reasons and changes", commands.show)
    add_for_run("log", "print the output of a run", commands.log)
    command = add(
        "history", "list recent runs", lambda _, queue, options: commands.history(queue, options.limit)
    )
    command.add_argument("--limit", type=int, default=20, help="how many runs (default: 20)")
    add_for_run("approve", "let a waiting run start", lambda _, queue, num: commands.approve(queue, num))
    add_for_run("retry", "run a failed run again", lambda _, queue, num: commands.retry(queue, num))
    add_for_run("skip", "drop a run that hasn't succeeded", lambda _, queue, num: commands.skip(queue, num))
    add("pause", "start no more runs", lambda _, queue, options: commands.pause(queue))
    add("resume", "let runs start again", lambda _, queue, options: commands.resume(queue))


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


def run_web(options: argparse.Namespace) -> int:
    from novare.web import serve_page  # Its packages take a moment to load, and no other command needs them

    serve_page(load_settings(options.settings), options.port, _say)
    return 0


def _port(text: str) -> int:
    if text.isdecimal() and (number := int(text)) <= 65535:
        return number
    raise argparse.ArgumentTypeError(f"{text!r} isn't a port number, from 0 to 65535")


def _interrupt(number, frame) -> None:
    for other in STOP_SIGNALS:  # A second signal must not cut the cleanup short
        signal.signal(other, signal.SIG_IGN)
    raise KeyboardInterrupt


def _say(message: str) -> None:
    print("\n".join(map(plain, message.split("\n"))), flush=True)


def _print_problems(problems: list[Problem]) -> int:
    for problem in problems:
        where, what, fix = map(plain, (problem.where, problem.what, problem.fix))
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
        print(plain(f"{run.policy} {run.playbook} on {', '.join(run.hosts)}"))
        for reason in run.reasons:
            print(f"  {plain(reason)}")
    if changes.untied:
        print("Not part of any run:")
    for item in changes.untied:
        print("  " + plain(f"{item.path}: {item.reason}"))
    if not runs and not changes.untied:
        print("Nothing to deploy.")
    return 0
