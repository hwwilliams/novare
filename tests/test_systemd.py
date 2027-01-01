"""The files in systemd/, which docs/systemd.md installs."""

import configparser
import os
import pwd
import subprocess
from pathlib import Path

from novare import cli
from novare.runner import STOP_AFTER
from novare.settings import load_settings

FILES = Path(__file__).parent.parent / "systemd"


def service(name):
    unit = configparser.ConfigParser(interpolation=None)
    unit.optionxform = str  # Keep the case of the keys
    unit.read_string((FILES / name).read_text())
    return unit["Service"]


def test_the_example_settings_load():
    assert load_settings(FILES / "novare.toml").data.is_relative_to("/var/lib/novare")


def test_ssh_can_start_a_jump_host():
    assert "SHELL=/bin/sh" in service("novare.service")["Environment"].split()  # Not the account's nologin


def test_systemd_leaves_novare_time_to_stop_ansible():
    serve = service("novare.service")
    assert serve["KillMode"] == "mixed"  # Only Novare gets SIGTERM, and it stops Ansible itself
    assert int(serve["TimeoutStopSec"]) >= STOP_AFTER + 30  # With room to clean up afterwards


def test_systemd_does_not_restart_into_the_same_error(tmp_path):
    (tmp_path / "novare.toml").write_text("check_evry = 60\n")
    code = cli.main(["status", "--settings", str(tmp_path / "novare.toml")])
    for name in ("novare.service", "novare-web.service"):
        assert service(name)["Restart"] == "on-failure"
        assert service(name)["RestartPreventExitStatus"] == str(code)


def test_only_the_account_can_read_its_home():
    serve = service("novare.service")
    assert (serve["StateDirectory"], serve["StateDirectoryMode"]) == ("novare", "0700")


def test_novarectl_runs_as_the_service_and_keeps_your_name(tmp_path):
    program, _, _, settings = service("novare.service")["ExecStart"].split()
    assert service("novare-web.service")["ExecStart"].split() == [program, "web", "--settings", settings]
    assert service("novare.service")["User"] == service("novare-web.service")["User"] == "novare"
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
