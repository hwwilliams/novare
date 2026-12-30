import time
import urllib.error
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from test_commands import ASK, plan_change, run_step
from test_service import deploy  # noqa: F401 (a fixture)

from novare import messages, service
from novare.commits import GitError
from novare.messages import Messenger
from novare.queue import Queue, QueueError
from novare.service import step

TOKEN = "123:secret-token"


@pytest.fixture
def telegram(deploy, tmp_path, monkeypatch):  # noqa: F811
    """A stand-in for Telegram. Set `error` to make it fail."""
    (tmp_path / "token").write_text(f"{TOKEN}\n")
    settings = replace(deploy[1], telegram_token_file=tmp_path / "token", telegram_chat_id="-100")

    class Telegram:
        def __init__(self):
            self.sent, self.said, self.error, self.settings = [], [], None, settings

        def messenger(self, **kwargs):
            return Messenger(settings, self.said.append, **kwargs)

    fake = Telegram()

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def urlopen(url, body, timeout):
        assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage" and timeout
        if fake.error:
            raise fake.error
        fake.sent.append(parse_qs(body.decode())["text"][0])
        return Reply()

    monkeypatch.setattr(messages.urllib.request, "urlopen", urlopen)
    return fake


def test_a_run_that_waits_is_sent_once(deploy, telegram):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)
    messenger = telegram.messenger()
    messenger.send_runs(queue)
    messenger.send_runs(queue)
    telegram.messenger().send_runs(queue)  # after a restart
    assert len(telegram.sent) == 1
    assert telegram.sent[0].startswith("Run #1 needs your approval: playbooks/app.yml")
    assert queue.find_run(1).reasons[0] in telegram.sent[0]


def test_a_failure_is_tried_until_it_is_sent(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy)
    run_step(deploy, monkeypatch, code=4)
    now = [0]
    messenger = telegram.messenger(clock=lambda: now[0])
    telegram.error = urllib.error.URLError(f"no route to {TOKEN}")
    messenger.send_runs(queue)
    now[0] = 60
    messenger.send_runs(queue)
    assert telegram.said == ["Can't reach Telegram. Trying again later."]
    telegram.error = None
    messenger.send_runs(queue)  # too soon after the last try
    assert telegram.sent == []
    now[0] = 120
    queue.retry(1)  # The failure is still news after its run is replaced.
    messenger.send_runs(queue)
    messenger.send_runs(queue)
    assert len(telegram.sent) == 1 and "exited with code 4" in telegram.sent[0]


def test_an_old_failure_is_not_sent(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy)
    run_step(deploy, monkeypatch, code=4)
    later = Queue(queue.path, clock=lambda: queue.find_run(1).ended_at + 25 * 60 * 60)
    telegram.messenger().send_runs(later)
    assert telegram.sent == []


def test_one_message_for_a_problem_that_lasts(telegram):
    now = [0]
    messenger = telegram.messenger(clock=lambda: now[0])
    for now[0], problem in ((0, "a"), (299, "b"), (300, "b"), (900, "b")):
        messenger.watch(problem)
    assert telegram.sent == ["Novare has been stuck for over five minutes.\nb"]
    messenger.watch(None)
    for now[0] in (1000, 1301):
        messenger.watch("c" * 5000 + "\nDo this.")
    assert len(telegram.sent) == 2 and len(telegram.sent[1]) == messages.LONGEST
    assert telegram.sent[1].endswith("c\n…\nDo this.")


@pytest.mark.parametrize(
    ("token", "error", "said"),
    [
        ("not a token", None, "doesn't hold a bot token"),
        (None, None, "Can't read the Telegram token file"),
        (TOKEN, ValueError(f"proxy URL with no authority {TOKEN}"), "Can't reach Telegram"),
        (TOKEN, urllib.error.HTTPError(f"/bot{TOKEN}", 401, "no", {}, None), "HTTP 401"),
    ],
)
def test_errors_never_show_the_token(telegram, token, error, said):
    path = telegram.settings.telegram_token_file
    path.write_text(token) if token else path.unlink()
    telegram.error = error
    with pytest.raises(messages.MessageError, match=said) as caught:
        messages.send(telegram.settings, "hello")
    assert "secret" not in str(caught.value)
    # An error from urllib can hold the address, so it mustn't be printed with this one.
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def test_without_the_settings_nothing_is_sent(deploy, telegram):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)
    messenger = Messenger(deploy[1], telegram.said.append)
    messenger.send_runs(queue)
    messenger.watch("a")
    assert telegram.sent == [] and telegram.said == [] and queue.unsent()


def test_a_message_the_queue_cannot_record_is_not_sent_again(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)
    now = [0]
    messenger = telegram.messenger(clock=lambda: now[0])

    def full(self, run_id, kind):
        raise QueueError("The disk is full.")

    with monkeypatch.context() as patch:
        patch.setattr(Queue, "mark_sent", full)
        for now[0] in (0, 60, 120):
            messenger.send_runs(queue)
    messenger.send_runs(queue)
    assert len(telegram.sent) == 1 and not queue.unsent()


def test_slow_messages_wait_for_the_next_check(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)
    run = queue.unsent()[0]
    monkeypatch.setattr(Queue, "unsent", lambda self: (run, replace(run, id=2), replace(run, id=3)))
    monkeypatch.setattr(Queue, "mark_sent", lambda self, run_id, kind: None)
    now = iter(range(0, 1000, 5))
    telegram.messenger(clock=lambda: next(now)).send_runs(queue)
    assert len(telegram.sent) == 1


def test_says_an_interrupted_run_is_queued_again(deploy, telegram, monkeypatch):  # noqa: F811
    _, settings, queue = deploy
    plan_change(deploy)

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(service, "run_playbook", interrupt)
    with queue.service() as lock:
        with pytest.raises(KeyboardInterrupt):
            step(settings, queue, lock, str)
        queue.recover()
    telegram.messenger().send_runs(queue)
    assert "stopped during this run. It's queued again" in telegram.sent[0]


class Stop(BaseException):
    pass


def test_serve_sends_an_interrupted_run_before_it_starts_the_retry(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy)
    with queue.service():
        queue.start_next()  # The service stopped during this run.
    sent = []

    def playbook(*args):
        sent.extend(telegram.sent)
        raise Stop

    monkeypatch.setattr(service, "run_playbook", playbook)
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger())
    with pytest.raises(Stop):
        service.serve(telegram.settings, str)
    assert len(sent) == 1 and sent[0].startswith("Run #1 failed")


def test_serve_sends_failures_and_lasting_problems(deploy, telegram, monkeypatch):  # noqa: F811
    plan_change(deploy)
    now = [0]

    def broken(*args):
        raise GitError("Can't fetch the branch.")

    def sleep(seconds):
        now[0] += 400
        if len(telegram.sent) == 2:
            raise Stop
        assert now[0] < 4000, telegram.sent
        monkeypatch.setattr(service, "check_merges", broken)

    monkeypatch.setattr(service, "run_playbook", lambda *args: 4)
    monkeypatch.setattr(service, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger(clock=lambda: now[0]))
    with pytest.raises(Stop):
        service.serve(telegram.settings, str)
    assert "Run #1 failed" in telegram.sent[0] and "stuck" in telegram.sent[1]
