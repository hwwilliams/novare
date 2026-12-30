import time
import urllib.error
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from test_commands import ASK, plan_change, run_step
from test_service import deploy  # noqa: F401 (a fixture)

from novare import NovareError, messages, service
from novare import queue as queue_module
from novare.messages import Messenger
from novare.plan import Run
from novare.queue import PlannedRun, Queue, QueueError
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
    assert telegram.sent[0].split("\n")[1] == "See it with `novare show`."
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
        messenger.watch("c" * 5000)
    assert len(telegram.sent) == 2 and len(telegram.sent[1]) == messages.LONGEST
    assert telegram.sent[1].endswith("c…")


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
    with pytest.raises(NovareError, match=said) as caught:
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


def test_says_when_the_queue_cannot_record_a_message(deploy, telegram, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)

    def full(self, run_id, kind):
        raise QueueError("The disk is full.")

    monkeypatch.setattr(Queue, "mark_sent", full)
    telegram.messenger().send_runs(queue)
    assert telegram.said == ["Can't keep track of messages. The disk is full. Trying again later."]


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
    assert "how this run ended. It's queued again" in telegram.sent[0]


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
        raise NovareError("Can't fetch the branch.")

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


@pytest.mark.parametrize("unrecorded", [False, True], ids=["result", "result and message"])
def test_a_result_that_cannot_be_saved_is_reported_and_run_again(deploy, telegram, monkeypatch, unrecorded):  # noqa: F811
    queue = deploy[2]
    second = plan_change(deploy)
    if unrecorded:  # A message that goes out, and that the queue then can't record
        waiting = Run("playbooks/dns.yml", ("dns-01.example.com",), ("A change.",), ())
        queue.add_merge(second, [PlannedRun(waiting, second, ())])
    now, ran, full_until = [0], [], 1200
    connect, mark_sent = queue_module._connect, Queue.mark_sent

    def connect_to_a_full_disk(path, *, write=False):
        if write and ran and now[0] < full_until:
            raise QueueError("The disk is full.")
        return connect(path, write=write)

    def mark_on_a_full_disk(*args):
        if unrecorded and now[0] < full_until:
            raise QueueError("The disk is full.")
        mark_sent(*args)

    def sleep(seconds):
        now[0] += seconds
        if queue.history(1)[0].status == "done":
            raise Stop
        assert now[0] < 3600, telegram.sent

    monkeypatch.setattr(queue_module, "_connect", connect_to_a_full_disk)
    monkeypatch.setattr(Queue, "mark_sent", mark_on_a_full_disk)
    monkeypatch.setattr(service, "run_playbook", lambda *args: ran.append(now[0]) or 0)
    monkeypatch.setattr(service, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger(clock=lambda: now[0]))
    with pytest.raises(Stop):
        service.serve(replace(telegram.settings, check_every=10), str)

    assert ran == [0, full_until]
    stuck = [text for text in telegram.sent if "stuck" in text]
    assert stuck == ["Novare has been stuck for over five minutes.\nThe disk is full."]
    failed = [text for text in telegram.sent if text.startswith("Run #1 failed")]
    assert len(failed) == 1 and "record how this run ended. It's queued again" in failed[0]
    waits = [text for text in telegram.sent if "needs your approval" in text]
    # An unrecorded message repeats about once a minute, not at every check.
    assert 2 < len(waits) <= full_until / 60 + 1 if unrecorded else not waits
