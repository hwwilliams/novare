import contextlib
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from ansible.parsing.vault import VaultLib, VaultSecret
from conftest import git, put

from novare import NovareError, runner
from novare.plan import Run
from novare.queue import PlannedRun, Queue
from novare.runner import run_playbook
from novare.settings import Settings

DATA = "my data, here"  # Ansible splits some paths at spaces and commas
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
    data = tmp_path / DATA
    data.mkdir()

    def start(files=None, hosts=(FIRST,), **changes):
        content = {
            "inventory/hosts.yml": HOSTS,
            "inventory/group_vars/app.yml": "greeting: hello",
            "playbooks/app.yml": PLAYBOOK,
            **(files or {}),
        }
        put(root, content)
        commit = save()
        git(tmp_path, "clone", "--bare", str(root / ".git"), str(data / "repo.git"))
        queue = Queue(data / "queue.db")
        queue.set_paused(False)
        with queue.service() as lock:
            queue.add_merge(commit, [PlannedRun(Run("playbooks/app.yml", hosts, ()), commit, ())])
            run = queue.start_next()
            settings = replace(Settings(str(root), data), **changes)
            code = run_playbook(settings, run, lock)
        return code, (data / "logs" / run.log_file).read_text()

    return start


def test_runs_the_commit_on_only_its_hosts(deploy, monkeypatch, tmp_path):
    monkeypatch.setattr(runner.time, "monotonic", iter([0, 30]).__next__)  # 30 seconds go by
    code, log = deploy(time_limit_minutes=10)
    assert code == 0, log
    assert f"ran on {FIRST} hello" in log
    assert SECOND not in log
    assert not list((tmp_path / DATA).glob("novare-run-*"))
    assert (tmp_path / DATA / "logs").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("hosts", [("!app",), (FIRST, "&app")])
def test_a_run_for_a_host_name_read_as_a_pattern_reaches_no_host(deploy, tmp_path, hosts):
    inventory = f'{HOSTS}    "{hosts[-1]}": {{ansible_connection: local}}\n'
    with pytest.raises(NovareError, match="could reach other hosts"):
        deploy({"inventory/hosts.yml": inventory}, hosts=hosts)
    assert "ran on" not in (tmp_path / DATA / "logs" / "1.log").read_text()


def test_the_log_says_why_the_checkout_failed(deploy, monkeypatch, tmp_path):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No such file or directory: 'git'")

    monkeypatch.setattr(runner, "run_git", missing)
    with pytest.raises(FileNotFoundError):
        deploy()
    assert "No such file or directory: 'git'" in (tmp_path / DATA / "logs" / "1.log").read_text()


def test_reports_a_failed_playbook(deploy):
    code, log = deploy({"playbooks/app.yml": "- hosts: app\n  gather_facts: false\n  tasks: [{fail: }]\n"})
    assert code == 2, log


def test_uses_the_repo_settings_and_the_users_environment(deploy, monkeypatch):
    monkeypatch.setitem(runner.USER_ENVIRONMENT, "GREETING", "from the service")
    # These would decide by themselves whether Python reads the repo's yaml.py
    for name in ("PYTHONPATH", "PYTHONSAFEPATH"):
        monkeypatch.delitem(runner.USER_ENVIRONMENT, name, raising=False)
    code, log = deploy(
        {
            # Novare overrides the second setting, which would leave the run without hosts
            "ansible.cfg": "[defaults]\ndisplay_skipped_hosts = False\n[inventory]\nenable_plugins = ini\n",
            "playbooks/app.yml": "- hosts: app\n  gather_facts: false\n  roles: [greet]\n",
            # Ansible starts in the repo, whose files mustn't stand in for Python's modules
            "yaml.py": "raise ImportError('Ansible read a module from the repo')",
            "roles/greet/tasks/main.yml": "- debug: {msg: \"{{ lookup('env', 'GREETING') }}\"}\n"
            "- {name: left out, debug: , when: false}\n",
        }
    )
    assert code == 0, log
    assert "from the service" in log
    assert "skipping" not in log


@pytest.fixture
def galaxy(monkeypatch):
    """Stand in for ansible-galaxy. It installs a role and a collection, and records its environment."""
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
        collection = Path(env["ANSIBLE_COLLECTIONS_PATH"]) / "ansible_collections/example/stuff"
        put(collection, {"roles/hello/tasks/main.yml": "- debug: {msg: from the collection}"})
        return 0

    monkeypatch.setattr(runner, "_ansible", ansible)
    return installs


REQUIREMENTS = "roles: [{name: greet}]\ncollections: [{name: example.stuff}]\n"
USES_ROLE = "- hosts: app\n  gather_facts: false\n  roles: [greet]\n"


