import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import ASK

from novare import cli
from novare.queue import Queue
from novare.service import step

HOST = "app-01.example.com"


@pytest.fixture
def novare(settings_file, capsys):
    """Run a queue command as the shell would, and return its exit code and output."""

    def run(command, *args):
        capsys.readouterr()
        code = cli.main([command, "--settings", str(settings_file), *map(str, args)])
        out = capsys.readouterr()
        return code, out.out + out.err

    return run


def test_the_settings_file_can_come_from_the_environment(queue, settings_file, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(settings_file.parent))
    monkeypatch.setenv("NOVARE_SETTINGS", "~/novare.toml")  # systemd leaves the `~` as it is
    assert cli.main(["pause"]) == 0 and queue.snapshot().paused
    other = settings_file.with_name("other.toml")
    assert cli.main(["resume", "--settings", str(other)]) == 2
    assert f"Can't read the settings file {other}: No such file" in capsys.readouterr().err
    assert queue.snapshot().paused


def test_a_settings_error_names_the_file_and_the_cause(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NOVARE_SETTINGS", "")  # An empty value counts as unset
    assert cli.main(["status"]) == 2
    path = tmp_path / "novare.toml"
    assert f"Can't read the settings file {path}: No such file" in capsys.readouterr().err
    path.write_text("repo =")
    assert cli.main(["status"]) == 2
    assert f"Can't read the settings file {path}: Invalid value (at " in capsys.readouterr().err
    path.write_text("repo = 'repo'")
    assert cli.main(["status"]) == 2
    assert f"{path}: The data setting is required." in capsys.readouterr().err


def test_a_missing_queue_is_not_created(tmp_path, capsys):
    path = tmp_path / "novare.toml"
    path.write_text("repo = 'repo'\ndata = 'data'\n")
    for command in ("status", "resume"):
        assert cli.main([command, "--settings", str(path)]) == 2
        assert "There's no queue" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()


def test_resume_then_pause(queue, plan_change, run_step, novare):
    queue.set_paused(True)
    second = plan_change()
    _, out = novare("status")
    assert "Paused" in out and f"#1 ready: playbooks/app.yml on {HOST} ({second[:12]})" in out
    code, out = novare("resume")
    assert code == 0 and not queue.snapshot().paused and "Not paused:" in out and "#1 ready" in out
    run_step()
    assert "Nothing is queued." in novare("status")[1]
    assert f"#1 done: playbooks/app.yml on {HOST}" in novare("history")[1]
    assert novare("log", 1) == (0, "one\ttab\n\\x1b[2Jtwo\n")
    assert novare("pause")[0] == 0 and queue.snapshot().paused


def test_approves_a_waiting_run(queue, plan_change, run_step, novare, monkeypatch):
    second = plan_change(ASK)
    _, out = novare("status")
    assert "#1 needs your approval" in out and queue.find_run(1).reasons[0] in out
    _, out = novare("show", 1)
    assert f"Commit: {second}" in out and "roles/app/tasks/main.yml" in out and "Policy: ask" in out
    assert run_step() == (False, None)
    monkeypatch.setattr("getpass.getuser", lambda: "operator")
    code, out = novare("approve", 1)
    assert code == 0 and out.startswith("Approved run #1.\nNot paused:") and "#1 ready" in out
    assert queue.find_run(1).approved_by == "operator"
    assert "Approved by operator" in novare("show", 1)[1]
    code, out = novare("approve", 1)
    assert code == 2 and "must be waiting" in out
    run_step()
    assert queue.snapshot().deployed == {HOST: second}


def test_prints_each_version_change_once(commit, settings, queue, novare):
    def files(postgres, redis, web):
        return {
            "roles/app/tasks/main.yml": (
                "- debug: {msg: '{{ postgres_version }} {{ redis_version }} {{ web_version }}'}"
            ),
            "inventory/group_vars/app.yml": (
                "novare_policy: auto\n"
                "novare_allow: {postgres_version: [database], web_version: [major version]}"
                f"\npostgres_version: '{postgres}'\nredis_version: '{redis}'\nweb_version: '{web}'"
            ),
        }

    first = commit(files("16.2", "6.2", "1.0"))
    with queue.service() as lock:
        step(settings, queue, lock, str)
        commit(files("17.0", "7.0", "2.0"), first)
        step(settings, queue, lock, str)
    # A reason that `novare_allow` lifts isn't why the run asks
    asked = (
        "postgres_version: 16.2 -> 17.0 (major version)",
        "redis_version: 6.2 -> 7.0 (database, major version)",
    )
    allowed = "web_version: 1.0 -> 2.0 (major version)"
    _, out = novare("status")
    assert f"\n  {asked[0]}\n  {asked[1]}\n" in out and "web_version" not in out
    assert out.count("postgres_version") == 1
    _, out = novare("show", 1)
    assert f"Why:\n  {asked[0]}\n  {asked[1]}\nVersions:\n  {allowed}\n" in out
    assert out.count("postgres_version") == 1


def test_retries_and_skips_a_failed_run(queue, plan_change, run_step, novare):
    plan_change()
    run_step(code=4)
    _, out = novare("status")
    assert "#1 failed" in out and "exited with code 4" in out
    code, out = novare("retry", 1)
    assert code == 0 and "queued again as run #2." in out and "#2 ready" in out
    queue.set_paused(True)
    assert "never started" in novare("log", 2)[1]
    run_id = queue.snapshot().opened[0].run.id
    code, out = novare("skip", run_id)
    assert code == 0 and "Skipped run #2" in out
    assert not queue.snapshot().opened


def test_says_what_holds_an_approved_run(settings, queue, commit, plan_change, novare):
    second = plan_change(ASK)
    commit({**ASK, "playbooks/app.yml": "[]"}, second)
    with queue.service() as lock:
        step(settings, queue, lock, str)
    assert "Nothing will deploy until" in novare("status")[1]
    queue.set_paused(True)
    out = novare("approve", 1)[1]  # Everything that holds the run, not only the first thing
    assert "Paused" in out and "Nothing will deploy until" in out


def test_lost_output_and_unknown_runs(settings, queue, plan_change, run_step, novare):
    plan_change()
    run_step()
    (settings.data / "logs" / "1.log").unlink()
    code, out = novare("log", 1)
    assert code == 2 and "30 days old" in out
    for command in ("show", "log", "approve", "retry", "skip"):
        code, out = novare(command, 9)
        assert code == 2 and "Run #9 doesn't exist." in out
    assert "must be zero or more" in novare("history", "--limit", -1)[1]
    assert queue.history(1)[0].status == "done"


def test_a_name_from_the_repo_cannot_add_lines(settings, queue, commit, plan_change, novare):
    forged = "roles/app/files/a\nApproved by someone"
    plan_change(ASK)
    last = queue.snapshot().planned
    commit({**ASK, forged: "x", "ansible.cfg": "[defaults]"}, last)
    with queue.service() as lock:
        step(settings, queue, lock, str)
    number = queue.snapshot().opened[0].run.id
    _, out = novare("show", number)
    assert "a\\nApproved by someone" in out and "\nApproved by someone" not in out
    assert "tied to no run:\n  ansible.cfg: Ansible settings can affect any run." in out


def test_status_shows_what_else_holds_a_failed_run(queue, plan_change, run_step, novare, monkeypatch):
    plan_change()
    run_step(code=4)
    assert "Held:" not in novare("status")[1]  # Its own failure doesn't hold it
    real = queue.snapshot()
    held = replace(real.opened[0], blocking_reason="Run #9 has an open failure.")
    monkeypatch.setattr(Queue, "snapshot", lambda self: replace(real, opened=(held,)))
    assert "Held: Run #9 has an open failure." in novare("status")[1]


def test_output_to_a_reader_that_has_left(settings_file, plan_change, run_step):
    plan_change()
    run_step()
    reader, writer = os.pipe()
    os.close(reader)
    done = subprocess.run(
        [Path(sys.executable).with_name("novare"), "log", "1"],
        cwd=settings_file.parent,  # Where `novare.toml` is found without `--settings`
        stdout=writer,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    os.close(writer)
    assert (done.returncode, done.stderr) == (0, b"")
