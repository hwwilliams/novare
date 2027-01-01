import os
import signal
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import CHANGE, git

from novare import NovareError, cli, service
from novare.queue import Queue
from novare.service import step


def test_deploys_a_merge(commit, settings, queue):
    first = commit()
    said = []
    with queue.service() as lock:
        assert step(settings, queue, lock, said.append) == (True, None)
        assert step(settings, queue, lock, said.append) == (False, None)
        second = commit(CHANGE, first)
        assert step(settings, queue, lock, said.append) == (True, None)  # Planned
        assert queue.history()[0].status == "ready"
        assert step(settings, queue, lock, said.append) == (True, None)  # Run
    assert queue.snapshot().deployed == {"app-01.example.com": second}
    assert said[-1] == "Run #1 done."
    assert "second" in (settings.data / "logs" / "1.log").read_text()


def test_a_new_installation_plans_a_merge_and_starts_nothing_until_resumed(commit, settings, monkeypatch):
    # Beside the app host, which deploys by itself, one with no policy
    files = {
        "inventory/hosts.yml": "app: {hosts: {app-01.example.com: }}\ndb: {hosts: {db-01.example.com: }}",
        "playbooks/db.yml": "- {hosts: db, roles: [app]}",
    }
    started = []
    monkeypatch.setattr(service, "run_playbook", lambda _, run, lock: started.append(run.hosts) or 0)
    queue = Queue(settings.queue_file)  # As `novare serve` makes it at its first start
    first = commit(files)
    with queue.service() as lock:
        assert step(settings, queue, lock, str) == (True, None)
        commit({**files, **CHANGE}, first)
        assert step(settings, queue, lock, str) == (True, None)  # Planned
        assert step(settings, queue, lock, str) == (False, None)
        assert queue.snapshot().paused and started == []
        queue.set_paused(False)
        assert step(settings, queue, lock, str) == (True, None)
        assert step(settings, queue, lock, str) == (False, None)
    assert started == [("app-01.example.com",)]
    assert {run.hosts: run.status for run in queue.history()} == {
        ("app-01.example.com",): "done",
        ("db-01.example.com",): "waiting",
    }


def test_reports_a_merge_and_what_no_run_covers(commit, settings, queue):
    first = commit()
    said = []
    with queue.service() as lock:
        step(settings, queue, lock, said.append)
        # A file name from the repo can't start a line of its own
        second = commit({"ansible.cfg": "[defaults]", "odd\nRun #1 done.": ""}, first)
        assert step(settings, queue, lock, said.append) == (True, None)
        assert step(settings, queue, lock, said.append) == (False, None)
    assert queue.history() == ()
    assert said == [
        f"Planned {second[:12]}.",
        "No run covers a change in ansible.cfg. Ansible settings can affect any run.",
        "No run covers a change in odd\\nRun #1 done.. Novare can't tell what reads this file.",
    ]


def test_reports_a_change_without_a_run_in_a_file_that_has_a_run(commit, settings, queue):
    files = {"roles/app/tasks/main.yml": "- debug: {msg: '{{ used }}'}"}
    group = "inventory/group_vars/app.yml"
    first = commit({**files, group: "{novare_policy: auto, used: 1, spare: 1}"})
    said = []
    with queue.service() as lock:
        step(settings, queue, lock, said.append)
        second = commit({**files, group: "{novare_policy: auto, used: 2, spare: 2}"}, first)
        step(settings, queue, lock, said.append)
    assert [run.paths for run in queue.history()] == [(group,)]
    assert said == [
        f"Planned {second[:12]}.",
        f"No run covers a change in {group}. No task, template or play on the group's hosts uses spare.",
    ]


def test_says_nothing_about_a_plan_that_was_not_saved(commit, settings, queue, monkeypatch):
    first = commit()
    said = []
    with queue.service() as lock:
        step(settings, queue, lock, said.append)
        commit({"ansible.cfg": "[defaults]"}, first)
        # As when a command changes the queue while the plan is being made
        monkeypatch.setattr(queue, "add_merge", lambda *args, **kwargs: False)
        assert step(settings, queue, lock, said.append) == (True, None)
    assert said == []


# A group's setting whose name YAML reads as a number
NUMBERED = {
    "inventory/hosts.yml": "app: {vars: {80: x}, hosts: {app-01.example.com: {ansible_connection: local}}}"
}


def test_a_setting_named_by_a_number_is_a_saved_problem(commit, settings, queue):
    first = commit()
    with queue.service() as lock:
        step(settings, queue, lock, str)
        commit({**CHANGE, **NUMBERED}, first)
        busy, trouble = step(settings, queue, lock, str)
    assert not busy and "a setting whose name YAML reads as `80`" in trouble
    assert queue.snapshot().problem.message == trouble


def test_a_merge_that_takes_such_a_setting_out_can_be_planned(commit, settings, queue):
    first = commit(NUMBERED)
    queue.set_first_commit(first, ["app-01.example.com"])  # As Novare did before it refused the name
    second = commit(CHANGE, first)
    with queue.service() as lock:
        assert step(settings, queue, lock, str) == (True, None)
    assert queue.snapshot().planned == second
    assert [run.status for run in queue.history()] == ["ready"]


