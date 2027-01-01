"""Tells you on Telegram what needs your attention."""

import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from novare import NovareError
from novare.commands import plain
from novare.queue import INTERRUPTED, Queue, QueuedRun, QueueError
from novare.settings import Settings

PROBLEM_AFTER = 5 * 60
# A send that fails can hold up a deploy until its timeout, so don't try at every check.
RETRY_AFTER = 60
# Telegram refuses a message over 4096 characters.
LONGEST = 4000
# What a message that's too long still shows of what runs where
LONGEST_TARGET = 1000


class Messenger:
    """Sends messages, and tries again when one can't be sent. Does nothing without the Telegram settings."""

    def __init__(
        self, settings: Settings, say: Callable[[str], None], *, clock: Callable[[], float] = time.monotonic
    ):
        self._settings = settings
        self._say = say
        self._clock = clock
        self._failing = False
        self._retry_at = 0.0  # after a send that failed
        self._resend_at = 0.0  # after a message the queue couldn't record
        self._problem_since: float | None = None
        self._problem_sent = False

    def send_runs(self, queue: Queue) -> None:
        """Send for each run that newly waits for approval or has failed."""
        if self._clock() < self._resend_at:
            return
        try:
            for run in queue.unsent():
                kind = "approval" if run.status == "waiting" else "failure"
                if not self._try(_about(kind, run)):
                    return  # The rest wait, so a dead network costs one timeout
                queue.mark_sent(run.id, kind)
        except QueueError as err:
            # An unrecorded message is sent again, so wait. The message about being stuck needn't.
            self._resend_at = self._clock() + RETRY_AFTER
            self._complain(f"Can't keep track of messages. {err}")

    def watch(self, problem: str | None) -> None:
        """Send one message for a problem that lasts, until a check goes through again."""
        if problem is None:
            self._problem_since, self._problem_sent = None, False
            return
        if self._problem_sent:
            return
        if self._problem_since is None:
            self._problem_since = self._clock()
        if self._clock() - self._problem_since >= PROBLEM_AFTER:
            self._problem_sent = self._try(f"Novare has been stuck for over five minutes.\n{problem}")

    def _try(self, text: str) -> bool:
        if self._settings.telegram_chat_id is None or self._clock() < self._retry_at:
            return False
        try:
            send(self._settings, text)
        except NovareError as err:
            self._retry_at = self._clock() + RETRY_AFTER
            self._complain(str(err))
            return False
        self._failing = False
        return True

    def _complain(self, trouble: str) -> None:
        if not self._failing:
            self._say(f"{trouble} Trying again later.")
        self._failing = True


def how_to_approve(run: QueuedRun) -> str:
    return f"See it with `novare show {run.id}`, and approve it with `novare approve {run.id}`."


def _about(kind: str, run: QueuedRun) -> str:
    # The target and the reasons hold names from the repo, whose line breaks would start lines of their own.
    if kind == "approval":
        news = "needs your approval"
        how = how_to_approve(run)
        why = "\n".join(map(plain, run.reasons))
    else:
        news = "failed"
        how = f"Read its output with `novare log {run.id}`."
        why = run.failure
        if run.failure == INTERRUPTED and run.status == "replaced":
            why += " It's queued again: see `novare status`."
    first = f"Run #{run.id} {news}: "
    target = plain(run.target)
    # Only a message over the limit loses host names, so that the commands after them stay.
    room = max(LONGEST_TARGET, LONGEST - len(first) - len(how) - len(why) - 2)  # 2 line breaks
    if len(target) > room:
        ending = f"… ({run.commit[:12]})"
        target = target[: room - len(ending)] + ending
    return f"{first}{target}\n{how}\n{why}"


def send(settings: Settings, text: str) -> None:
    """Send one message. Its errors never hold the bot's token."""
    try:
        token = settings.telegram_token_file.read_text().strip()
    except (OSError, UnicodeError):
        raise NovareError("Can't read the Telegram token file.") from None
    # Say so here, rather than send the contents of a wrong file to Telegram.
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise NovareError("The Telegram token file doesn't hold a bot token.")
    if len(text) > LONGEST:
        text = f"{text[: LONGEST - 1]}…"
    body = urllib.parse.urlencode({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=10):
            pass
    except urllib.error.HTTPError as err:
        raise NovareError(f"Telegram refused a message with HTTP {err.code}.") from None
    except (OSError, ValueError, http.client.HTTPException):  # ValueError: a bad proxy setting
        raise NovareError("Can't reach Telegram.") from None
