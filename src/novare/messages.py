"""Tells you on Telegram what needs your attention."""

import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from novare.queue import Queue, QueuedRun, QueueError
from novare.settings import Settings

PROBLEM_AFTER = 5 * 60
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
        self._problem_since: float | None = None
        self._problem_sent = False

    def send_runs(self, queue: Queue) -> None:
        """Send for each run that newly waits for approval or has failed."""
        if self._settings.telegram_chat_id is None:
            return
        try:
            for kind, run in queue.unsent():
                if not self._try(_about(kind, run)):
                    return  # The rest wait, so a dead network costs one timeout
                queue.mark_sent(run.id, kind)
        except QueueError as err:
            self._say(f"Can't read what to send. {err}")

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
            self._problem_sent = self._try(f"Novare has been stuck for five minutes.\n{problem}")

    def _try(self, text: str) -> bool:
        try:
            send(self._settings, text)
        except MessageError as err:
            if not self._failing:
                self._say(f"{err} Trying again later.")
            self._failing = True
            return False
        self._failing = False
        return True


def _about(kind: str, run: QueuedRun) -> str:
    where = f"{run.playbook} on {', '.join(run.hosts)} ({run.commit[:12]})"
    if kind == "approval":
        why = "\n".join(run.reasons)
        return f"Run #{run.id} needs your approval: {where}\n{why}\nSee it with `novare show`."
    return f"Run #{run.id} failed: {where}\n{run.failure}\nRead its output with `novare log`."


def send(settings: Settings, text: str) -> None:
    try:
        token = settings.telegram_token_file.read_text().strip()
    except (OSError, UnicodeError):
        raise MessageError("Can't read the Telegram token file.") from None
    # Anything else could end up inside an error message along with the address.
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise MessageError("The Telegram token file doesn't hold a bot token.")
    if len(text) > LONGEST:
        text = f"{text[: LONGEST - 2]}\n…"
    body = urllib.parse.urlencode({"chat_id": settings.telegram_chat_id, "text": text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=10):
            pass
    except urllib.error.HTTPError as err:
        raise MessageError(f"Telegram refused a message with HTTP {err.code}.") from None
    except (OSError, http.client.HTTPException):
        raise MessageError("Can't reach Telegram.") from None
