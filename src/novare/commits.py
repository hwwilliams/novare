"""Reads two Git commits without checking them out."""

import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from novare.repo import CannotRead, Repo


class GitReadError(Exception):
    """Git couldn't read the repository data."""


@dataclass(frozen=True)
class CommitChanges:
    before: Repo
    after: Repo
    paths: tuple[str, ...]


@contextmanager
def read_commits(root: Path, before: str, after: str) -> Iterator[CommitChanges]:
    """The repos and paths between two revisions, valid inside the with block."""
    old = _commit(root, before)
    new = _commit(root, after)
    paths = _changed_paths(root, old, new)
    with TemporaryDirectory(prefix="novare-") as folder:
        first, second = Path(folder) / "before", Path(folder) / "after"
        _unpack(root, old, first)
        _unpack(root, new, second)
        yield CommitChanges(Repo(first), Repo(second), paths)


@contextmanager
def read_commit(root: Path, revision: str, *, scratch: Path) -> Iterator[Repo]:
    """Read one commit from the bare clone. The files live inside the with block."""
    commit = (
        _git(root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}", git_dir=root)
        .strip()
        .decode()
    )
    with TemporaryDirectory(prefix="novare-", dir=scratch) as folder:
        tree = Path(folder) / "tree"
        _unpack(root, commit, tree, git_dir=root)
        yield Repo(tree)


def _changed_paths(root: Path, old: str, new: str, *, git_dir: Path | None = None) -> tuple[str, ...]:
    # With rename detection off, Git lists both paths as a deletion and an addition.
    changed = _git(
        root,
        "diff-tree",
        "-r",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        old,
        new,
        "--",
        git_dir=git_dir,
    )
    return tuple(map(os.fsdecode, changed.split(b"\0")[:-1]))


def _commit(root: Path, revision: str) -> str:
    try:
        if not revision or "\0" in revision:
            raise CannotRead(root, "needs a revision")
        return (
            _git(root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip().decode()
        )
    except (CannotRead, GitReadError) as err:
        raise CannotRead(repr(revision), "doesn't name a commit Git can read") from err


def _run_git(
    root: Path,
    *args: str,
    stdin: bytes = b"",
    env: dict[str, str] | None = None,
    git_dir: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [
            "git",
            "--no-pager",
            "--no-replace-objects",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(root),
            *([f"--git-dir={git_dir.absolute()}"] if git_dir is not None else []),
            *args,
        ],
        env={
            **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_ALLOW_PROTOCOL": "",
            **(env or {}),
        },
        input=stdin,
        capture_output=True,
        timeout=30,
    )


def _git(root: Path, *args: str, stdin: bytes = b"", git_dir: Path | None = None) -> bytes:
    try:
        result = _run_git(root, *args, stdin=stdin, git_dir=git_dir)
        result.check_returncode()
    except subprocess.CalledProcessError as err:
        detail = os.fsdecode(err.stderr).strip().splitlines()
        reason = detail[0] if detail else "Git couldn't read the files"
        raise GitReadError(f"Can't read the Git repo at {root} ({reason}).") from err
    except subprocess.TimeoutExpired as err:
        raise GitReadError(f"Git took too long to read {root}.") from err
    except OSError as err:
        raise GitReadError(f"Can't run Git ({err.strerror}).") from err
    return result.stdout


def _unpack(root: Path, commit: str, folder: Path, *, git_dir: Path | None = None) -> None:
    folder.mkdir()
    files = []
    entries = _git(root, "ls-tree", "-rz", "--full-tree", commit, git_dir=git_dir)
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
    contents = _contents(root, [blob for _, blob in files], git_dir=git_dir)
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


def _contents(root: Path, blobs: list[bytes], *, git_dir: Path | None) -> Iterator[bytes]:
    """Every file's content from one Git command, because one command per file is slow."""
    output = _git(
        root, "cat-file", "--batch", stdin=b"".join(blob + b"\n" for blob in blobs), git_dir=git_dir
    )
    at = 0
    for blob in blobs:
        end = output.find(b"\n", at)
        header = output[at:end].split() if end >= 0 else []
        if len(header) != 3 or header[:2] != [blob, b"blob"] or not header[2].isdigit():
            raise GitReadError(f"Git has no content for {blob.decode()}.")
        start = end + 1
        stop = start + int(header[2])
        if output[stop : stop + 1] != b"\n":
            raise GitReadError(f"Git returned incomplete content for {blob.decode()}.")
        yield output[start:stop]
        at = stop + 1
