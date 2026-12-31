import pytest

from novare.cli import main


def test_version(capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out.startswith("novare ")


def test_check_passes(write_repo, capsys):
    assert main(["check", str(write_repo())]) == 0
    assert "follows the layout" in capsys.readouterr().out


def test_check_lists_problems(write_repo, capsys):
    assert main(["check", str(write_repo({"playbooks/dns.yml": "[]"}))]) == 1
    out = capsys.readouterr().out
    assert "playbooks/dns.yml\n  playbooks/dns.yml has no plays.\n  Fix: Correct the file." in out
    assert "1 problem to fix" in out


def test_check_without_a_folder(tmp_path, capsys):
    assert main(["check", str(tmp_path / "gone")]) == 2
    assert "isn't a folder" in capsys.readouterr().err


def test_plan_reads_two_commits_and_escapes_repo_text(history, write_repo, capsys):
    root, save = history
    approval = "inventory/host_vars/wiki-02.example.com/novare.yml"
    write_repo(
        {
            "inventory/group_vars/wiki/vault.yml": None,
            "inventory/group_vars/wiki/novare.yml": "novare_policy: auto",
            approval: "novare_allow: {wiki_version: [major version]}",
        }
    )
    version = root / "roles/wiki/defaults/main.yml"
    version.parent.mkdir()
    version.write_text("wiki_version: '1.2'")
    first = save()
    version.write_text("wiki_version: '2.0'")
    (root / "extra\nsettings").write_text("changed")
    second = save(first)
    version.write_text("wiki_version: '3.0'")

    assert main(["plan", first, "--repo", str(root)]) == 0
    out = capsys.readouterr()
    assert out.err == ""
    assert out.out.splitlines() == [
        "ask playbooks/wiki.yml on wiki-01.example.com",
        "  wiki_version: major version",
        "  wiki_version: 1.2 -> 2.0 (major version)",
        "auto playbooks/wiki.yml on wiki-02.example.com",
        "  wiki_version: 1.2 -> 2.0 (major version)",
        "Not part of any run:",
        r"  extra\nsettings: Novare can't tell what reads this file.",
    ]
    assert main(["plan", second, second, "--repo", str(root)]) == 0
    assert capsys.readouterr().out == "Nothing to deploy.\n"


def test_plan_checks_after_before_planning(history, write_repo, capsys, monkeypatch):
    root, save = history
    write_repo()
    first = save()
    (root / "playbooks/dns.yml").write_text("[]")
    save(first)
    monkeypatch.chdir(root)
    assert main(["check"]) == 1
    problems = capsys.readouterr().out
    assert main(["plan", first]) == 1
    assert capsys.readouterr().out == problems


def test_plan_reports_cannot_read_on_one_line(history, capsys):
    root, _ = history
    assert main(["plan", "no\ncommit\x1b", "--repo", str(root)]) == 2
    out = capsys.readouterr()
    assert not out.out
    assert out.err.splitlines() == [r"novare: 'no\ncommit\x1b' doesn't name a commit Git can read"]


def test_plan_says_when_git_is_missing(history, capsys, monkeypatch):
    root, save = history
    save()
    monkeypatch.setenv("PATH", "")
    assert main(["plan", "HEAD", "--repo", str(root)]) == 2
    assert "No such file or directory: 'git'" in capsys.readouterr().err
