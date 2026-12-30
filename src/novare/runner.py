"""Runs a queued playbook from a checkout of its commit."""

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import IO

from novare import USER_ENVIRONMENT
from novare.merges import MergeError, _git
from novare.queue import QueuedRun
from novare.repo import CannotRead, Repo
from novare.settings import Settings

STOP_AFTER = 10
# The names of what Novare makes in the data folder, so it never deletes anything else there
WORK = "novare-run-"
REQUIREMENTS = "novare-requirements"


class RunError(Exception):
    """The playbook couldn't be run, or didn't end in time."""


def run_playbook(settings: Settings, run: QueuedRun, lock: int) -> int:
    """Run the playbook on the run's hosts and return its exit code.

    The playbook and anything it starts inherit the service lock, so a second service can't
    start while one of them is still running.
    """
    logs = settings.data / "logs"
    logs.mkdir(mode=0o700, exist_ok=True)
    deadline = time.monotonic() + settings.time_limit_minutes * 60
    descriptor = os.open(logs / run.log_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(descriptor, "w") as log:
        # A folder of its own for each run, so leftovers that can't be deleted never block the next one.
        for old in settings.data.glob(f"{WORK}*"):
            shutil.rmtree(old, ignore_errors=True)
        work = Path(mkdtemp(prefix=WORK, dir=settings.data)).absolute()
        folder = work / "repo"
        try:
            _checkout(settings.data / "repo.git", run.commit, folder)
            env = _environment(settings, folder, log, deadline, lock)
            (work / "limit").write_text("".join(f"{host}\n" for host in run.hosts))
            # Ansible splits this value at spaces, commas and colons, so the path stays relative.
            command = ["playbook", "-i", "inventory", "--limit", "@../limit"]
            if settings.vault_password_file is not None:
                command += ["--vault-password-file", str(settings.vault_password_file.absolute())]
            return _ansible([*command, "--", run.playbook], folder, env, log, deadline, lock)
        except RunError as err:
            log.write(f"novare: {err}\n")
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _checkout(root: Path, commit: str, folder: Path) -> None:
    """Every file of the commit, with its links and modes, without the history."""
    folder.mkdir(mode=0o700)
    with TemporaryDirectory(prefix="novare-", dir=folder.parent) as scratch:
        env = {
            "GIT_INDEX_FILE": str(Path(scratch).absolute() / "index"),
            # checkout-index needs a work tree, even from a bare clone
            "GIT_WORK_TREE": str(folder.absolute()),
        }
        for command in (["read-tree", commit], ["checkout-index", "--all"]):
            try:
                _git(root, *command, env=env, error="Can't check out the commit.")
            except MergeError as err:
                raise RunError(str(err)) from None


def _environment(
    settings: Settings, folder: Path, log: IO[str], deadline: float, lock: int
) -> dict[str, str]:
    """The service's own environment, pointed at the repo's settings and its requirements."""
    env = dict(USER_ENVIRONMENT)
    env |= {"ANSIBLE_RETRY_FILES_ENABLED": "0", "ANSIBLE_NOCOLOR": "1", "PYTHONUNBUFFERED": "1"}
    # Read the inventory as planning did. A run that finds no hosts would otherwise pass.
    env |= {"ANSIBLE_INVENTORY_ENABLED": "yaml", "ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "1"}
    config = folder / "ansible.cfg"
    if config.is_file():
        env["ANSIBLE_CONFIG"] = str(config.absolute())
    # Roles come from where Novare reads them when it plans, so a run can't use another copy.
    roles = [folder.absolute() / "roles"]
    if (folder / "requirements.yml").is_file():
        installed = _install(settings, folder, env, log, deadline, lock)
        roles.append(installed / "roles")  # after the repo's own, which are the ones planning reads
        env["ANSIBLE_COLLECTIONS_PATH"] = str(installed / "collections")
    env["ANSIBLE_ROLES_PATH"] = ":".join(map(str, roles))
    return env


def _install(
    settings: Settings, folder: Path, env: dict[str, str], log: IO[str], deadline: float, lock: int
) -> Path:
    """Install requirements.yml once for each version of the file."""
    requirements = (folder / "requirements.yml").read_bytes()
    parent = settings.data.absolute() / REQUIREMENTS
    installed = parent / hashlib.sha256(requirements).hexdigest()
    if installed.is_dir():
        return installed
    try:
        listed = Repo(folder).load("requirements.yml") or {}
    except CannotRead as err:
        raise RunError(str(err)) from None
    # The older form of the file is a plain list of roles.
    listed = {"roles": listed} if isinstance(listed, list) else listed
    parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(prefix="novare-", dir=parent) as scratch:
        for kind in ("role", "collection"):
            target = Path(scratch) / f"{kind}s"
            target.mkdir()
            if not listed.get(f"{kind}s"):
                continue
            command = ["galaxy", kind, "install", "-r", "requirements.yml", "-p", str(target)]
            # Galaxy skips a collection it finds elsewhere, such as in the user's home.
            alone = env | {"ANSIBLE_COLLECTIONS_PATH": str(target)}
            if _ansible(command, folder, alone, log, deadline, lock):
                raise RunError(f"Can't install the {kind}s in requirements.yml.")
        # A half-finished install is never renamed, so it's never used.
        Path(scratch).rename(installed)
    # Only one run happens at a time, so nothing is using the sets for older versions of the file.
    for old in parent.iterdir():
        if old != installed:
            shutil.rmtree(old, ignore_errors=True)
    return installed


def _ansible(
    args: list[str], folder: Path, env: dict[str, str], log: IO[str], deadline: float, lock: int
) -> int:
    log.flush()
    # -P keeps the repo's files from shadowing Python modules.
    process = subprocess.Popen(
        [sys.executable, "-P", "-m", "ansible", *args],
        cwd=folder,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        pass_fds=(lock,),
        start_new_session=True,
    )
    try:
        return process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _stop(process)
        raise RunError("The run took longer than its time limit.") from None
    except BaseException:
        _stop(process)
        raise


def _stop(process: subprocess.Popen) -> None:
    """Stop Ansible and everything it started.

    Each Ansible worker has a process group of its own, so signalling Ansible's group would miss a
    task that ignores SIGTERM.
    """
    started = _descendants(process.pid)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=STOP_AFTER)
    for pid in started | _descendants(process.pid):
        # A task run with become belongs to another user.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    process.wait()


def _descendants(root: int) -> set[int]:
    """The process and every process below it. Read it before the parents exit."""
    children = defaultdict(list)
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            # The parent is the second field after the name, which is in brackets and can hold spaces.
            parent = int(stat.read_text(errors="replace").rsplit(")", 1)[1].split()[1])
            children[parent].append(int(stat.parent.name))
    found, unread = {root}, [root]
    while unread:
        for child in children[unread.pop()]:
            found.add(child)
            unread.append(child)
    return found