@pytest.mark.parametrize(
    ("spare", "without"),
    [  # A group without hosts, and a host without a playbook
        ("{vars: {80: x}}", "{}"),
        ("{hosts: {idle-01.example.com: {80: x}}}", "{hosts: {idle-01.example.com: }}"),
    ],
)
def test_taking_such_a_setting_out_is_still_an_inventory_change(commit, settings, queue, spare, without):
    inventory = "app: {{hosts: {{app-01.example.com: {{ansible_connection: local}}}}}}\nspare: {}"
    role = "- debug: {msg: '{{ hostvars }}'}"
    first = commit({"inventory/hosts.yml": inventory.format(spare), "roles/app/tasks/main.yml": role})
    queue.set_first_commit(first, ["app-01.example.com"])
    # The role reads the inventory, so this change alone calls for the run
    commit({"inventory/hosts.yml": inventory.format(without)}, first)
    with queue.service() as lock:
        assert step(settings, queue, lock, str) == (True, None)
    assert [run.status for run in queue.history()] == ["ready"]


def test_holds_runs_while_the_newest_commit_cannot_be_planned(
    plan_change, commit, settings, queue, monkeypatch
):
    second = plan_change()
    monkeypatch.setattr(service, "run_playbook", lambda *args: pytest.fail("A held run started"))
    with queue.service() as lock:
        commit({"playbooks/app.yml": "[]"}, second)
        busy, trouble = step(settings, queue, lock, str)
        assert not busy and "playbooks/app.yml" in trouble
        # Going back to the planned commit ends the hold.
        git(settings.repo, "update-ref", "refs/heads/main", second)
        monkeypatch.setattr(service, "run_playbook", lambda *args: 0)
        assert step(settings, queue, lock, str) == (True, None)
        assert queue.history()[0].status == "done"


def test_a_failed_fetch_starts_nothing(plan_change, settings, queue, monkeypatch):
    plan_change()
    with queue.service() as lock:
        monkeypatch.setattr(service, "run_playbook", lambda *args: pytest.fail("A run started"))
        missing = settings.data / "none"
        busy, trouble = step(replace(settings, repo=str(missing)), queue, lock, str)
    reason = f"fatal: '{missing}' does not appear to be a git repository"
    assert not busy and trouble == f"Can't fetch the branch. {reason}"


def test_a_run_that_cannot_start_fails_and_an_interrupted_one_is_retried(
    plan_change, settings, queue, monkeypatch
):
    second = plan_change()

    def interrupt(*args):
        raise KeyboardInterrupt

    with queue.service() as lock:
        monkeypatch.setattr(service, "run_playbook", interrupt)
        with pytest.raises(KeyboardInterrupt):
            step(settings, queue, lock, str)

        def refuse(*args):
            raise NovareError("Can't check out the commit.")

        monkeypatch.setattr(service, "run_playbook", refuse)
        said = []
        assert step(settings, queue, lock, said.append) == (True, None)  # Recovered
        assert step(settings, queue, lock, said.append) == (True, None)
    assert said == [
        "Run #1 failed. Novare couldn't record how this run ended.",
        f"Run #2 started: playbooks/app.yml on app-01.example.com ({second[:12]})",
        "Run #2 failed. Can't check out the commit.",
    ]


def test_removes_output_older_than_the_limit(commit, settings, queue):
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
    assert cli.main(["serve", "--settings", str(config)]) == 0
    out = capsys.readouterr().out
    assert "paused" in out and "Can't fetch the branch." in out and out.endswith("Stopped.\n")
    assert signal.getsignal(signal.SIGTERM) == previous


def test_serve_reports_bad_settings(tmp_path, capsys):
    assert cli.main(["serve", "--settings", str(tmp_path / "missing.toml")]) == 2
    assert "Can't read the settings" in capsys.readouterr().err


def test_nothing_starts_until_the_newest_commit_is_planned(commit, settings, queue, monkeypatch):
    commit()
    monkeypatch.setattr(service, "check_merges", lambda *args: True)
    monkeypatch.setattr(queue, "start_next", lambda: pytest.fail("A run started"))
    with queue.service() as lock:
        assert step(settings, queue, lock, str) == (True, None)


def test_a_second_signal_cannot_cut_the_cleanup_short(tmp_path, monkeypatch):
    config = tmp_path / "settings.toml"
    config.write_text('repo = "none"\ndata = "data"')
    cleaned = []

    def serve(settings, say):
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            for again in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.raise_signal(again)
            cleaned.append(True)

    monkeypatch.setattr(cli, "serve", serve)
    previous = [signal.getsignal(each) for each in cli.STOP_SIGNALS]
    assert cli.main(["serve", "--settings", str(config)]) == 0
    assert cleaned == [True]
    assert [signal.getsignal(each) for each in cli.STOP_SIGNALS] == previous
