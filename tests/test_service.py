import os
import signal
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import git

from novare import NovareError, cli, service
from novare.queue import Queue, QueueError
from novare.service import step
from novare.settings import Settings

PLAYBOOK = "- hosts: app\n  gather_facts: false\n  roles: [app]\n"


@pytest.fixture
def deploy(tmp_path, history):
    """A watched repo with one host, and a queue that isn't paused."""
    root, save = history
    git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    files = {
        "novare.yml": "layout: 1",
        "inventory/hosts.yml": "app: {hosts: {app-01.example.com: {ansible_connection: local}}}",
        "inventory/group_vars/app.yml": "novare_policy: auto",
        "playbooks/app.yml": PLAYBOOK,
        "roles/app/tasks/main.yml": "- debug: {msg: first}",
    }

    def commit(parent=None, **changes):
        for name, text in {**files, **changes}.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        return save(parent)

    data = root / ".git" / "novare"
    data.mkdir()
    queue = Queue(data / "queue.db")
    queue.set_paused(False)
    return commit, Settings(str(root), data), queue


def change(commit, first, message="second"):
    return commit(first, **{"roles/app/tasks/main.yml": f"- debug: {{msg: {message}}}"})


def test_deploys_a_merge(deploy):
    commit, settings, queue = deploy
    first = commit()
    said = []
    with queue.service() as lock:
        assert step(settings, queue, lock, said.append) == (True, None)
        assert step(settings, queue, lock, said.append) == (False, None)
        second = change(commit, first)
        assert step(settings, queue, lock, said.append) == (True, None)  # Planned
        assert queue.history()[0].status == "ready"
        assert step(settings, queue, lock, said.append) == (True, None)  # Run
    assert queue.snapshot().deployed == {"app-01.example.com": second}
    assert said[-1] == "Run #1 done."
    assert "second" in (settings.data / "logs" / "1.log").read_text()


def test_holds_runs_while_the_newest_commit_cannot_be_planned(deploy, monkeypatch):
    commit, settings, queue = deploy
    first = commit()
    monkeypatch.setattr(service, "run_playbook", lambda *args: pytest.fail("A held run started"))
    queue.set_paused(True)
    with queue.service() as lock:
        step(settings, queue, lock, str)
        second = change(commit, first)
        step(settings, queue, lock, str)
        queue.set_paused(False)
        commit(second, **{"novare.yml": "layout: 9"})
        busy, trouble = step(settings, queue, lock, str)
        assert not busy and "novare.yml" in trouble
        # Going back to the planned commit ends the hold.
        git(settings.data.parent.parent, "update-ref", "refs/heads/main", second)
        monkeypatch.setattr(service, "run_playbook", lambda *args: 0)
        assert step(settings, queue, lock, str) == (True, None)
        assert queue.history()[0].status == "done"


def test_a_failed_fetch_starts_nothing(deploy, monkeypatch):
    commit, settings, queue = deploy
    first = commit()
    with queue.service() as lock:
        step(settings, queue, lock, str)
        change(commit, first)
        queue.set_paused(True)
        step(settings, queue, lock, str)
        queue.set_paused(False)
        monkeypatch.setattr(service, "run_playbook", lambda *args: pytest.fail("A run started"))
        busy, trouble = step(replace(settings, repo=str(settings.data / "none")), queue, lock, str)
    assert not busy and trouble == "Can't fetch the branch."


def test_a_run_that_cannot_start_fails_and_an_interrupted_one_is_retried(deploy, monkeypatch):
    commit, settings, queue = deploy
    first = commit()

    def interrupt(*args):
        raise KeyboardInterrupt

    with queue.service() as lock:
        step(settings, queue, lock, str)
        second = change(commit, first)
        monkeypatch.setattr(service, "run_playbook", interrupt)
        step(settings, queue, lock, str)
        with pytest.raises(KeyboardInterrupt):
            step(settings, queue, lock, str)

        def refuse(*args):
            raise NovareError("Can't check out the commit.")

        monkeypatch.setattr(service, "run_playbook", refuse)
        said = []
        assert step(settings, queue, lock, said.append) == (True, None)  # Recovered
        assert step(settings, queue, lock, said.append) == (True, None)
    assert said == [
        "Run #1 was interrupted.",
        f"Run #2 started: playbooks/app.yml on app-01.example.com ({second[:12]})",
        "Run #2 failed. Can't check out the commit.",
    ]


