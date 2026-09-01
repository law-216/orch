from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import main
from orch.project_analysis import ProjectAnalysis
from orch.providers.base import AnalysisResponse, ProviderStatus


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


def _fake_success_response() -> AnalysisResponse:
    analysis = ProjectAnalysis(
        purpose="A simple test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        test_commands=("python -m pytest",),
        build_commands=(),
        run_commands=(),
        uncertainties=("No CI configuration detected.",),
        questions=("Should this be published as a package?",),
        confidence="medium",
    )
    return AnalysisResponse(
        status=ProviderStatus.SUCCESS,
        provider_name="claude",
        analysis=analysis,
        session_id="sess-abc",
        message="Project analysis complete.",
    )


def test_init_on_temp_project_is_read_only_preview(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis", lambda session: _fake_success_response())

    exit_code = main(["init", str(basic_project)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "Orch Project Initialization" in captured.out
    assert "myproject" in captured.out
    assert "Purpose:" in captured.out
    assert "A simple test project." in captured.out
    assert "Proposed commands:" in captured.out
    assert "Questions requiring human input:" in captured.out
    assert "Analysis complete." in captured.out
    assert "No files were modified." in captured.out
    assert "Project has NOT been initialized yet." in captured.out
    assert not (basic_project / ".orch").exists()


def test_init_displays_provider_unavailable_cleanly(basic_project: Path, capsys, monkeypatch):
    unavailable = AnalysisResponse(
        status=ProviderStatus.UNAVAILABLE,
        provider_name="claude",
        message="Claude Code provider is unavailable: not installed.",
    )
    monkeypatch.setattr(cli, "run_project_analysis", lambda session: unavailable)

    exit_code = main(["init", str(basic_project)])
    assert exit_code != 0

    captured = capsys.readouterr()
    assert "Orch Project Initialization" in captured.out
    assert "unavailable" in captured.out.lower()
    assert "Traceback" not in captured.out
    assert "No files were modified." in captured.out
    assert "Project has NOT been initialized yet." in captured.out
    assert not (basic_project / ".orch").exists()


@pytest.mark.parametrize(
    "status",
    [
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.AUTH_REQUIRED,
        ProviderStatus.USAGE_LIMITED,
        ProviderStatus.INVALID_RESPONSE,
        ProviderStatus.FAILED,
    ],
)
def test_init_returns_nonzero_exit_code_for_every_non_success_status(
    basic_project: Path, capsys, monkeypatch, status: ProviderStatus
):
    response = AnalysisResponse(status=status, provider_name="claude", message="Some message.")
    monkeypatch.setattr(cli, "run_project_analysis", lambda session: response)

    exit_code = main(["init", str(basic_project)])

    assert exit_code != 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "No files were modified." in captured.out
    assert "Project has NOT been initialized yet." in captured.out


def test_init_returns_zero_exit_code_on_success(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis", lambda session: _fake_success_response())

    exit_code = main(["init", str(basic_project)])

    assert exit_code == 0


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


def test_init_does_not_register_project(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis", lambda session: _fake_success_response())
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
