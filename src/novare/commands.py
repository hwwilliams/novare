"""The commands that show the queue and control it. They work while `novare serve` is running."""

import getpass
import os
from collections.abc import Callable
from datetime import datetime

from novare.queue import MISSING_PLAYBOOK, OpenRun, Queue, QueuedRun, QueueError
from novare.settings import Settings

Say = Callable[[str], None]
LATER = "`novare serve` starts it when its turn comes."


def open_queue(settings: Settings) -> Queue:
    """Open the service's queue. Creating one here would hide a wrong settings file."""
    path = settings.data / "queue.db"
    if not path.exists():
        raise QueueError(f"There's no queue at {path}. Start `novare serve` with these settings first.")
    return Queue(path)


def status(queue: Queue, say: Say) -> None:
    if queue.paused():
        say("Paused: nothing new starts until you run `novare resume`.")
    else:
        say("Deploys are on.")
    if problem := queue.problem():
        say(f"Nothing will deploy until {_short(problem.commit)} is fixed:\n{problem.text}")
    running = queue.running_run()
    opened = queue.open_runs()
    if running is None and not opened:
        say("Nothing is queued.")
        return
    if running is not None:
        say(f"\n{_line(running, 'running')}")
    for item in opened:
        _show_open(item, say)


def _show_open(item: OpenRun, say: Say) -> None:
    run, reason = item.run, item.blocking_reason
    if run.status == "waiting":
        state = "needs your approval"
    elif run.status == "ready" and reason:
        state = "held"
    else:
        state = run.status
    say(f"\n{_line(run, state)}")
    if run.status == "failed":
        say(f"  {run.failure}")
        # A failed run always blocks on its own failure, which the line above already says.
        if reason == MISSING_PLAYBOOK:
            say(f"  {reason}")
        return
    if run.status == "waiting":
        for why in run.reasons:
            say(f"  {why}")
    if reason:
        say(f"  Held: {reason}")


def show(settings: Settings, queue: Queue, run_id: int, say: Say) -> None:
    run = _get(queue, run_id)
    say(_line(run, run.status))
    hosts = (f"{host} (critical)" if host in run.critical_hosts else host for host in run.hosts)
    say(f"Hosts: {', '.join(hosts)}")
    say(f"Commit: {run.commit}")
    say(f"Changes since: {run.base}")
    say(f"Policy: {run.policy}")
    _show_list("Why", run.reasons, say)
    _show_list(
        "Versions",
        [
            f"{step.name}: {step.old or '(none)'} -> {step.new or '(none)'}"
            + (f" ({', '.join(step.reasons)})" if step.reasons else "")
            for step in run.steps
        ],
        say,
    )
    _show_list("Changed files", run.paths, say)
    if run.approved_by:
        say(f"Approved by {run.approved_by} at {_time(run.approved_at)}")
    if run.started_at:
        say(f"Started: {_time(run.started_at)}")
    if run.ended_at:
        say(f"Ended: {_time(run.ended_at)}")
    if run.failure:
        say(f"Failure: {run.failure}")
    if run.log_file and (settings.data / "logs" / run.log_file).is_file():
        say(f"Output: `novare log` with run {run.id}")


def _show_list(title: str, items, say: Say) -> None:
    if items:
        say(f"{title}:")
        for item in items:
            say(f"  {item}")


def history(queue: Queue, limit: int, say: Say) -> None:
    runs = queue.history(limit)
    if not runs:
        say("No runs yet.")
    for run in runs:
        when = _time(run.ended_at or run.started_at or run.created_at)
        say(f"{when}  {_line(run, run.status)}")


def log(settings: Settings, queue: Queue, run_id: int, say: Say) -> None:
    run = _get(queue, run_id)
    if run.log_file is None:
        raise QueueError(f"Run #{run.id} never started, so it has no output.")
    try:
        with (settings.data / "logs" / run.log_file).open(errors="replace") as file:
            for line in file:
                say(line.removesuffix("\n"))
    except FileNotFoundError:
        raise QueueError(
            f"There's no output for run #{run.id}. Novare keeps it for {settings.keep_logs_days} days."
        ) from None


def approve(queue: Queue, run_id: int, say: Say) -> None:
    run = queue.approve(run_id, _get(queue, run_id).commit, _who())
    say(f"Approved run #{run.id}. {_when_it_starts(queue, run.id)}")


def retry(queue: Queue, run_id: int, say: Say) -> None:
    run = queue.retry(run_id)
    say(f"Run #{run_id} is queued again as run #{run.id}. {_when_it_starts(queue, run.id)}")


def skip(queue: Queue, run_id: int, say: Say) -> None:
    run = queue.skip(run_id)
    say(
        f"Skipped run #{run.id}. A later merge that changes the same hosts includes its change, "
        "and asks first."
    )


def pause(queue: Queue, say: Say) -> None:
    queue.set_paused(True)
    say("Paused. Nothing new starts until you run `novare resume`.")
    if running := queue.running_run():
        say(f"Run #{running.id} is still running, and will finish.")


def resume(queue: Queue, say: Say) -> None:
    queue.set_paused(False)
    status(queue, say)


def _when_it_starts(queue: Queue, run_id: int) -> str:
    """Say what still stands between a ready run and its start."""
    if queue.paused():
        return "It starts after `novare resume`."
    if problem := queue.problem():
        return f"It's held until {_short(problem.commit)} is fixed."
    for item in queue.open_runs():
        if item.run.id == run_id and item.blocking_reason:
            return f"It's held: {item.blocking_reason}"
    return LATER


def _get(queue: Queue, run_id: int) -> QueuedRun:
    run = queue.get_run(run_id)
    if run is None:
        raise QueueError(f"Run #{run_id} doesn't exist.")
    return run


def _line(run: QueuedRun, state: str) -> str:
    return f"#{run.id} {state}: {run.playbook} on {', '.join(run.hosts)} ({_short(run.commit)})"


def _short(commit: str) -> str:
    return commit[:12]


def _time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M")


def _who() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # A container can run as a user with no name
        return f"user {os.getuid()}"
