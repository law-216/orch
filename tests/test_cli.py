from pathlib import Path

import pytest

from orch.cli import main


@pytest.fixture(autouse=True)
def isolated_orch_home(tmp_path: Path, monkeypatch):
    # Every CLI invocation in this module must use temporary storage, never
    # the developer's real %LOCALAPPDATA%\Orch (or platform equivalent).
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))


@pytest.fixture
def basic_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def test_help_works(capsys):
    # argparse's --help handler prints and calls sys.exit(0) directly.
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "usage" in captured.out.lower()
    assert "init" in captured.out
    assert "projects" in captured.out


def test_no_args_prints_help(capsys):
    exit_code = main([])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "usage" in captured.out.lower()


def test_init_on_temp_project_is_read_only_preview(basic_project: Path, capsys):
    exit_code = main(["init", str(basic_project)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "Orch Project Initialization" in captured.out
    assert "myproject" in captured.out
    assert "Read-only inspection complete." in captured.out
    assert "AI project analysis is not enabled" in captured.out
    assert not (basic_project / ".orch").exists()


def test_init_missing_path_fails_cleanly(tmp_path: Path, capsys):
    exit_code = main(["init", str(tmp_path / "does-not-exist")])
    assert exit_code != 0
    captured = capsys.readouterr()
    assert "does not exist" in captured.err.lower()


def test_init_already_initialized_refuses(basic_project: Path, capsys):
    (basic_project / ".orch").mkdir()
    exit_code = main(["init", str(basic_project)])
    assert exit_code != 0
    captured = capsys.readouterr()
    assert "already" in captured.err.lower()


def test_init_does_not_register_project(basic_project: Path, capsys):
    main(["init", str(basic_project)])
    capsys.readouterr()
    exit_code = main(["projects"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "No Orch projects are registered." in captured.out


def test_projects_empty_registry(capsys):
    exit_code = main(["projects"])
    assert exit_code == 0
    captured = capsys.readouterr()
    assert "No Orch projects are registered." in captured.out
