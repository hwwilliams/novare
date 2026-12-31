"""Runs `novare serve` as its own program and drives it with the commands, from a merge to a deploy.

Every host is made up and uses this computer as itself, so nothing connects to another machine.
"""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from conftest import git, put, start_history

from novare.queue import Queue, QueueError
from novare.runner import _descendants

NOVARE = Path(sys.executable).with_name("novare")
LIMIT = 60  # Seconds for each wait, with room for a slow machine
# One host for each case, in a group of its own
POLICIES = {"web": "auto", "db": "ask", "job": "auto"}


@pytest.fixture
def folder(request):
    """Holds everything the test makes. It's deleted afterwards, unless --keep names it."""
    if keep := request.config.getoption("keep"):
        keep.mkdir(parents=True)  # It must be new, so nothing of yours is mixed in or overwritten
        yield keep.resolve()
    else:
        with TemporaryDirectory(prefix="novare-test-") as temporary:
            yield Path(temporary)


def repo_files(folder, release):
    files = {
        # Ansible then reads this file instead of one that's set for the whole computer
        "ansible.cfg": "[defaults]\n",
        "inventory/hosts.yml": "".join(
            f"{group}: {{hosts: {{{group}-01.example.com: {{ansible_connection: local}}}}}}\n"
            for group in POLICIES
        ),
        "inventory/group_vars/all.yml": f"app_folder: {json.dumps(str(folder))}\n"
        "ansible_python_interpreter: '{{ ansible_playbook_python }}'\n",  # The Python that runs Ansible
        "roles/app/tasks/main.yml": """
            - name: Fail on the job host until someone repairs it
              ansible.builtin.command: {argv: [test, -e, "{{ app_folder }}/repaired"]}
              changed_when: false
              when: inventory_hostname.startswith("job")
            - name: Record the release this host got
              ansible.builtin.copy:
                content: "{{ app_release }}"
                dest: "{{ app_folder }}/deployed/{{ inventory_hostname }}"
            """,
    }
    for group, policy in POLICIES.items():
        files[f"inventory/group_vars/{group}.yml"] = f"{{novare_policy: {policy}, app_release: {release}}}\n"
        files[f"playbooks/{group}.yml"] = f"- {{hosts: {group}, gather_facts: false, roles: [app]}}\n"
    return files


@contextlib.contextmanager
def serving(folder, env):
    """`novare serve` as a program of its own, stopped however the test ends."""
    output = folder / "serve.log"
    with output.open("w") as log:
        service = subprocess.Popen(
            [NOVARE, "serve"],
            cwd=folder,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        yield service
    finally:
        service.terminate()  # Only this process. It stops its own playbook before it exits.
        try:
            service.wait(LIMIT)
        except subprocess.TimeoutExpired:
            # Ansible runs in a session of its own, so killing only the service would leave it running
            for pid in _descendants(service.pid):  # The service and what it started
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            service.wait()
            raise
        finally:
            print(output.read_text())  # pytest shows this when the test fails


def test_deploys_from_a_merge_to_a_finished_run(folder):
    # Only your PATH comes along, so no settings from your shell or home folder reach Novare or Ansible
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(folder / "home"),
        "TMPDIR": str(folder / "tmp"),
        "LC_ALL": "C.UTF-8",
        # Ansible finds this folder from your user's name, not from HOME, so it has to be named
        "ANSIBLE_REMOTE_TEMP": str(folder / "remote"),
    }
    for name in ("home", "tmp", "deployed", "repo"):
        (folder / name).mkdir()
    put(folder / "repo", repo_files(folder, 1))
    save = start_history(folder / "repo")
    first = save()
    # 10 seconds is the shortest time between checks
    put(folder, {"novare.toml": "repo = 'repo'\ndata = 'data'\ncheck_every = 10\n"})

    def novare(*args):
        done = subprocess.run(
            [NOVARE, *args], cwd=folder, env=env, capture_output=True, text=True, timeout=LIMIT
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    def runs():
        """The number and state of each playbook's newest run."""
        found = re.findall(r"#(\d+) (\w+): playbooks/(\w+)\.yml", novare("history"))
        # The newest comes first, so read from the end and let it win
        return {book: (int(number), state) for number, state, book in reversed(found)}

    def states():
        return {book: state for book, (_, state) in runs().items()}

    def deployed():
        return {path.name.split("-")[0]: path.read_text() for path in (folder / "deployed").iterdir()}

    def wait_until(check, what):
        deadline = time.monotonic() + LIMIT
        while not check():
            assert service.poll() is None, f"novare serve stopped before {what}."
            assert time.monotonic() < deadline, f"Waited {LIMIT} seconds for {what}."
            time.sleep(0.2)

    def first_commit_counted():
        # No command says this, so read the queue. A commit made sooner would count as deployed.
        with contextlib.suppress(QueueError):  # The queue may not be there yet
            return Queue(folder / "data" / "queue.db", create=False).snapshot().planned == first

    with serving(folder, env) as service:
        wait_until(first_commit_counted, "the first commit to be counted as deployed")
        assert novare("status").startswith("Paused:")
        assert novare("resume").startswith("Not paused:")

        put(folder / "repo", repo_files(folder, 2))
        save(first)
        ended = {("web", "done"), ("job", "failed")}
        wait_until(lambda: ended <= states().items(), "the web run to finish and the job run to fail")
        number, state = runs()["db"]
        assert state == "waiting"
        assert f"#{number} needs your approval" in novare("status")
        assert deployed() == {"web": "2"}

        (folder / "repaired").touch()
        novare("approve", str(number))
        novare("retry", str(runs()["job"][0]))
        wait_until(lambda: set(states().values()) == {"done"}, "the approved and retried runs to finish")
        assert deployed() == {"web": "2", "db": "2", "job": "2"}
        assert "Nothing is queued." in novare("status")
        assert (folder / "remote").is_dir()  # Ansible's temporary files stayed in the folder

    assert service.returncode == 0
    assert (folder / "serve.log").read_text().endswith("Stopped.\n")
    # Each playbook holds the service's lock, so getting it shows that none is left running
    with Queue(folder / "data" / "queue.db", create=False).service():
        pass


def test_making_a_repo_leaves_the_one_your_shell_names_alone(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-b", "main")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    put(tmp_path / "new", {"file": "text"})
    start_history(tmp_path / "new")()
    monkeypatch.undo()
    assert git(other, "for-each-ref") == "" and git(other, "ls-files") == ""
