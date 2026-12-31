"""Runs a queued playbook from a checkout of its commit."""

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import IO

from novare import USER_ENVIRONMENT, NovareError
from novare.check import reads_as_pattern
from novare.commits import run_git
from novare.queue import QueuedRun
from novare.repo import Repo
from novare.settings import Settings

STOP_AFTER = 10
# The names of what Novare makes in the data folder, so it never deletes anything else there
WORK = "novare-run-"
REQUIREMENTS = "novare-requirements"


def run_playbook(settings: Settings, run: QueuedRun, lock: int) -> int:
    """Run the playbook on the run's hosts and return its exit code.

    Ansible holds the service lock too, so a second service can't start while it's still running.
    """
    logs = settings.logs
    logs.mkdir(mode=0o700, exist_ok=True)
    deadline = time.monotonic() + settings.time_limit_minutes * 60
    with open(logs / run.log_file, "w") as log:
        # A folder of its own for each run, so leftovers that can't be deleted never block the next one.
        for old in settings.data.glob(f"{WORK}*"):
            shutil.rmtree(old, ignore_errors=True)
        # TemporaryDirectory would fail on a file it can't delete, even when told to ignore errors.
        work = Path(mkdtemp(prefix=WORK, dir=settings.data))
        folder = work / "repo"
        ansible = partial(_ansible, folder=folder, log=log, deadline=deadline, lock=lock)
        try:
            # `check` refuses such a name, but a run queued before it did can still hold one.
            if any(map(reads_as_pattern, run.hosts)):
                raise NovareError(
                    "A host name starts with `!` or `&`, so this run could reach other hosts. "
                    "Skip the run and rename the host."
                )
            _checkout(settings.data / "repo.git", run.commit, folder)
            env = _environment(settings, folder, ansible)
            (work / "limit").write_text("".join(f"{host}\n" for host in run.hosts))
            # Ansible splits this value at spaces, commas and colons, so the path stays relative.
            command = ["playbook", "-i", "inventory", "--limit", "@../limit"]
            if settings.vault_password_file is not None:
                command += ["--vault-password-file", str(settings.vault_password_file)]
            return ansible([*command, "--", run.playbook], env=env)
        except (NovareError, OSError) as err:
            log.write(f"novare: {err}\n")
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _checkout(root: Path, commit: str, folder: Path) -> None:
    """Every file of the commit, with its links and modes, without the history."""
    folder.mkdir()
    env = {
        "GIT_INDEX_FILE": str(folder.with_name("index")),
        # checkout-index needs a work tree, even from a bare clone
        "GIT_WORK_TREE": str(folder),
    }
    for command in (["read-tree", commit], ["checkout-index", "--all"]):
        run_git(root, *command, env=env, error="Can't check out the commit.")


def _environment(settings: Settings, folder: Path, ansible: Callable[..., int]) -> dict[str, str]:
    """The service's own environment, pointed at the repo's settings and its requirements."""
    # Unbuffered, so the log shows each result while the playbook still runs.
    env = USER_ENVIRONMENT | {"PYTHONUNBUFFERED": "1"}
    # Read the inventory as planning did. A run that finds no hosts would otherwise pass.
    env |= {"ANSIBLE_INVENTORY_ENABLED": "yaml", "ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "1"}
    config = folder / "ansible.cfg"
    if config.is_file():
        env["ANSIBLE_CONFIG"] = str(config)
    # Roles come from where Novare reads them when it plans, so a run can't use another copy.
    roles = [folder / "roles"]
    if any(Repo(folder).requirements):
        installed = _install(settings, folder, env, ansible)
        roles.append(installed / "roles")  # after the repo's own, which are the ones planning reads
        env["ANSIBLE_COLLECTIONS_PATH"] = str(installed / "collections")
    env["ANSIBLE_ROLES_PATH"] = ":".join(map(str, roles))
    return env


def _install(settings: Settings, folder: Path, env: dict[str, str], ansible: Callable[..., int]) -> Path:
    """Install requirements.yml once for each version of the file."""
    requirements = (folder / "requirements.yml").read_bytes()
    parent = settings.data / REQUIREMENTS
    installed = parent / hashlib.sha256(requirements).hexdigest()
    if installed.is_dir():
        return installed
    parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="novare-", dir=parent) as scratch:
        # Only these folders, because Galaxy skips what it finds elsewhere, such as in the user's home.
        alone = env | {
            "ANSIBLE_ROLES_PATH": f"{scratch}/roles",
            "ANSIBLE_COLLECTIONS_PATH": f"{scratch}/collections",
        }
        if ansible(["galaxy", "install", "-r", "requirements.yml"], env=alone):
            raise NovareError("Can't install what requirements.yml lists.")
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
        raise NovareError("The run took longer than its time limit.") from None
    finally:
        if process.returncode is None:
            _stop(process)


def _stop(process: subprocess.Popen) -> None:
    """Stop Ansible and everything it started.

    Signalling Ansible's group would miss a local task that ignores SIGTERM, and ssh with a password,
    which Ansible starts in a session of its own.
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
    parents = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):
            # The parent is the second field after the name, which is in brackets and can hold spaces.
            parents[int(stat.parent.name)] = int(stat.read_bytes().rsplit(b")", 1)[1].split()[1])
    found = {root}
    while more := {pid for pid, parent in parents.items() if parent in found} - found:
        found |= more
    return found
