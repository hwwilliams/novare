import os
import sys
from dataclasses import replace

import pytest
from conftest import git

from novare import runner
from novare.plan import Run
from novare.queue import PlannedRun, Queue
from novare.runner import RunError, run_playbook
from novare.settings import Settings

FIRST, SECOND = "app-01.example.com", "app-02.example.com"
HOSTS = f"""
app:
  hosts:
    {FIRST}: {{ansible_connection: local}}
    {SECOND}: {{ansible_connection: local}}
"""
PLAYBOOK = """
- hosts: app
  gather_facts: false
  tasks:
    - debug: {msg: "ran on {{ inventory_hostname }} {{ greeting }}"}
"""


@pytest.fixture
def deploy(tmp_path, history):
    """Commit a repo to Novare's clone and return a function that runs its playbook."""
    root, save = history
    data = tmp_path / "data"
    data.mkdir()

    def start(files=None, hosts=(FIRST,), **changes):
        content = {
            "inventory/hosts.yml": HOSTS,
            "inventory/group_vars/app.yml": "greeting: hello",
            "playbooks/app.yml": PLAYBOOK,
            **(files or {}),
        }
        for name, text in content.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        commit = save()
        git(tmp_path, "clone", "--bare", str(root / ".git"), str(data / "repo.git"))
        queue = Queue(data / "queue.db")
        queue.set_paused(False)
        with queue.service() as lock:
            queue.add_merge(commit, [PlannedRun(Run("playbooks/app.yml", hosts, "auto", (), ()), commit, ())])
            run = queue.start_next()
            settings = replace(Settings(str(root), data), **changes)
            code = run_playbook(settings, run, lock)
        return code, (data / "logs" / run.log_file).read_text()

    return start


def test_runs_the_commit_on_only_its_hosts(deploy, tmp_path):
    code, log = deploy()
    assert code == 0, log
    assert f"ran on {FIRST} hello" in log
    assert SECOND not in log
    assert not (tmp_path / "data" / "checkout").exists()
    assert (tmp_path / "data" / "logs" / "1.log").stat().st_mode & 0o777 == 0o600


def test_reports_a_failed_playbook(deploy):
    code, log = deploy({"playbooks/app.yml": "- hosts: app\n  gather_facts: false\n  tasks: [{fail: }]\n"})
    assert code == 2, log


def test_uses_the_repo_settings_and_the_users_environment(deploy, monkeypatch):
    monkeypatch.setitem(runner.USER_ENVIRONMENT, "GREETING", "from the service")
    code, log = deploy(
        {
            "ansible.cfg": "[defaults]\ndisplay_skipped_hosts = False\n",
            "playbooks/app.yml": "- hosts: app\n  gather_facts: false\n  roles: [greet]\n",
            "roles/greet/tasks/main.yml": "- debug: {msg: \"{{ lookup('env', 'GREETING') }}\"}\n"
            "- {name: left out, debug: , when: false}\n",
        }
    )
    assert code == 0, log
    assert "from the service" in log
    assert "skipping" not in log


def test_stops_a_run_at_its_time_limit(deploy, monkeypatch, tmp_path):
    marker = tmp_path / "pid"
    stand_in = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    popen = runner.subprocess.Popen

    def sleeper(command, **kwargs):
        if command[0] == sys.executable:
            command = [sys.executable, "-c", stand_in]
        return popen(command, **kwargs)

    monkeypatch.setattr(runner.subprocess, "Popen", sleeper)
    monkeypatch.setattr(runner.time, "monotonic", iter([0, 58]).__next__)
    with pytest.raises(RunError, match="time limit"):
        deploy(time_limit_minutes=1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
    assert "time limit" in (tmp_path / "data" / "logs" / "1.log").read_text()


def test_installs_requirements_once_for_each_version(deploy, monkeypatch, tmp_path):
    installs = []
    run_ansible = runner._ansible

    def ansible(args, *rest):
        if args[0] == "galaxy":
            installs.append(args[1])
            return 0
        return run_ansible(args, *rest)

    monkeypatch.setattr(runner, "_ansible", ansible)
    code, log = deploy({"requirements.yml": "roles: []"})
    assert code == 0, log
    assert installs == ["role", "collection"]
    data = tmp_path / "data"
    settings = Settings("unused", data)
    with (tmp_path / "log").open("w") as output:
        folder = tmp_path / "repo-copy"
        folder.mkdir()
        (folder / "requirements.yml").write_text("roles: []")
        runner._install(settings, folder, {}, output, 0, 0)
    assert installs == ["role", "collection"]
    assert [path.name for path in (data / "requirements").iterdir() if path.name.startswith("novare-")] == []


def test_a_failed_install_stops_the_run(deploy, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_ansible", lambda *args: 1)
    with pytest.raises(RunError, match="roles"):
        deploy({"requirements.yml": "roles: []"})
    assert list((tmp_path / "data" / "requirements").iterdir()) == []


def test_the_older_requirements_form_installs_only_roles(deploy, monkeypatch):
    installs = []
    run_ansible = runner._ansible

    def ansible(args, *rest):
        if args[0] == "galaxy":
            installs.append(args[1])
            return 0
        return run_ansible(args, *rest)

    monkeypatch.setattr(runner, "_ansible", ansible)
    code, log = deploy({"requirements.yml": "[]"})
    assert code == 0, log
    assert installs == ["role"]
