import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_service import change, deploy  # noqa: F401 (a fixture)

from novare import cli, commands, service
from novare.queue import Queue, QueueError
from novare.service import step

HOST = "app-01.example.com"
ASK = {"inventory/group_vars/app.yml": "novare_policy: ask"}


@pytest.fixture
def novare(deploy, capsys):  # noqa: F811
    """Run a queue command as the shell would, and return its exit code and output."""
    settings = deploy[1]
    path = settings.data.parent / "novare.toml"
    path.write_text(f"repo = '{settings.repo}'\ndata = '{settings.data}'\n")

    def run(command, *args):
        capsys.readouterr()
        code = cli.main([command, str(path), *map(str, args)])
        out = capsys.readouterr()
        return code, out.out + out.err

    return run


def plan_change(deploy_, **files):
    """Plan a first commit and then a change to it, without starting anything."""
    commit, settings, queue = deploy_
    first = commit(**files)
    paused = queue.snapshot().paused
    queue.set_paused(True)
    with queue.service() as lock:
        step(settings, queue, lock, str)
        second = change(lambda parent, **more: commit(parent, **files, **more), first)
        step(settings, queue, lock, str)
    queue.set_paused(paused)
    return second


def run_step(deploy_, monkeypatch, code=0):
    _, settings, queue = deploy_

    def playbook(settings, run, lock):
        logs = settings.data / "logs"
        logs.mkdir(exist_ok=True)
        (logs / run.log_file).write_text("one\ttab\n\x1b[2Jtwo\n")
        return code

    monkeypatch.setattr(service, "run_playbook", playbook)
    with queue.service() as lock:
        return step(settings, queue, lock, str)


def test_a_missing_queue_is_not_created(tmp_path, capsys):
    path = tmp_path / "novare.toml"
    path.write_text("repo = 'repo'\ndata = 'data'\n")
    for command in ("status", "resume"):
        assert cli.main([command, str(path)]) == 2
        assert "There's no queue" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_resume_then_pause(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    queue.set_paused(True)
    second = plan_change(deploy)
    _, out = novare("status")
    assert "Paused" in out and f"#1 ready: playbooks/app.yml on {HOST} ({second[:12]})" in out
    code, out = novare("resume")
    assert code == 0 and not queue.snapshot().paused and "Deploys are on." in out and "#1 ready" in out
    run_step(deploy, monkeypatch)
    assert "Nothing is queued." in novare("status")[1]
    assert f"#1 done: playbooks/app.yml on {HOST}" in novare("history")[1]
    assert novare("log", 1) == (0, "one\ttab\n\\x1b[2Jtwo\n")
    assert novare("pause")[0] == 0 and queue.snapshot().paused


def test_approves_a_waiting_run(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    second = plan_change(deploy, **ASK)
    _, out = novare("status")
    assert "#1 needs your approval" in out and queue.find_run(1).reasons[0] in out
    _, out = novare("show", 1)
    assert f"Commit: {second}" in out and "roles/app/tasks/main.yml" in out and "Policy: ask" in out
    assert run_step(deploy, monkeypatch) == (False, None)
    monkeypatch.setattr("getpass.getuser", lambda: "operator")
    code, out = novare("approve", 1)
    assert code == 0 and "when its turn comes" in out
    assert queue.find_run(1).approved_by == "operator"
    assert "Approved by operator" in novare("show", 1)[1]
    code, out = novare("approve", 1)
    assert code == 2 and "must be waiting" in out
    run_step(deploy, monkeypatch)
    assert queue.snapshot().deployed == {HOST: second}


def test_retries_and_skips_a_failed_run(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy)
    run_step(deploy, monkeypatch, code=4)
    _, out = novare("status")
    assert "#1 failed" in out and "exited with code 4" in out
    code, out = novare("retry", 1)
    assert code == 0 and "queued again as run #2" in out
    queue.set_paused(True)
    assert "never started" in novare("log", 2)[1]
    run_id = queue.snapshot().opened[0].run.id
    code, out = novare("skip", run_id)
    assert code == 0 and "Skipped run #2" in out
    assert not queue.snapshot().opened


def test_says_what_holds_an_approved_run(deploy, novare):  # noqa: F811
    commit, settings, queue = deploy
    second = plan_change(deploy, **ASK)
    commit(second, **{**ASK, "novare.yml": "layout: 9"})
    with queue.service() as lock:
        step(settings, queue, lock, str)
    assert "Nothing will deploy until" in novare("status")[1]
    assert "It's held until" in novare("approve", 1)[1]


def test_lost_output_and_unknown_runs(deploy, novare, monkeypatch):  # noqa: F811
    settings = deploy[1]
    plan_change(deploy)
    run_step(deploy, monkeypatch)
    (settings.data / "logs" / "1.log").unlink()
    code, out = novare("log", 1)
    assert code == 2 and "30 days old" in out
    for command in ("show", "log", "approve", "retry", "skip"):
        code, out = novare(command, 9)
        assert code == 2 and "Run #9 doesn't exist." in out
    assert deploy[2].history(1)[0].status == "done"


def test_a_name_from_the_repo_cannot_add_lines(deploy, novare):  # noqa: F811
    forged = "roles/app/files/a\nApproved by someone"
    plan_change(deploy, **ASK)
    commit, settings, queue = deploy
    last = queue.snapshot().planned
    commit(last, **{**ASK, forged: "x", "ansible.cfg": "[defaults]"})
    with queue.service() as lock:
        step(settings, queue, lock, str)
    number = queue.snapshot().opened[0].run.id
    _, out = novare("show", number)
    assert "a\\nApproved by someone" in out and "\nApproved by someone" not in out
    assert "tied to no run:\n  ansible.cfg: Ansible settings can affect any run." in out


def test_status_shows_what_else_holds_a_failed_run(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy)
    run_step(deploy, monkeypatch, code=4)
    real = queue.snapshot()
    held = replace(real.opened[0], blocking_reason="Run #9 has an open failure.")
    monkeypatch.setattr(Queue, "snapshot", lambda self: replace(real, opened=(held,)))
    assert "Held: Run #9 has an open failure." in novare("status")[1]
    monkeypatch.setattr(Queue, "snapshot", lambda self: real)
    assert "Held:" not in novare("status")[1]


def test_a_saved_change_is_reported_when_the_next_read_fails(deploy, monkeypatch):  # noqa: F811
    queue = deploy[2]
    plan_change(deploy, **ASK)

    def broken(self):
        raise QueueError("Can't read the queue.")

    said = []
    with monkeypatch.context() as patch:
        patch.setattr(Queue, "snapshot", broken)
        commands.approve(queue, 1, said.append)
        commands.pause(queue, said.append)
        commands.resume(queue, said.append)
    assert said[0].startswith("Approved run #1.") and "Deploys are on" in said[-1]
    assert queue.find_run(1).status == "ready" and not queue.snapshot().paused


@pytest.mark.parametrize("number", ["0", "-1", str(2**63)])
def test_refuses_numbers_the_queue_cannot_hold(novare, number):
    for args in (["show", number], ["history", "--limit", number]):
        with pytest.raises(SystemExit):
            novare(*args)


def test_output_to_a_reader_that_has_left(deploy, novare, monkeypatch):  # noqa: F811
    plan_change(deploy)
    run_step(deploy, monkeypatch)
    settings = deploy[1]
    reader, writer = os.pipe()
    os.close(reader)
    done = subprocess.run(
        [Path(sys.executable).with_name("novare"), "log", str(settings.data.parent / "novare.toml"), "1"],
        stdout=writer,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    os.close(writer)
    assert (done.returncode, done.stderr) == (0, b"")
