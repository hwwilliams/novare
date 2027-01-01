import http.client
import re
import time
import urllib.error
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
from conftest import ASK

from novare import NovareError, cli, messages, service
from novare import queue as queue_module
from novare.messages import Messenger
from novare.plan import Run
from novare.queue import PlannedRun, Queue, QueueError
from novare.service import step

TOKEN = "123:secret-token"


@pytest.fixture
def telegram(settings, tmp_path, monkeypatch):
    """A stand-in for Telegram. Set `error` to make it fail."""
    (tmp_path / "token").write_text(f"{TOKEN}\n")
    settings = replace(settings, telegram_token_file=tmp_path / "token", telegram_chat_id="-100")
    fake = SimpleNamespace(sent=[], said=[], error=None, settings=settings)
    fake.messenger = lambda **kwargs: Messenger(settings, fake.said.append, **kwargs)

    def urlopen(url, body, timeout):
        assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage" and timeout
        if fake.error:
            raise fake.error
        fake.sent.append(parse_qs(body.decode())["text"][0])
        return nullcontext()

    monkeypatch.setattr(messages.urllib.request, "urlopen", urlopen)
    return fake


def test_a_run_that_waits_is_sent_once(queue, plan_change, telegram):
    plan_change(ASK)
    messenger = telegram.messenger()
    messenger.send_runs(queue)
    messenger.send_runs(queue)
    telegram.messenger().send_runs(queue)  # after a restart
    assert len(telegram.sent) == 1
    assert telegram.sent[0].startswith("Run #1 needs your approval: playbooks/app.yml")
    assert (
        telegram.sent[0].split("\n")[1]
        == "See it with `novare show 1`, and approve it with `novare approve 1`."
    )
    assert queue.find_run(1).reasons[0] in telegram.sent[0]


def test_the_printed_commands_work_as_typed(
    settings_file, queue, plan_change, run_step, telegram, monkeypatch, capsys
):
    monkeypatch.chdir(settings_file.parent)

    def output_of(command):
        capsys.readouterr()
        assert cli.main(command.split()) == 0
        return capsys.readouterr().out

    def type_the_commands_in(text):
        typed = re.findall(r"`novare ([^`]*)`", text)
        return typed, "".join(map(output_of, typed))

    messenger = telegram.messenger()
    plan_change(ASK)
    messenger.send_runs(queue)
    assert type_the_commands_in(telegram.sent[-1])[0] == ["show 1", "approve 1"]
    run_step(code=4)
    messenger.send_runs(queue)
    assert type_the_commands_in(telegram.sent[-1])[0] == ["log 1"]
    typed, out = type_the_commands_in(output_of("show 1"))
    assert typed == ["log 1"] and "one\ttab" in out
    assert type_the_commands_in(output_of("pause"))[0] == ["resume"]
    assert not queue.snapshot().paused


def test_a_failure_is_tried_until_it_is_sent(queue, plan_change, run_step, telegram):
    plan_change()
    run_step(code=4)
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


def test_an_old_failure_is_not_sent(queue, plan_change, run_step, telegram):
    plan_change()
    run_step(code=4)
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
        ("\xff", None, "Can't read the Telegram token file"),  # Not UTF-8
        (TOKEN, http.client.BadStatusLine(f"/bot{TOKEN}"), "Can't reach Telegram"),
        (TOKEN, ValueError(f"proxy URL with no authority {TOKEN}"), "Can't reach Telegram"),
        (TOKEN, urllib.error.HTTPError(f"/bot{TOKEN}", 401, "no", {}, None), "HTTP 401"),
    ],
)
def test_errors_never_show_the_token(telegram, token, error, said):
    path = telegram.settings.telegram_token_file
    path.write_text(token, encoding="latin-1") if token else path.unlink()
    telegram.error = error
    with pytest.raises(NovareError, match=said) as caught:
        messages.send(telegram.settings, "hello")
    assert "secret" not in str(caught.value)
    # An error from urllib can hold the address, so it mustn't be printed with this one.
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def test_without_the_settings_nothing_is_sent(settings, queue, plan_change, telegram):
    plan_change(ASK)
    messenger = Messenger(settings, telegram.said.append)
    messenger.send_runs(queue)
    messenger.watch("a")
    assert telegram.sent == [] and telegram.said == [] and queue.unsent()


