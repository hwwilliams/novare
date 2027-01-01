"""Watches the branch and runs what's ready, one playbook at a time."""

import contextlib
import time
from collections.abc import Callable

from novare import NovareError
from novare.commands import plain
from novare.merges import check_merges
from novare.messages import Messenger
from novare.queue import STOPPED, Queue, QueuedRun
from novare.runner import run_playbook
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
            messenger.send_runs(queue)  # Before a run, which can take an hour
            busy, trouble = step(settings, queue, lock, say)
            if not busy:  # A check cut short says nothing about whether the problem is gone
                messenger.watch(trouble)
            # The same trouble comes back on every check, so say it once.
            if trouble and trouble != said:
                say(trouble)
            said = trouble
            if not busy:
                time.sleep(settings.check_every)


def step(settings: Settings, queue: Queue, lock: int, say: Callable[[str], None]) -> tuple[bool, str | None]:
    """Plan any new merge, or run the next playbook.

    Returns whether to check again at once, and what stopped Novare from going ahead, if anything did.
    """
    try:
        _remove_old_logs(settings)
        # No playbook of ours is running here, so a run still marked as running never had its end saved.
        if interrupted := queue.recover():
            say(_ended(interrupted))
            return True, None
        if check_merges(settings, queue, say):
            return True, None  # Check again before anything starts
        # A newer commit that can't be planned may undo or change what's waiting, so hold it all.
        if problem := queue.snapshot().problem:
            return False, problem.message
        code, failure = None, STOPPED  # What a stop records, until the playbook has ended
        try:
            run = queue.start_next()
            if run is None:
                return False, None
            say(plain(f"Run #{run.id} started: {run.target}"))
            try:
                code, failure = run_playbook(settings, run, lock), None
            except (NovareError, OSError) as err:
                code, failure = None, str(err)
            done = queue.finish(run.id, code, failure=failure)
        except KeyboardInterrupt:
            # A closed terminal refuses output, and that error mustn't take the place of the stop
            with contextlib.suppress(OSError):
                _record_stop(queue, say, code, failure)
            raise
        say(_ended(done))
        return True, None
    except (NovareError, OSError) as err:
        return False, str(err)


def _record_stop(queue: Queue, say: Callable[[str], None], code: int | None, failure: str | None) -> None:
    """Record how a run ended that a stop left marked as running, so that the next start doesn't repeat it."""
    try:
        # This service holds the lock, so a run that's marked as running is its own
        if running := queue.snapshot().running:
            done = queue.finish(running.id, code, failure=failure)
            say(_ended(done))
    except NovareError as err:  # The next start then finds the run still marked as running
        say(f"Can't record the stop, so the next start may run the playbook again without asking. {err}")


def _ended(run: QueuedRun) -> str:
    return plain(f"Run #{run.id} {run.status}." + (f" {run.failure}" if run.failure else ""))


def _remove_old_logs(settings: Settings) -> None:
    oldest = time.time() - settings.keep_logs_days * 24 * 60 * 60
    for log in settings.logs.glob("*.log"):
        if log.stat().st_mtime < oldest:
            log.unlink(missing_ok=True)
