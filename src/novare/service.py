"""Watches the branch and runs what's ready, one playbook at a time."""

import time
from collections.abc import Callable

from novare.commits import GitReadError
from novare.merges import MergeError, check_merges
from novare.messages import Messenger
from novare.queue import Queue, QueuedRun, QueueError
from novare.repo import CannotRead
from novare.runner import RunError, run_playbook
from novare.settings import Settings


def serve(settings: Settings, say: Callable[[str], None]) -> None:
    """Run until interrupted."""
    settings.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    queue = Queue(settings.queue_file)
    with queue.service() as lock:
        say(f"Watching the {settings.branch} branch.")
        if queue.snapshot().paused:
            say("The queue is paused, so nothing will deploy until you run `novare resume`.")
        messenger = Messenger(settings, say)
        said = None
        while True:
            busy, trouble = step(settings, queue, lock, say, messenger)
            messenger.send_runs(queue)
            if not busy:  # A check cut short says nothing about whether the problem is gone
                messenger.watch(trouble)
            # The same trouble comes back on every check, so say it once.
            if trouble and trouble != said:
                say(trouble)
            said = trouble
            if not busy:
                time.sleep(settings.check_every)


def step(
    settings: Settings,
    queue: Queue,
    lock: int,
    say: Callable[[str], None],
    messenger: Messenger | None = None,
) -> tuple[bool, str | None]:
    """Plan any new merge and run the next playbook.

    Returns whether to check again at once, and what stopped Novare from going ahead, if anything did.
    """
    try:
        _remove_old_logs(settings)
        # No playbook of ours is running here, so a run still marked as running was interrupted.
        if interrupted := queue.recover():
            say(f"Run #{interrupted.id} was interrupted.")
        if check_merges(settings, queue) is None:
            return True, None  # Plan the newest commit again before anything starts
        if messenger:  # Before a run, which can take an hour
            messenger.send_runs(queue)
        # A newer commit that can't be planned may undo or change what's waiting, so hold it all.
        if problem := queue.snapshot().problem:
            return False, problem.message
        run = queue.start_next()
        if run is None:
            return False, None
        say(f"Run #{run.id}: {run.playbook} on {', '.join(run.hosts)}")
        try:
            code, failure = run_playbook(settings, run, lock), None
        except (RunError, OSError) as err:
            code, failure = None, str(err)
        done = _save_result(settings, queue, run.id, code, failure, say)
        say(f"Run #{run.id} {done.status}." + (f" {done.failure}" if done.failure else ""))
        return True, None
    except (MergeError, QueueError, CannotRead, GitReadError, OSError) as err:
        return False, str(err)


def _save_result(
    settings: Settings,
    queue: Queue,
    run_id: int,
    code: int | None,
    failure: str | None,
    say: Callable[[str], None],
) -> QueuedRun:
    """Keep trying. Going on would mark the run as interrupted and could run its playbook again."""
    said = False
    while True:
        try:
            return queue.finish(run_id, code, failure=failure)
        except QueueError as err:
            if not said:
                say(f"Can't save the result of run #{run_id}. Trying again. {err}")
                said = True
            time.sleep(settings.check_every)


def _remove_old_logs(settings: Settings) -> None:
    oldest = time.time() - settings.keep_logs_days * 24 * 60 * 60
    for log in settings.logs.glob("*.log"):
        if log.stat().st_mtime < oldest:
            log.unlink(missing_ok=True)