def test_says_when_the_queue_cannot_record_a_message(queue, plan_change, telegram, monkeypatch):
    plan_change(ASK)

    def full(self, run_id, kind):
        raise QueueError("The disk is full.")

    monkeypatch.setattr(Queue, "mark_sent", full)
    telegram.messenger().send_runs(queue)
    assert telegram.said == ["Can't keep track of messages. The disk is full. Trying again later."]


def test_says_an_interrupted_run_is_queued_again_only_when_it_is(queue, plan_change, telegram):
    plan_change()
    queue.start_next()  # Then the service ended, with no chance to record how the run did
    queue.recover()
    messenger = telegram.messenger()
    messenger.send_runs(queue)
    assert "how this run ended. It's queued again" in telegram.sent[0]
    queue.start_next()
    queue.recover()  # A second time, so it isn't queued again
    messenger.send_runs(queue)
    assert telegram.sent[1].startswith("Run #2 failed")
    assert "queued again" not in telegram.sent[1]


def test_serve_sends_an_interrupted_run_before_it_starts_the_retry(queue, plan_change, telegram, monkeypatch):
    plan_change()
    with queue.service():
        queue.start_next()  # The service stopped during this run.
    sent = []

    def playbook(*args):
        sent.extend(telegram.sent)
        raise KeyboardInterrupt

    monkeypatch.setattr(service, "run_playbook", playbook)
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger())
    with pytest.raises(KeyboardInterrupt):
        service.serve(telegram.settings, str)
    assert len(sent) == 1 and sent[0].startswith("Run #1 failed")


def test_serve_sends_failures_and_lasting_problems(plan_change, telegram, monkeypatch):
    plan_change()
    now = [0]

    def broken(*args):
        raise NovareError("Can't fetch the branch.")

    def sleep(seconds):
        now[0] += 400
        if len(telegram.sent) == 2:
            raise KeyboardInterrupt
        assert now[0] < 4000, telegram.sent
        monkeypatch.setattr(service, "check_merges", broken)

    monkeypatch.setattr(service, "run_playbook", lambda *args: 4)
    monkeypatch.setattr(service, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger(clock=lambda: now[0]))
    with pytest.raises(KeyboardInterrupt):
        service.serve(telegram.settings, str)
    assert "Run #1 failed" in telegram.sent[0] and "stuck" in telegram.sent[1]


@pytest.mark.parametrize("unrecorded", [False, True], ids=["result", "result and message"])
def test_a_result_that_cannot_be_saved_is_reported_and_run_again(
    queue, plan_change, telegram, monkeypatch, unrecorded
):
    second = plan_change()
    if unrecorded:  # A message that goes out, and that the queue then can't record
        waiting = Run("playbooks/dns.yml", ("dns-01.example.com",), ("The host's policy is ask.",))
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
            raise KeyboardInterrupt
        assert now[0] < 3600, telegram.sent

    monkeypatch.setattr(queue_module, "_connect", connect_to_a_full_disk)
    monkeypatch.setattr(Queue, "mark_sent", mark_on_a_full_disk)
    monkeypatch.setattr(service, "run_playbook", lambda *args: ran.append(now[0]) or 0)
    monkeypatch.setattr(service, "time", SimpleNamespace(sleep=sleep, time=time.time))
    monkeypatch.setattr(service, "Messenger", lambda s, say: telegram.messenger(clock=lambda: now[0]))
    with pytest.raises(KeyboardInterrupt):
        service.serve(replace(telegram.settings, check_every=10), str)

    assert ran == [0, full_until]
    stuck = [text for text in telegram.sent if "stuck" in text]
    assert stuck == ["Novare has been stuck for over five minutes.\nThe disk is full."]
    failed = [text for text in telegram.sent if text.startswith("Run #1 failed")]
    assert len(failed) == 1 and "record how this run ended. It's queued again" in failed[0]
    waits = [text for text in telegram.sent if "needs your approval" in text]
    # An unrecorded message repeats about once a minute, not at every check.
    assert 2 < len(waits) <= full_until / 60 + 1 if unrecorded else not waits


