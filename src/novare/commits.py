"""Reads two Git commits without checking them out."""

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from novare.repo import CannotRead, Repo

READ_ERROR = "Can't read the Git repo."


class GitError(Exception):
    """Git failed or took too long."""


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
    old = _commit(git_dir, before)
    new = _commit(git_dir, after)
    paths = _changed_paths(git_dir, old, new)
    with TemporaryDirectory(prefix="novare-") as folder:
        first, second = Path(folder) / "before", Path(folder) / "after"
        _unpack(git_dir, old, first)
        _unpack(git_dir, new, second)
        yield CommitChanges(Repo(first), Repo(second), paths)


@contextmanager
def read_commit(git_dir: Path, revision: str, *, scratch: Path) -> Iterator[Repo]:
    """Read one commit from the bare clone. The files live inside the with block."""
    commit = run_git(git_dir, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    commit = commit.strip().decode()
    with TemporaryDirectory(prefix="novare-", dir=scratch) as folder:
        tree = Path(folder) / "tree"
        _unpack(git_dir, commit, tree)
        yield Repo(tree)


def _changed_paths(git_dir: Path, old: str, new: str) -> tuple[str, ...]:
    changed = run_git(git_dir, "diff-tree", "-r", "--name-only", "-z", old, new, "--")
    return tuple(map(os.fsdecode, changed.split(b"\0")[:-1]))


def _commit(git_dir: Path, revision: str) -> str:
    try:
        if not revision or "\0" in revision:
            raise CannotRead(git_dir, "needs a revision")
        commit = run_git(git_dir, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
        return commit.strip().decode()
    except (CannotRead, GitError) as err:
        raise CannotRead(repr(revision), "doesn't name a commit Git can read") from err


def run_git(
    git_dir: Path | None,
    *args: str,
    error: str | None = None,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
) -> bytes:
    """Run Git and return its output. Without a message from the caller, the error shows Git's own."""
    command = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null"]
    settings = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    settings |= {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
    # Only finding the user's repo needs their settings, which list the folders they trust.
    if git_dir is not None:
        command.append(f"--git-dir={git_dir.absolute()}")
        settings |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    try:
        result = subprocess.run(
            [*command, *args], env=settings | (env or {}), input=stdin, capture_output=True, timeout=30
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"{error or READ_ERROR} Git took too long.") from None
    if result.returncode:
        reason = os.fsdecode(result.stderr).strip().partition("\n")[0]
        raise GitError(error or f"{READ_ERROR} {reason}")
    return result.stdout


def _unpack(git_dir: Path, commit: str, folder: Path) -> None:
    folder.mkdir()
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
    return parts[0] in ("inventory", "playbooks", "novare.yml", "requirements.yml")


def _contents(git_dir: Path, blobs: list[bytes]) -> Iterator[bytes]:
    """Every file's content from one Git command, because one command per file is slow."""
    output = run_git(git_dir, "cat-file", "--batch", stdin=b"".join(blob + b"\n" for blob in blobs))
    at = 0
    for blob in blobs:
        end = output.find(b"\n", at)
        header = output[at:end].split() if end >= 0 else []
        if len(header) != 3 or header[:2] != [blob, b"blob"] or not header[2].isdigit():
            raise GitError(f"Git has no content for {blob.decode()}.")
        start = end + 1
        stop = start + int(header[2])
        if output[stop : stop + 1] != b"\n":
            raise GitError(f"Git returned incomplete content for {blob.decode()}.")
        yield output[start:stop]
        at = stop + 1
