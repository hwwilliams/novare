"""What an installation relies on: the files in systemd/, and a queue that starts paused."""

import configparser
import os
import pwd
import subprocess
from pathlib import Path

from conftest import CHANGE

from novare import cli, service
from novare.queue import Queue
from novare.runner import STOP_AFTER
from novare.service import step
from novare.settings import load_settings

FILES = Path(__file__).parent.parent / "systemd"


def unit_of(name):
    unit = configparser.ConfigParser(interpolation=None)
    unit.optionxform = str  # Keep the case of the keys
    unit.read_string((FILES / name).read_text())
    return unit["Service"]


def test_the_example_settings_load():
    assert load_settings(FILES / "novare.toml").data.is_relative_to("/var/lib/novare")


def test_ssh_can_start_a_jump_host():
    assert "SHELL=/bin/sh" in unit_of("novare.service")["Environment"].split()  # Not the account's nologin


def test_systemd_leaves_novare_time_to_stop_ansible_and_record_it():
    serve = unit_of("novare.service")
    assert serve["KillMode"] == "mixed"  # Only Novare gets SIGTERM, so it can find all that Ansible started
    assert int(serve["TimeoutStopSec"]) >= STOP_AFTER + 30  # With room to record the stop afterwards


def test_systemd_does_not_restart_into_the_same_error(tmp_path):
    (tmp_path / "novare.toml").write_text("check_evry = 60\n")
    code = cli.main(["status", "--settings", str(tmp_path / "novare.toml")])
    for name in ("novare.service", "novare-web.service"):
        assert unit_of(name)["Restart"] == "on-failure"
        assert unit_of(name)["RestartPreventExitStatus"] == str(code)


def test_only_the_account_can_read_its_home():
    serve = unit_of("novare.service")
    assert (serve["StateDirectory"], serve["StateDirectoryMode"]) == ("novare", "0700")


def test_novarectl_runs_as_the_service_and_keeps_your_name(tmp_path):
    program, _, _, settings = unit_of("novare.service")["ExecStart"].split()
    assert unit_of("novare-web.service")["ExecStart"].split() == [program, "web", "--settings", settings]
    assert unit_of("novare.service")["User"] == unit_of("novare-web.service")["User"] == "novare"
    sudo = tmp_path / "sudo"
    sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')  # Shows what it was asked to run
    sudo.chmod(0o755)
    me = pwd.getpwuid(os.getuid()).pw_name
    for environment, name in (({}, me), ({"SUDO_USER": "alice"}, "alice")):  # The second is `sudo novarectl`
        asked = subprocess.run(
            ["sh", FILES / "novarectl", "check", "my repo"],
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **environment},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert asked == [
            *("-H", "-u", "novare", "env"),
            f"LOGNAME={name}",
            f"NOVARE_SETTINGS={settings}",
            *(program, "check", "my repo"),
        ]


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
