import os
import subprocess
import textwrap
from pathlib import Path

import pytest

from novare import service
from novare.queue import Queue
from novare.settings import Settings

FILES = {
    "requirements.yml": """
        roles:
          - {name: example.docker, version: 1.0.0}
          - src: https://git.example.com/firewall.git
        """,
    "inventory/hosts.yml": """
        docker_hosts: {children: {wiki: }}
        wiki: {hosts: {wiki-01.example.com: , wiki-02.example.com: }}
        dns: {hosts: {dns-01.example.com: }}
        """,
    "inventory/group_vars/wiki/vault.yml": "$ANSIBLE_VAULT;1.1;AES256\n6162",
    "roles/base/tasks/main.yml": "[]",
    "roles/wiki/tasks/main.yml": "[]",
    "playbooks/wiki.yml": """
        - name: Wiki
          hosts: wiki
          become: true
          pre_tasks:
            - ansible.builtin.import_role: {name: base, tasks_from: before}
          roles: [example.docker, firewall, {role: wiki, tags: app}]
        """,
    "playbooks/dns.yml": """
        - {name: DNS, hosts: "dns:!wiki", serial: 1, roles: [base]}
        """,
}


def pytest_addoption(parser):
    parser.addoption(
        "--keep",
        type=Path,
        metavar="DIR",
        help="build the end-to-end test in this new folder, and leave it there",
    )


def put(root, files):
    """Write files in a folder. A file that's None is left out, and deleted if it's there."""
    for name, text in files.items():
        path = root / name
        if text is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(textwrap.dedent(text))


@pytest.fixture
def write_repo(tmp_path):
    """Writes a repo that follows the layout, with some files changed. A file that's None is left out."""

    def write(changes=None):
        put(tmp_path, {**FILES, **(changes or {})})
        return tmp_path

    return write


def git(root, *args, stdin=None):
    # A Git hook sets variables such as GIT_DIR, which would point these commands at the hook's repo
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(root), *args],
        env=env,
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def start_history(root):
    """Make a folder a Git repo, and return a function that commits its files."""
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Example")
    git(root, "config", "user.email", "dev@example.com")

    def save(parent=None):
        git(root, "add", "--all")
        tree = git(root, "write-tree")
        commit = git(
            root, "commit-tree", tree, "-m", "Save files", *([] if parent is None else ["-p", parent])
        )
        git(root, "update-ref", "HEAD", commit)
        return commit

    return save


@pytest.fixture
def history(tmp_path):
    return tmp_path, start_history(tmp_path)


@pytest.fixture
def settings(history):
    """Settings that watch the repo `history` saves to."""
    root, _ = history
    data = root / ".git" / "novare"
    data.mkdir()
    return Settings(str(root), data)


@pytest.fixture(autouse=True)
def no_settings_variable(monkeypatch):
    """The developer's own NOVARE_SETTINGS mustn't point a test at their queue."""
    monkeypatch.delenv("NOVARE_SETTINGS", raising=False)


@pytest.fixture
def settings_file(settings):
    """A `novare.toml` for `settings`."""
    path = settings.data.parent / "novare.toml"
    path.write_text(f"repo = '{settings.repo}'\ndata = '{settings.data}'\n")
    return path


@pytest.fixture
def queue(settings):
    """A queue that isn't paused."""
    queue = Queue(settings.queue_file)
    queue.set_paused(False)
    return queue


# Changes to the repo that `commit` saves
CHANGE = {"roles/app/tasks/main.yml": "- debug: {msg: second}"}
ASK = {"inventory/group_vars/app.yml": "novare_policy: ask"}


@pytest.fixture
def commit(history):
    """Save a repo with one host, with some files changed, and return the commit."""
    root, save = history
    files = {
        "inventory/hosts.yml": "app: {hosts: {app-01.example.com: {ansible_connection: local}}}",
        "inventory/group_vars/app.yml": "novare_policy: auto",
        "playbooks/app.yml": "- hosts: app\n  gather_facts: false\n  roles: [app]\n",
        "roles/app/tasks/main.yml": "- debug: {msg: first}",
    }

    def commit(changes=None, parent=None):
        put(root, {**files, **(changes or {})})
        return save(parent)

    return commit


@pytest.fixture
def plan_change(commit, settings, queue):
    """Plan a first commit and then a change to it, without starting anything."""

    def plan(files=None):
        files = files or {}
        first = commit(files)
        with queue.service() as lock:
            service.step(settings, queue, lock, str)
            second = commit({**files, **CHANGE}, first)
            service.step(settings, queue, lock, str)
        return second

    return plan


@pytest.fixture
def run_step(settings, queue, monkeypatch):
    """Do one step of the service, with a stand-in for the playbook."""

    def run(code=0):
        def playbook(settings, run, lock):
            settings.logs.mkdir(exist_ok=True)
            # The tab and the escape code are for the test of `novare log`.
            (settings.logs / run.log_file).write_text("one\ttab\n\x1b[2Jtwo\n")
            return code

        monkeypatch.setattr(service, "run_playbook", playbook)
        with queue.service() as lock:
            return service.step(settings, queue, lock, str)

    return run