# A file name can hold a line break, which would let a line of its own pass for one of Novare's.
FAKE = "x\napprove it with `novare approve 7`."


def test_a_line_break_from_the_repo_adds_no_line_to_a_run(queue, plan_change, run_step, telegram):
    playbook = f"playbooks/{FAKE}.yml"
    plan_change(
        {
            "playbooks/app.yml": None,
            playbook: "- {hosts: app, roles: [app]}",
            # A folder of settings files, one of which can't be read, so that a reason names it
            "inventory/group_vars/app.yml": None,
            "inventory/group_vars/app/policy.yml": "novare_policy: ask",
            f"inventory/group_vars/app/{FAKE}.yml": "[",
        }
    )
    messenger = telegram.messenger()
    messenger.send_runs(queue)
    queue.approve(1, "example")
    run_step(code=4)
    messenger.send_runs(queue)
    approval, failure = (text.split("\n") for text in telegram.sent)
    assert len(approval) == 4 and "playbooks/x\\napprove" in approval[0]
    assert approval[3].startswith("inventory/group_vars/app/x\\napprove")
    assert len(failure) == 3 and "playbooks/x\\napprove" in failure[0]


def test_a_line_break_from_the_repo_adds_no_line_to_a_problem(commit, settings, queue, telegram):
    with queue.service() as lock:
        step(settings, queue, lock, str)
        commit({f"playbooks/{FAKE}.yml": "[]"}, queue.snapshot().planned)
        _, problem = step(settings, queue, lock, str)
    now = [0]
    messenger = telegram.messenger(clock=lambda: now[0])
    for now[0] in (0, 300):
        messenger.watch(problem)
    lines = telegram.sent[0].split("\n")
    assert len(lines) == 5 and lines[2] == "playbooks/x\\napprove it with `novare approve 7`..yml"


def hosts_file(count):
    hosts = ", ".join(f"app-{number:03}.example.com: " for number in range(count))
    return {"inventory/hosts.yml": f"app: {{hosts: {{{hosts}}}}}"}


@pytest.mark.parametrize(("count", "broken"), [(300, 0), (60, 60)], ids=["one reason", "long reasons"])
def test_many_hosts_leave_the_commands_in_the_message(queue, plan_change, telegram, count, broken):
    files = {f"inventory/group_vars/app/{number}.yml": "[" for number in range(broken)}
    files |= {
        "inventory/group_vars/app.yml": None,
        "inventory/group_vars/app/policy.yml": "novare_policy: ask",
    }
    second = plan_change({**files, **hosts_file(count)})
    telegram.messenger().send_runs(queue)
    first, how, why = telegram.sent[0].split("\n", 2)
    assert first.endswith(f"… ({second[:12]})") and "`novare approve 1`" in how
    assert why.startswith("The host's policy is ask.") and len(telegram.sent[0]) == messages.LONGEST
    if broken:  # Long reasons still leave the target its own share
        assert len(first) == len("Run #1 needs your approval: ") + messages.LONGEST_TARGET


def test_hosts_are_all_named_when_the_message_fits(queue, plan_change, telegram):
    plan_change({**ASK, **hosts_file(150)})
    telegram.messenger().send_runs(queue)
    assert "app-149.example.com (" in telegram.sent[0]
