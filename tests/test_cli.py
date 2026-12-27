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
    assert main(["check", str(write_repo({"novare.yml": None}))]) == 1
    out = capsys.readouterr().out
    assert "novare.yml\n  novare.yml doesn't exist.\n  Fix: Write `layout: 1`" in out
    assert "1 problem to fix" in out


def test_check_without_a_folder(tmp_path, capsys):
    assert main(["check", str(tmp_path / "gone")]) == 2
    assert "isn't a folder" in capsys.readouterr().err
