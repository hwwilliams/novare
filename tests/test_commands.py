import pytest
from conftest import git
from test_service import change, deploy  # noqa: F401 (a fixture)

from novare import cli, service
from novare.queue import Queue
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
    paused = queue.paused()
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
    for command in (["status"], ["resume"]):
        assert cli.main([*command, str(path)]) == 2
        assert "no queue" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_resume_then_pause(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    queue.set_paused(True)
    second = plan_change(deploy)
    _, out = novare("status")
    assert "Paused" in out and f"#1 ready: playbooks/app.yml on {HOST} ({second[:12]})" in out
    code, out = novare("resume")
    assert code == 0 and not queue.paused() and "Deploys are on." in out and "#1 ready" in out
    run_step(deploy, monkeypatch)
    assert "Nothing is queued." in novare("status")[1]
    assert f"#1 done: playbooks/app.yml on {HOST}" in novare("history")[1]
    assert novare("log", 1) == (0, "one\ttab\n\\x1b[2Jtwo\n")
    assert novare("pause")[0] == 0 and queue.paused()


def test_approves_a_waiting_run(deploy, novare, monkeypatch):  # noqa: F811
    queue = deploy[2]
    second = plan_change(deploy, **ASK)
    _, out = novare("status")
    assert "#1 needs your approval" in out and queue.get_run(1).reasons[0] in out
    _, out = novare("show", 1)
    assert f"Commit: {second}" in out and "roles/app/tasks/main.yml" in out and "Policy: ask" in out
    assert run_step(deploy, monkeypatch) == (False, None)
    monkeypatch.setattr("getpass.getuser", lambda: "operator")
    code, out = novare("approve", 1)
    assert code == 0 and "when its turn comes" in out
    assert queue.get_run(1).approved_by == "operator"
    assert "Approved by operator" in novare("show", 1)[1]
    code, out = novare("approve", 1)
    assert code == 2 and "must be waiting" in out
    run_step(deploy, monkeypatch)
    assert queue.deployed_commits() == {HOST: second}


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
    run_id = queue.open_runs()[0].run.id
    code, out = novare("skip", run_id)
    assert code == 0 and "Skipped run #2" in out
    assert not queue.open_runs()


def test_says_what_holds_an_approved_run(deploy, novare):  # noqa: F811
    commit, settings, queue = deploy
    second = plan_change(deploy, **ASK)
    commit(second, **{**ASK, "novare.yml": "layout: 9"})
    with queue.service() as lock:
        step(settings, queue, lock, str)
    assert "Nothing will deploy until" in novare("status")[1]
    assert "It's held until" in novare("approve", 1)[1]
    queue.set_paused(True)
    git(settings.data.parent.parent, "update-ref", "refs/heads/main", second)
    assert "never started" in novare("log", 1)[1]


def test_lost_output_and_unknown_runs(deploy, novare, monkeypatch):  # noqa: F811
    settings = deploy[1]
    plan_change(deploy)
    run_step(deploy, monkeypatch)
    (settings.data / "logs" / "1.log").unlink()
    code, out = novare("log", 1)
    assert code == 2 and "30 days" in out
    for command in ("show", "log", "approve", "retry", "skip"):
        code, out = novare(command, 9)
        assert code == 2 and "Run #9 doesn't exist." in out
    assert Queue(settings.data / "queue.db").history(1)[0].status == "done"