def test_removes_output_older_than_the_limit(deploy):
    commit, settings, queue = deploy
    commit()
    logs = settings.data / "logs"
    logs.mkdir()
    for name, days in (("1.log", 31), ("2.log", 29)):
        (logs / name).touch()
        then = time.time() - days * 24 * 60 * 60
        os.utime(logs / name, (then, then))
    with queue.service() as lock:
        step(settings, queue, lock, str)
    assert [path.name for path in logs.iterdir()] == ["2.log"]


def test_serve_stops_cleanly_on_sigterm(tmp_path, monkeypatch, capsys):
    config = tmp_path / "settings.toml"
    config.write_text('repo = "none"\ndata = "data"')
    previous = signal.getsignal(signal.SIGTERM)
    # Only the service's own clock: subprocess sleeps with the real module while it waits for Git.
    clock = SimpleNamespace(time=time.time, sleep=lambda seconds: signal.raise_signal(signal.SIGTERM))
    monkeypatch.setattr(service, "time", clock)
    assert cli.main(["serve", str(config)]) == 0
    out = capsys.readouterr().out
    assert "paused" in out and "Can't fetch the branch." in out and out.endswith("Stopped.\n")
    assert signal.getsignal(signal.SIGTERM) == previous


def test_serve_reports_bad_settings(tmp_path, capsys):
    assert cli.main(["serve", str(tmp_path / "missing.toml")]) == 2
    assert "Can't read the settings" in capsys.readouterr().err


def test_nothing_starts_until_the_newest_commit_is_planned(deploy, monkeypatch):
    commit, settings, queue = deploy
    commit()
    monkeypatch.setattr(service, "check_merges", lambda *args: True)
    monkeypatch.setattr(queue, "start_next", lambda: pytest.fail("A run started"))
    with queue.service() as lock:
        assert step(settings, queue, lock, str) == (True, None)


def test_keeps_a_result_until_it_can_be_saved(deploy, monkeypatch):
    commit, settings, queue = deploy
    first = commit()
    finish, attempts, ran, said = queue.finish, [], [], []

    def locked(*args, **kwargs):
        attempts.append(args)
        if len(attempts) < 3:
            raise QueueError("The queue is locked.")
        return finish(*args, **kwargs)

    monkeypatch.setattr(queue, "finish", locked)
    monkeypatch.setattr(service, "run_playbook", lambda *args: ran.append(1) or 0)
    monkeypatch.setattr(service, "time", SimpleNamespace(time=time.time, sleep=lambda seconds: None))
    with queue.service() as lock:
        step(settings, queue, lock, str)
        change(commit, first)
        step(settings, queue, lock, str)
        assert step(settings, queue, lock, said.append) == (True, None)
    assert (len(attempts), ran) == (3, [1])
    assert said[1:] == ["Can't save the result of run #1. Trying again. The queue is locked.", "Run #1 done."]


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_second_signal_cannot_cut_the_cleanup_short(tmp_path, monkeypatch, number):
    config = tmp_path / "settings.toml"
    config.write_text('repo = "none"\ndata = "data"')
    cleaned = []

    def serve(settings, say):
        try:
            signal.raise_signal(number)
        finally:
            for again in cli.STOP_SIGNALS:
                signal.raise_signal(again)
            cleaned.append(True)

    monkeypatch.setattr(cli, "serve", serve)
    previous = [signal.getsignal(each) for each in cli.STOP_SIGNALS]
    assert cli.main(["serve", str(config)]) == 0
    assert cleaned == [True]
    assert [signal.getsignal(each) for each in cli.STOP_SIGNALS] == previous
