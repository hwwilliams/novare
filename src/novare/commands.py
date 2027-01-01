"""The commands that show the queue and control it. They work while `novare serve` is running."""

import getpass
import io
import os
from collections.abc import Iterator
from datetime import datetime
from typing import BinaryIO

from novare.queue import OpenRun, Queue, QueuedRun, QueueError
from novare.settings import Settings


def status(queue: Queue) -> None:
    now = queue.snapshot()
    if now.paused:
        say("Paused: nothing new starts until you run `novare resume`.")
    else:
        say("Not paused: `novare serve` starts what's ready.")
    if now.problem:
        title, *lines = now.problem.message.split("\n")
        say(title)
        for line in lines:  # Indented, so a line from the repo can't pass for one of Novare's
            say(f"  {line}")
    if now.running is None and not now.opened:
        say("Nothing is queued.")
    if now.running is not None:
        say("")
        say(_line(now.running, "running"))
    for item in now.opened:
        _show_open(item)


def open_state(item: OpenRun) -> str:
    """A run's status, or `held` for a ready run that something holds."""
    return "held" if item.run.status == "ready" and item.blocking_reason else item.run.status


def why_stopped(run: QueuedRun) -> tuple[str, ...]:
    """Why a run waits for approval, or what failed it."""
    if run.status == "failed":
        return (run.failure,)
    return run.reasons if run.status == "waiting" else ()


def _show_open(item: OpenRun) -> None:
    run, reason = item.run, item.blocking_reason
    state = open_state(item)
    if state == "waiting":
        state = "needs your approval"
    say("")
    say(_line(run, state))
    for line in why_stopped(run):
        say(f"  {line}")
    if reason:
        say(f"  Held: {reason}")


def show(settings: Settings, queue: Queue, run_id: int) -> None:
    run = queue.find_run(run_id)
    say(_line(run, run.status))
    say(f"Hosts: {', '.join(host_names(run))}")
    say(f"Commit: {run.commit}")
    say(f"Changes since: {run.base}")
    say(f"Policy: {run.policy}")
    _show_list("Why", run.reasons)
    _show_list("Changed files", run.paths)
    _show_list("Also changed by this merge, and tied to no run", note_lines(queue, run))
    if run.approved_by:
        say(f"Approved by {run.approved_by} at {_time(run.approved_at)}")
    if run.started_at:
        say(f"Started: {_time(run.started_at)}")
    if run.ended_at:
        say(f"Ended: {_time(run.ended_at)}")
    if run.failure:
        say(f"Failure: {run.failure}")
    if run.log_file and (settings.logs / run.log_file).is_file():
        say(f"Output: `novare log {run.id}`")


def host_names(run: QueuedRun) -> list[str]:
    return [f"{host} (critical)" if host in run.critical_hosts else host for host in run.hosts]


def note_lines(queue: Queue, run: QueuedRun) -> list[str]:
    """What the run's merge also changed and tied to no run."""
    return [f"{note.path}: {note.reason}" for note in queue.merge_notes(run.merge_id)]


def _show_list(title: str, items) -> None:
    if items:
        say(f"{title}:")
        for item in items:
            say(f"  {item}")


def history(queue: Queue, limit: int) -> None:
    runs = queue.history(limit)
    if not runs:
        say("No runs yet.")
    for run in runs:
        say(f"{_time(last_time(run))}  {_line(run, run.status)}")


def last_time(run: QueuedRun) -> float:
    """When something last happened to a run."""
    return run.ended_at or run.started_at or run.created_at


def log(settings: Settings, queue: Queue, run_id: int) -> None:
    with open_output(settings, queue.find_run(run_id)) as file:
        for line in output_lines(file):
            say(line)


def open_output(settings: Settings, run: QueuedRun) -> BinaryIO:
    """The saved output of a run. Raises QueueError when there's none."""
    if run.log_file is None:
        raise QueueError(f"Run #{run.id} never started, so it has no output.")
    try:
        return (settings.logs / run.log_file).open("rb")
    except FileNotFoundError:
        if run.status == "running":  # The queue names the log just before the playbook creates it
            raise QueueError("No output yet.") from None
        cause = "Its output was deleted."
        if run.failure:
            cause = "It failed before writing any, or its output was deleted."
        unit = "day" if settings.keep_logs_days == 1 else "days"
        raise QueueError(
            f"There's no output for run #{run.id}. {cause} "
            f"Novare deletes output older than {settings.keep_logs_days} {unit}."
        ) from None


def output_lines(file: BinaryIO, encoding: str | None = None) -> Iterator[str]:
    """The lines of saved output, with bytes that aren't text replaced."""
    for line in io.TextIOWrapper(file, encoding=encoding, errors="replace"):
        yield line.removesuffix("\n")


def approve(queue: Queue, run_id: int) -> None:
    run = queue.approve(run_id, _who())
    say(f"Approved run #{run.id}.")
    status(queue)


def retry(queue: Queue, run_id: int) -> None:
    run = queue.retry(run_id)
    say(f"Run #{run_id} is queued again as run #{run.id}.")
    status(queue)


def skip(queue: Queue, run_id: int) -> None:
    run = queue.skip(run_id)
    say(
        f"Skipped run #{run.id}. A later merge that changes the same hosts includes its change, "
        "and asks first."
    )


def pause(queue: Queue) -> None:
    queue.set_paused(True)
    say("Paused. Nothing new starts until you run `novare resume`.")
    if running := queue.snapshot().running:
        say(f"Run #{running.id} is still running, and will finish.")


def resume(queue: Queue) -> None:
    queue.set_paused(False)
    status(queue)


def say(line: str) -> None:
    """One line, so a line break in a name from the repo can't start another."""
    print(plain(line))


def plain(text: str) -> str:
    return "".join(char if char.isprintable() or char == "\t" else ascii(char)[1:-1] for char in text)


def _line(run: QueuedRun, state: str) -> str:
    return f"#{run.id} {state}: {run.target}"


def _time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")


def _who() -> str:
    try:
        return getpass.getuser()
    except OSError:  # A container can run as a user with no name
        return f"user {os.getuid()}"