def test_installs_requirements_once_for_each_version(deploy, galaxy, tmp_path):
    data = tmp_path / DATA
    older = data / "novare-requirements" / "older"
    older.mkdir(parents=True)
    (data / "requirements" / "mine").mkdir(parents=True)
    uses_both = USES_ROLE.replace("[greet]", "[greet, example.stuff.hello]")
    code, log = deploy({"requirements.yml": REQUIREMENTS, "playbooks/app.yml": uses_both})
    assert code == 0, log
    assert "installed copy" in log and "from the collection" in log
    # The install sees only its own folder, so nothing elsewhere counts as installed.
    assert Path(galaxy[0]["ANSIBLE_COLLECTIONS_PATH"]).parent.parent == data / "novare-requirements"
    assert not older.exists() and (data / "requirements" / "mine").exists()
    folder = tmp_path / "repo-copy"
    folder.mkdir()
    (folder / "requirements.yml").write_text(REQUIREMENTS)
    again = runner._install(Settings("unused", data), folder, {}, runner._ansible)
    assert len(galaxy) == 1
    assert (again / "roles" / "greet").is_dir()
    (folder / "requirements.yml").write_text(REQUIREMENTS + "# changed\n")
    assert runner._install(Settings("unused", data), folder, {}, runner._ansible) != again
    assert len(galaxy) == 2


@pytest.mark.parametrize(
    ("requirements", "installs"),
    [("# none yet\n", 0), ("[example.role]", 1), ("collections: [example.stuff]", 1)],
)
def test_installs_only_when_something_is_listed(deploy, galaxy, requirements, installs, tmp_path):
    code, log = deploy({"requirements.yml": requirements})
    assert code == 0, log
    assert len(galaxy) == installs
    # With nothing listed, the run isn't pointed at an installed set.
    assert (tmp_path / DATA / "novare-requirements").exists() == bool(installs)


def test_a_failed_install_stops_the_run(deploy, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_ansible", lambda *args, **options: 1)
    with pytest.raises(NovareError, match="Can't install"):
        deploy({"requirements.yml": REQUIREMENTS})
    assert list((tmp_path / DATA / "novare-requirements").iterdir()) == []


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


def test_leftovers_are_deleted_and_ones_that_cannot_be_do_not_fail_runs(deploy, tmp_path):
    crashed = tmp_path / DATA / "novare-run-crashed"
    crashed.mkdir()
    stuck = tmp_path / DATA / "novare-run-old" / "stuck"
    stuck.mkdir(parents=True)
    (stuck / "file").touch()
    stuck.chmod(0o500)
    try:
        code, log = deploy()
        assert code == 0, log
        assert not crashed.exists()
    finally:
        stuck.chmod(0o700)


def test_passes_the_vault_password_file(deploy, tmp_path):
    password = tmp_path / "password"
    password.write_text("example password\n")
    vault = VaultLib([("default", VaultSecret(b"example password"))])
    secret = vault.encrypt(b"greeting: from the vault").decode()
    code, log = deploy({"inventory/group_vars/app.yml": secret}, vault_password_file=password)
    assert code == 0, log  # The playbook uses the value, which Ansible keeps out of its output
    assert f"ran on {FIRST}" in log


@pytest.mark.parametrize(
    ("arrives", "error"),
    [(subprocess.TimeoutExpired("ansible", 60), NovareError), (KeyboardInterrupt(), KeyboardInterrupt)],
    ids=["time limit", "service stopped"],
)
def test_the_playbook_is_asked_to_stop_and_given_time_to(deploy, monkeypatch, tmp_path, arrives, error):
    ready = tmp_path / "ready"
    # Stands in for a playbook that needs a moment to stop, and says by its code that it had one
    script = f"trap 'sleep 0.2; exit 7' TERM; touch '{ready}'; sleep 5 & wait"
    popen, started = runner.subprocess.Popen, []

    def start(command, **options):
        if command[0] != sys.executable:
            return popen(command, **options)
        process = popen(["sh", "-c", script], **options)
        started.append(process)
        wait = process.wait

        def cut_short(timeout=None):
            process.wait = wait  # Only the first wait is cut short
            for _ in range(600):
                if ready.exists() or process.poll() is not None:
                    break
                runner.time.sleep(0.01)
            raise arrives

        process.wait = cut_short
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", start)
    with pytest.raises(error):
        deploy()
    assert started[0].returncode == 7  # It was stopped, and not killed before it could finish


def test_the_time_limit_stops_a_task_that_ignores_sigterm(deploy, monkeypatch, tmp_path):
    pid = tmp_path / "pid"
    task = f"trap '' TERM; echo $$ > {pid}.new; mv {pid}.new {pid}; exec sleep 30"
    playbook = f'- hosts: app\n  gather_facts: false\n  tasks: [{{shell: "{task}"}}]\n'
    popen = runner.subprocess.Popen

    def start_the_task(command, **options):
        process = popen(command, **options)
        if command[0] == sys.executable:  # The time limit starts to count once the task runs
            for _ in range(600):  # The clock is a stand-in here, so count the waits
                if process.poll() is not None or pid.exists():
                    break
                runner.time.sleep(0.05)
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", start_the_task)
    monkeypatch.setattr(runner.time, "monotonic", iter([0, 60]).__next__)
    monkeypatch.setattr(runner, "STOP_AFTER", 1)
    with pytest.raises(NovareError, match="time limit"):
        deploy({"playbooks/app.yml": playbook}, time_limit_minutes=1)
    assert "time limit" in (tmp_path / DATA / "logs" / "1.log").read_text()
    stat = Path(f"/proc/{int(pid.read_text())}/stat")
    with contextlib.suppress(FileNotFoundError, ProcessLookupError):  # The task is gone
        for _ in range(50):
            if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return
            runner.time.sleep(0.1)
        pytest.fail("The task is still running")
