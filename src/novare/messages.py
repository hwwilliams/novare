"""Tells you on Telegram what needs your attention."""

import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from novare.queue import INTERRUPTED, Queue, QueuedRun, QueueError
from novare.settings import Settings

PROBLEM_AFTER = 5 * 60
# A send that fails can hold up a deploy until its timeout, so don't try at every check.
RETRY_AFTER = 60
# Sending comes before starting a run, so a long list of messages waits for later checks.
SEND_FOR = 15
# Telegram refuses a message over 4096 characters.
LONGEST = 4000


class MessageError(Exception):
    """A message couldn't be sent. It never holds the bot's token."""


class Messenger:
    """Sends each message once, and tries again later when it can't.

    Without the Telegram settings it does nothing.
    """

    def __init__(
        self, settings: Settings, say: Callable[[str], None], *, clock: Callable[[], float] = time.monotonic
    ):
        self._settings = settings
        self._say = say
        self._clock = clock
        self._failing = False
        self._retry_at = 0.0
        self._unmarked: set[tuple[int, str]] = set()  # sent, but the queue couldn't record it
        self._problem_since: float | None = None
        self._problem_sent = False

    def send_runs(self, queue: Queue) -> None:
        """Send for each run that newly waits for approval or has failed."""
        if self._settings.telegram_chat_id is None:
            return
        stop_at = self._clock() + SEND_FOR
        try:
            for run in queue.unsent():
                kind = "approval" if run.status == "waiting" else "failure"
                if (run.id, kind) not in self._unmarked:
                    if self._clock() >= stop_at or not self._try(_about(kind, run)):
                        return  # The rest wait, so a dead network costs one timeout
                    self._unmarked.add((run.id, kind))
                queue.mark_sent(run.id, kind)
                self._unmarked.discard((run.id, kind))
        except QueueError as err:  # A message that can't be marked would be sent again
            self._hold(f"Can't keep track of messages. {err}")

    def watch(self, problem: str | None) -> None:
        """Send one message for a problem that lasts, until a check goes through again."""
        if problem is None:
            self._problem_since, self._problem_sent = None, False
            return
        if self._settings.telegram_chat_id is None or self._problem_sent:
            return
        if self._problem_since is None:
            self._problem_since = self._clock()
        if self._clock() - self._problem_since >= PROBLEM_AFTER:
            self._problem_sent = self._try(f"Novare has been stuck for over five minutes.\n{problem}")

    def _try(self, text: str) -> bool:
        if self._clock() < self._retry_at:
            return False
        try:
            send(self._settings, text)
        except MessageError as err:
            self._hold(str(err))
            return False
        self._failing = False
        return True

    def _hold(self, trouble: str) -> None:
        if not self._failing:
            self._say(f"{trouble} Trying again later.")
        self._failing = True
        self._retry_at = self._clock() + RETRY_AFTER


def _about(kind: str, run: QueuedRun) -> str:
    if kind == "approval":
        why = "\n".join(run.reasons)
        return f"Run #{run.id} needs your approval: {run.target}\n{why}\nSee it with `novare show`."
    why = run.failure
    if run.failure == INTERRUPTED and run.status == "replaced":
        why += " It's queued again: see `novare status`."
    return f"Run #{run.id} failed: {run.target}\n{why}\nRead its output with `novare log`."


def send(settings: Settings, text: str) -> None:
    try:
        token = settings.telegram_token_file.read_text().strip()
    except (OSError, UnicodeError):
        raise MessageError("Can't read the Telegram token file.") from None
    # Anything else could end up inside an error message along with the address.
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise MessageError("The Telegram token file doesn't hold a bot token.")
    if len(text) > LONGEST:
        last = text[text.rfind("\n") :][:200]  # the line that says what to do
        text = f"{text[: LONGEST - 2 - len(last)]}\n…{last}"
    body = urllib.parse.urlencode({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=10):
            pass
    except urllib.error.HTTPError as err:
        raise MessageError(f"Telegram refused a message with HTTP {err.code}.") from None
    except (OSError, ValueError, http.client.HTTPException):  # ValueError: a bad proxy setting
        raise MessageError("Can't reach Telegram.") from None
