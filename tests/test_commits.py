import os
import socket
import subprocess

import pytest
from conftest import git

from novare import NovareError
from novare.commits import read_commit, read_commits, run_git
from novare.repo import CannotRead


def test_revisions_rename_and_cleanup(history):
    root, save = history
    old, new = "old\nfile.yml", "new\tfile.yml"
    (root / old).write_text("setting: before\n")
    (root / "unchanged").write_bytes(b"\xff")
    first = save()
    (root / old).rename(root / new)
    save(first)
    (root / new).write_text("setting: from the worktree\n")
    (root / "untracked").touch()

    with read_commits(root, "HEAD~", "HEAD") as change:
        assert set(change.paths) == {old, new}
        assert change.before.load(old) == change.after.load(new) == {"setting": "before"}
        assert (change.after.root / "unchanged").read_bytes() == b"\xff"
        assert not (change.after.root / "untracked").exists()
        folder = change.after.root
    assert not folder.exists()


@pytest.mark.parametrize("revision", ["--all", "missing", "HEAD:regular", ""])
def test_requires_a_commit(history, revision):
    root, save = history
    (root / "regular").touch()
    save()
    with pytest.raises(CannotRead, match="doesn't name a commit"), read_commits(root, revision, "HEAD"):
        pytest.fail("Expected the revision to be refused")


def test_cleans_up_if_the_reader_fails(history):
    root, save = history
    save()
    with pytest.raises(RuntimeError, match="Reader failed"), read_commits(root, "HEAD", "HEAD") as change:
        assert change.paths == ()
        folder = change.before.root
        raise RuntimeError("Reader failed")
    assert not folder.exists()


def test_refuses_symlinks_in_either_commit(history):
    root, save = history
    (root / "requirements.yml").symlink_to("/outside.yml")
    first = save()
    (root / "requirements.yml").unlink()
    second = save(first)
    for before, after in ((first, second), (second, first)):
        with (
            pytest.raises(CannotRead, match=r"requirements\.yml.*isn't a regular file"),
            read_commits(root, before, after),
        ):
            pytest.fail("Expected the link to be refused")


@pytest.mark.parametrize("name", ["..", ".GIT"])
def test_refuses_a_path_that_could_leave_the_folder_or_pose_as_git(history, monkeypatch, name):
    root, save = history
    unpacked = root / "unpacked"
    unpacked.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(unpacked))  # So a file that gets out stays in the test
    (root / "file").touch()
    save()
    blob = git(root, "rev-parse", "HEAD:file")
    # `git add` never makes such a tree, but Git reads one that a repo brings along
    inner = git(root, "mktree", stdin=f"100644 blob {blob}\toutside\n")
    tree = git(root, "mktree", stdin=f"040000 tree {inner}\t{name}\n")
    commit = git(root, "commit-tree", tree, "-m", "Save files")
    with pytest.raises(CannotRead, match="isn't a safe file path"), read_commit(root / ".git", commit):
        pytest.fail("Expected the path to be refused")


def test_reads_the_repo_it_was_given_from_inside_a_git_hook(history, monkeypatch):
    root, save = history
    commit = save()
    monkeypatch.setenv("GIT_DIR", "/nonexistent")  # A hook has this set, for the repo it runs in
    with read_commits(root, commit, commit) as change:
        assert change.paths == ()


def test_leaves_out_links_it_never_reads(history):
    root, save = history
    for name in ("LINK", "roles/web/molecule/link"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).symlink_to("/outside.yml")
    commit = save()
    with read_commits(root, commit, commit) as change:
        assert not any(path.is_symlink() or path.is_file() for path in change.after.root.rglob("*"))


def test_refuses_submodules(history):
    root, save = history
    first = save()
    git(root, "update-index", "--add", "--cacheinfo", f"160000,{first},roles/dependency")
    tree = git(root, "write-tree")
    second = git(root, "commit-tree", tree, "-p", first, "-m", "Add dependency")
    with (
        pytest.raises(CannotRead, match=r"dependency.*isn't a regular file"),
        read_commits(root, first, second),
    ):
        pytest.fail("Expected the submodule to be refused")


def test_no_command_from_the_git_config_runs(history, monkeypatch):
    root, save = history
    unusual = "$NOVARE_TEST_SETTINGS.yml"
    (root / ".gitattributes").write_text("*.yml filter=example diff=example export-ignore\n")
    (root / unusual).write_text("setting: before")
    (root / unusual).chmod(0o755)
    first = save()
    (root / unusual).write_text("setting: after")
    second = save(first)
    marker = root / "ran"
    for key in ("core.fsmonitor", "diff.external", "diff.example.textconv", "filter.example.smudge"):
        git(root, "config", key, f"touch '{marker}' #")  # Git adds arguments
    monkeypatch.setenv("NOVARE_TEST_SETTINGS", "../../../../outside")
    with read_commits(root, first, second) as change:
        assert change.paths == (unusual,)
        assert change.before.load(unusual) == {"setting": "before"}
        assert change.after.load(unusual) == {"setting": "after"}
        assert not os.access(change.after.root / unusual, os.X_OK)
    assert not marker.exists()


def test_contacts_nothing_when_a_partial_clone_lacks_a_file(history):
    root, save = history
    (root / "novare.yml").write_text("layout: 1")
    commit = save()
    blob = git(root, "rev-parse", "HEAD:novare.yml")
    (root / ".git/objects" / blob[:2] / blob[2:]).unlink()
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.setblocking(False)
        for key, value in {
            "core.repositoryFormatVersion": "1",
            "extensions.partialClone": "origin",
            "remote.origin.url": str(root),
            "fetch.bundleURI": f"http://127.0.0.1:{server.getsockname()[1]}/bundle",
        }.items():
            git(root, "config", key, value)
        with pytest.raises(NovareError, match="no content"), read_commits(root, commit, commit):
            pytest.fail("Expected the missing file to be reported")
        with pytest.raises(BlockingIOError):  # Nobody has connected
            server.accept()


@pytest.mark.parametrize(
    ("output", "reason"),
    [(b"", "Git stopped with code -9."), (b"fatal: first\nhint: second\n", "fatal: first")],
)
def test_a_git_failure_shows_its_first_line_or_exit_code(monkeypatch, output, reason):
    def killed(command, **options):
        return subprocess.CompletedProcess(command, -9, b"", output)

    monkeypatch.setattr(subprocess, "run", killed)
    with pytest.raises(NovareError) as error:
        run_git(None, "--version")
    assert str(error.value) == f"Can't read the Git repo. {reason}"
