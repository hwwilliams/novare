"""Runs Git, and reads commits without checking them out."""

import os
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from novare import NovareError
from novare.repo import CannotRead, Repo

READ_ERROR = "Can't read the Git repo."


@dataclass(frozen=True)
class CommitChanges:
    before: Repo
    after: Repo
    paths: tuple[str, ...]


@contextmanager
def read_commits(root: Path, before: str, after: str) -> Iterator[CommitChanges]:
    """The repos and paths between two revisions, valid inside the with block."""
    found = run_git(None, "-C", str(root), "rev-parse", "--absolute-git-dir")
    git_dir = Path(os.fsdecode(found.removesuffix(b"\n")))
    old, new = _commit(git_dir, before), _commit(git_dir, after)
    with read_commit(git_dir, old) as first, read_commit(git_dir, new) as second:
        yield CommitChanges(first, second, changed_paths(git_dir, old, new))


@contextmanager
def read_commit(git_dir: Path, commit: str) -> Iterator[Repo]:
    """The repo at one commit, by its full ID, valid inside the with block."""
    with TemporaryDirectory(prefix="novare-") as folder:
        _unpack(git_dir, commit, Path(folder))
        yield Repo(Path(folder))


def changed_paths(git_dir: Path, old: str, new: str) -> tuple[str, ...]:
    changed = run_git(git_dir, "diff-tree", "-r", "--name-only", "-z", old, new, "--")
    return tuple(map(os.fsdecode, changed.split(b"\0")[:-1]))


def _commit(git_dir: Path, revision: str) -> str:
    try:
        commit = run_git(git_dir, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
        return commit.strip().decode()
    except NovareError as err:
        raise CannotRead(repr(revision), "doesn't name a commit Git can read") from err


def run_git(
    git_dir: Path | None,
    *args: str,
    error: str | None = None,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
    explain: Callable[[str], str] | None = None,
) -> bytes:
    """Run Git and return its output.

    Without a message from the caller, the error shows Git's own. `explain` picks what to add to one.
    """
    # A repo's own settings can name programs for Git to run, such as a hook or a file system monitor.
    command = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    settings = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    settings |= {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    # Only finding the user's repo needs their settings, which list the folders they trust.
    if git_dir is not None:
        command.append(f"--git-dir={git_dir}")
        settings |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        result = subprocess.run(
            [*command, *args],
            # Git stops when the folder it starts in was deleted, so don't start it in the service's.
            cwd=None if git_dir is None else "/",
            env=settings | (env or {}),
            input=stdin,
            capture_output=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        raise NovareError(f"{error or READ_ERROR} Git took too long.") from None
    if result.returncode:
        # Bytes that aren't UTF-8 are written out, or the message couldn't be printed or sent.
        output = result.stderr.decode(errors="backslashreplace").strip()
        stopped = f"Git stopped with code {result.returncode}."
        if error is None:
            error = f"{READ_ERROR} {output.partition(chr(10))[0] or stopped}"
        elif explain is not None:
            error = f"{error} {explain(output) or stopped}"
        raise NovareError(error)
    return result.stdout


def _unpack(git_dir: Path, commit: str, folder: Path) -> None:
    files = []
    entries = run_git(git_dir, "ls-tree", "-rz", "--full-tree", commit)
    for entry in entries.split(b"\0")[:-1]:
        info, name = entry.split(b"\t", 1)
        mode, _, blob = info.split()
        path = os.fsdecode(name)
        parts = path.split("/")
        if any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts):
            raise CannotRead(repr(path), "isn't a safe file path")
        if mode in (b"100644", b"100755"):
            files.append((parts, blob))
        elif _is_read(parts):
            raise CannotRead(repr(path), "isn't a regular file")
    contents = _contents(git_dir, [blob for _, blob in files])
    for (parts, _), content in zip(files, contents, strict=True):
        target = folder.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)


def _is_read(parts: list[str]) -> bool:
    """Whether Novare reads this path. A link or a submodule anywhere else is left out."""
    if parts[0] == "roles":
        return parts[2:3] not in (["molecule"], ["tests"])
    return parts[0] in ("inventory", "playbooks", "requirements.yml")


def _contents(git_dir: Path, blobs: list[bytes]) -> Iterator[bytes]:
    """Every file's content from one Git command, because one command per file is slow."""
    output = BytesIO(run_git(git_dir, "cat-file", "--batch", stdin=b"".join(blob + b"\n" for blob in blobs)))
    for blob in blobs:
        header = output.readline().split()  # The ID, the type and the size
        if header[1:2] != [b"blob"]:
            raise NovareError(f"Git has no content for {blob.decode()}.")
        yield output.read(int(header[2]))
        output.readline()
