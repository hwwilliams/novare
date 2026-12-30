"""Runs a queued playbook from a checkout of its commit."""

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import IO

from novare import USER_ENVIRONMENT
from novare.merges import MergeError, _git
from novare.queue import QueuedRun
from novare.repo import CannotRead, Repo
from novare.settings import Settings

STOP_AFTER = 10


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
        folder = settings.data / "checkout"
        _remove(folder)
        try:
            _checkout(settings.data / "repo.git", run.commit, folder)
            env = _environment(settings, folder, log, deadline, lock)
            limit = settings.data / "limit"
            limit.write_text("".join(f"{host}\n" for host in run.hosts))
            command = ["playbook", "-i", "inventory", "--limit", f"@{limit.absolute()}"]
            if settings.vault_password_file is not None:
                command += ["--vault-password-file", str(settings.vault_password_file)]
            return _ansible([*command, "--", run.playbook], folder, env, log, deadline, lock)
        except RunError as err:
            log.write(f"novare: {err}\n")
            raise
        finally:
            _remove(folder)


def _remove(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)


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
    config = folder / "ansible.cfg"
    if config.is_file():
        env["ANSIBLE_CONFIG"] = str(config.absolute())
    # Roles come from where Novare reads them when it plans, so a run can't use another copy.
    roles = [folder.absolute() / "roles"]
    if (folder / "requirements.yml").is_file():
        installed = _install(settings, folder, env, log, deadline, lock)
        roles.insert(0, installed / "roles")
        env["ANSIBLE_COLLECTIONS_PATH"] = str(installed / "collections")
    env["ANSIBLE_ROLES_PATH"] = ":".join(map(str, roles))
    return env


def _install(
    settings: Settings, folder: Path, env: dict[str, str], log: IO[str], deadline: float, lock: int
) -> Path:
    """Install requirements.yml once for each version of the file."""
    digest = hashlib.sha256((folder / "requirements.yml").read_bytes()).hexdigest()
    installed = settings.data.absolute() / "requirements" / digest
    if installed.is_dir():
        return installed
    installed.parent.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(prefix="novare-", dir=installed.parent) as scratch:
        # The older form of the file is a plain list of roles, which the collection command rejects.
        try:
            listed = Repo(folder).load("requirements.yml")
        except CannotRead as err:
            raise RunError(str(err)) from None
        for kind in ("role",) if isinstance(listed, list) else ("role", "collection"):
            target = Path(scratch) / f"{kind}s"
            target.mkdir()
            command = ["galaxy", kind, "install", "-r", "requirements.yml", "-p", str(target)]
            if _ansible(command, folder, env, log, deadline, lock):
                raise RunError(f"Can't install the {kind}s in requirements.yml.")
        # A half-finished install is never renamed, so it's never used.
        Path(scratch).rename(installed)
    # Only one run happens at a time, so nothing is using the sets for older versions of the file.
    for old in installed.parent.iterdir():
        if old != installed:
            shutil.rmtree(old)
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
    """Stop Ansible and its workers, which share its process group."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=STOP_AFTER)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
