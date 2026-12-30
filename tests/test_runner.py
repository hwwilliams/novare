import os
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import git

from novare import NovareError, runner
from novare.plan import Run
from novare.queue import PlannedRun, Queue
from novare.runner import run_playbook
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
            queue.add_merge(commit, [PlannedRun(Run("playbooks/app.yml", hosts, (), ()), commit, ())])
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
    assert not list((tmp_path / "data").glob("novare-run-*"))
    assert (tmp_path / "data" / "logs").stat().st_mode & 0o777 == 0o700


def test_the_log_says_why_the_checkout_failed(deploy, monkeypatch, tmp_path):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No such file or directory: 'git'")

    monkeypatch.setattr(runner, "run_git", missing)
    with pytest.raises(FileNotFoundError):
        deploy()
    assert "No such file or directory: 'git'" in (tmp_path / "data" / "logs" / "1.log").read_text()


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
    with pytest.raises(NovareError, match="time limit"):
        deploy(time_limit_minutes=1)
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
    assert "time limit" in (tmp_path / "data" / "logs" / "1.log").read_text()


@pytest.fixture
def galaxy(monkeypatch):
    """Stand in for ansible-galaxy. It installs a role and records the environment it was given."""
    installs = []
    run_ansible = runner._ansible

    def ansible(args, env, **rest):
        if args[0] != "galaxy":
            return run_ansible(args, env=env, **rest)
        # Naming a type or a folder here would make Galaxy skip the other type.
        assert args == ["galaxy", "install", "-r", "requirements.yml"]
        installs.append(env)
        tasks = Path(env["ANSIBLE_ROLES_PATH"]) / "greet" / "tasks"
        tasks.mkdir(parents=True)
        (tasks / "main.yml").write_text("- debug: {msg: installed copy}")
        return 0

    monkeypatch.setattr(runner, "_ansible", ansible)
    return installs


REQUIREMENTS = "roles: [{name: greet}]\ncollections: [{name: example.stuff}]\n"
USES_ROLE = "- hosts: app\n  gather_facts: false\n  roles: [greet]\n"


def test_installs_requirements_once_for_each_version(deploy, galaxy, tmp_path):
    data = tmp_path / "data"
    older = data / "novare-requirements" / "older"
    older.mkdir(parents=True)
    (data / "requirements" / "mine").mkdir(parents=True)
    code, log = deploy({"requirements.yml": REQUIREMENTS, "playbooks/app.yml": USES_ROLE})
    assert code == 0, log
    assert "installed copy" in log
    # The install sees only its own folder, so nothing elsewhere counts as installed.
    assert Path(galaxy[0]["ANSIBLE_COLLECTIONS_PATH"]).parent.parent == data / "novare-requirements"
    assert not older.exists() and (data / "requirements" / "mine").exists()
    folder = tmp_path / "repo-copy"
    folder.mkdir()
    (folder / "requirements.yml").write_text(REQUIREMENTS)
    runner._install(Settings("unused", data), folder, {}, runner._ansible)
    assert len(galaxy) == 1


@pytest.mark.parametrize(
    ("requirements", "installs"),
    [
        ("# none yet\n", 0),
        ("[]", 0),
        ("roles: []", 0),
        ("[example.role]", 1),
        ("collections: [example.stuff]", 1),
    ],
)
def test_installs_only_when_something_is_listed(deploy, galaxy, requirements, installs, tmp_path):
    code, log = deploy({"requirements.yml": requirements})
    assert code == 0, log
    assert len(galaxy) == installs
    # With nothing listed, the run isn't pointed at an installed set.
    assert (tmp_path / "data" / "novare-requirements").exists() == bool(installs)


def test_a_failed_install_stops_the_run(deploy, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_ansible", lambda *args, **options: 1)
    with pytest.raises(NovareError, match="Can't install"):
        deploy({"requirements.yml": REQUIREMENTS})
    assert list((tmp_path / "data" / "novare-requirements").iterdir()) == []


def test_the_repos_own_role_wins_over_an_installed_one(deploy, galaxy):
    code, log = deploy(
        {
            "requirements.yml": REQUIREMENTS,
            "roles/greet/tasks/main.yml": "- debug: {msg: repo copy}",
            "playbooks/app.yml": USES_ROLE,
        }
    )
    assert code == 0, log
    assert "repo copy" in log and "installed copy" not in log


def test_repo_settings_cannot_leave_the_run_without_hosts(deploy):
    code, log = deploy({"ansible.cfg": "[inventory]\nenable_plugins = ini\n"})
    assert code == 0, log
    assert f"ran on {FIRST}" in log


def test_a_data_folder_with_spaces_and_commas(deploy, tmp_path):
    (tmp_path / "data").rename(tmp_path / "moved")
    data = tmp_path / "my data, here"
    data.mkdir()
    (tmp_path / "data").symlink_to(data)
    code, log = deploy(data=data)
    assert code == 0, log
    assert f"ran on {FIRST}" in log


def test_leftovers_that_cannot_be_deleted_do_not_fail_runs(deploy, tmp_path):
    stuck = tmp_path / "data" / "novare-run-old" / "stuck"
    stuck.mkdir(parents=True)
    (stuck / "file").touch()
    stuck.chmod(0o500)
    try:
        code, log = deploy()
        assert code == 0, log
    finally:
        stuck.chmod(0o700)


def test_the_time_limit_stops_a_task_that_ignores_sigterm(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "STOP_AFTER", 1)
    pid = tmp_path / "pid"
    (tmp_path / "hang.yml").write_text(
        "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
        f"    - shell: \"trap '' TERM; echo $$ > {pid}; sleep 60; true\"\n"
    )
    env = dict(runner.USER_ENVIRONMENT)
    with (
        (tmp_path / "log").open("w") as log,
        (tmp_path / "lock").open("w") as lock,
        pytest.raises(NovareError, match="time limit"),
    ):
        deadline = runner.time.monotonic() + 8
        runner._ansible(["playbook", "hang.yml"], tmp_path, env, log, deadline, lock.fileno())
    state = Path(f"/proc/{int(pid.read_text())}/stat")
    for _ in range(50):
        if not state.exists() or state.read_text().rsplit(")", 1)[1].split()[0] == "Z":
            return
        runner.time.sleep(0.1)
    pytest.fail("The task is still running")
