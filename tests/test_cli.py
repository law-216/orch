from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import main
from orch.project_analysis import ProjectAnalysis
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt, RoutedAnalysisResult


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


def _attempt(
    provider_name: str, status: ProviderStatus, *, attempt_number: int = 1, message: str = ""
) -> ProviderAttempt:
    return ProviderAttempt(
        provider_name=provider_name,
        attempt_number=attempt_number,
        status=status,
        message=message,
        at="2026-08-31T00:00:00+00:00",
    )


def _fake_success_result(provider_name: str = "claude", attempts=None) -> RoutedAnalysisResult:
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
    resolved_attempts = attempts if attempts is not None else (_attempt(provider_name, ProviderStatus.SUCCESS),)
    return RoutedAnalysisResult(
        success=True,
        provider_name=provider_name,
        analysis=analysis,
        attempts=resolved_attempts,
        pending=None,
        message="Project analysis complete.",
    )


def _fake_failure_result(*, attempts, pending=None) -> RoutedAnalysisResult:
    return RoutedAnalysisResult(
        success=False,
        provider_name=None,
        analysis=None,
        attempts=tuple(attempts),
        pending=pending,
        message="All configured analyzers failed to produce a project analysis.",
    )


def test_init_on_temp_project_is_read_only_preview(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())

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
    unavailable = _fake_failure_result(
        attempts=[
            _attempt(
                "claude",
                ProviderStatus.UNAVAILABLE,
                message="Claude Code provider is unavailable: not installed.",
            )
        ]
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: unavailable)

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
    result = _fake_failure_result(attempts=[_attempt("claude", status, message="Some message.")])
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: result)

    exit_code = main(["init", str(basic_project)])

    assert exit_code != 0
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "No files were modified." in captured.out
    assert "Project has NOT been initialized yet." in captured.out


def test_init_returns_zero_exit_code_on_success(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())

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
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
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


# ---------------------------------------------------------------------------
# Provider fallback narrative in CLI output
# ---------------------------------------------------------------------------


def test_init_claude_failure_reports_codex_fallback_success(basic_project: Path, capsys, monkeypatch):
    result = _fake_success_result(
        provider_name="codex",
        attempts=(
            _attempt("claude", ProviderStatus.UNAVAILABLE, message="Claude Code provider is unavailable."),
            _attempt("codex", ProviderStatus.SUCCESS),
        ),
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: result)

    exit_code = main(["init", str(basic_project)])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "claude" in captured.out.lower()
    assert "codex" in captured.out.lower()
    assert "trying codex" in captured.out.lower() or "trying Codex".lower() in captured.out.lower()
    assert "codex analysis succeeded" in captured.out.lower()


def test_init_both_providers_fail_reports_pending_eligibility(basic_project: Path, capsys, monkeypatch):
    result = _fake_failure_result(
        attempts=[
            _attempt("claude", ProviderStatus.USAGE_LIMITED, message="Claude is usage-limited."),
            _attempt("codex", ProviderStatus.AUTH_REQUIRED, message="Codex requires authentication."),
        ]
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: result)

    exit_code = main(["init", str(basic_project)])
    assert exit_code != 0

    captured = capsys.readouterr()
    assert "could not complete" in captured.out.lower()
    assert "eligible to be resumed" in captured.out.lower()
    # Must not claim a background resume system is already running.
    assert "resuming now" not in captured.out.lower()
    assert "background resume is running yet" in captured.out.lower() or "no automatic" in captured.out.lower()


def test_init_does_not_create_orch_dir_or_register_on_total_failure(basic_project: Path, capsys, monkeypatch):
    result = _fake_failure_result(
        attempts=[_attempt("claude", ProviderStatus.FAILED), _attempt("codex", ProviderStatus.FAILED)]
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: result)

    main(["init", str(basic_project)])

    assert not (basic_project / ".orch").exists()
    capsys.readouterr()
    exit_code = main(["projects"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "No Orch projects are registered." in captured.out


# ---------------------------------------------------------------------------
# Billing-source uncertainty (Codex available but paid-usage risk unverified)
# ---------------------------------------------------------------------------


def test_init_reports_billing_uncertain_distinctly_and_exits_nonzero(basic_project: Path, capsys, monkeypatch):
    result = _fake_failure_result(
        attempts=[
            _attempt("claude", ProviderStatus.UNAVAILABLE, message="Claude Code provider is unavailable."),
            _attempt(
                "codex",
                ProviderStatus.BILLING_UNCERTAIN,
                message="Cannot verify included-only usage.",
            ),
        ]
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: result)

    exit_code = main(["init", str(basic_project)])
    assert exit_code != 0

    captured = capsys.readouterr()
    out_lower = captured.out.lower()
    assert "could not complete" not in out_lower  # distinct message, not the generic pending one
    assert "cannot verify" in out_lower
    assert "paid credits" in out_lower
    assert "no paid usage was started" in out_lower
    assert "preserved for later resumption or approval" in out_lower
    # Never fabricate a claim about the user's credit/top-up state.
    assert "you have credits" not in out_lower
    assert "auto-top-up is enabled" not in out_lower
    assert "Traceback" not in captured.out
    assert not (basic_project / ".orch").exists()
