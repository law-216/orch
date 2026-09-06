import sys
from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import main
from orch.interactive_init import InteractiveInitOutcome, InteractiveInitResult
from orch.plan_model import parse_project_plan
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationResult, FinalizationStatus, finalize_project_initialization
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry, RegisteredProject
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt, RoutedAnalysisResult, RoutedPlanResult
from orch.run_model import RunStatus, StepStatus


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


def _fake_cancelled_interactive_result() -> InteractiveInitResult:
    return InteractiveInitResult(
        outcome=InteractiveInitOutcome.CANCELLED,
        message="Cancelled at final review.",
    )


# ---------------------------------------------------------------------------
# Beyond this point, `cli.run_interactive_initialization` is monkeypatched in
# every test that reaches a successful analysis: the real implementation
# reads from a terminal (see `orch.interactive_init.ConsoleInitIO`), which
# pytest's captured stdin cannot supply. The interactive workflow itself
# (questions, edit menu, review, approval) is exercised directly against
# `orch.interactive_init` in tests/test_interactive_init.py using a scripted
# `InitIO`, not through the CLI.
# ---------------------------------------------------------------------------


def test_init_on_temp_project_is_read_only_preview(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(
        cli, "run_interactive_initialization", lambda *a, **k: _fake_cancelled_interactive_result()
    )

    exit_code = main(["init", str(basic_project)])
    assert exit_code == cli.EXIT_CANCELLED

    captured = capsys.readouterr()
    assert "Orch Project Initialization" in captured.out
    assert "myproject" in captured.out
    assert "Purpose:" in captured.out
    assert "A simple test project." in captured.out
    assert "Proposed commands:" in captured.out
    assert "Questions requiring human input:" in captured.out
    assert "Analysis complete." in captured.out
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


def test_init_returns_zero_exit_code_on_cancel_before_finalization(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(
        cli, "run_interactive_initialization", lambda *a, **k: _fake_cancelled_interactive_result()
    )

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_CANCELLED


def test_init_returns_zero_exit_code_and_success_message_on_finalization(
    basic_project: Path, capsys, monkeypatch
):
    orch_dir = basic_project / ".orch"
    finalization = FinalizationResult(
        status=FinalizationStatus.COMPLETE,
        orch_dir=orch_dir,
        registered_project=RegisteredProject(
            project_id="abc123",
            name="myproject",
            root=str(basic_project),
            registered_at="2026-08-31T00:00:00+00:00",
            init_status="initialized",
            init_version="1",
        ),
    )
    fake_profile = type("FakeProfile", (), {"project_name": "myproject"})()
    finalized_result = InteractiveInitResult(
        outcome=InteractiveInitOutcome.FINALIZED,
        profile=fake_profile,
        orch_dir=orch_dir,
        finalization=finalization,
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "run_interactive_initialization", lambda *a, **k: finalized_result)

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "Orch initialization complete." in captured.out
    assert "myproject" in captured.out
    assert "project.yaml" in captured.out
    assert "context.md" in captured.out
    assert "rules.md" in captured.out
    assert "Project registered with Orch." in captured.out
    assert "autonomous" not in captured.out.lower()


def test_init_returns_registration_failure_exit_code(basic_project: Path, capsys, monkeypatch):
    orch_dir = basic_project / ".orch"
    finalization = FinalizationResult(
        status=FinalizationStatus.REGISTRATION_FAILED,
        orch_dir=orch_dir,
        registered_project=None,
        error_message="Could not read the Orch project registry.",
    )
    registration_failed_result = InteractiveInitResult(
        outcome=InteractiveInitOutcome.REGISTRATION_FAILED,
        profile=None,
        orch_dir=orch_dir,
        finalization=finalization,
        message=finalization.error_message,
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "run_interactive_initialization", lambda *a, **k: registration_failed_result)

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_PARTIAL_REGISTRATION_FAILURE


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
    monkeypatch.setattr(
        cli, "run_interactive_initialization", lambda *a, **k: _fake_cancelled_interactive_result()
    )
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
    monkeypatch.setattr(
        cli, "run_interactive_initialization", lambda *a, **k: _fake_cancelled_interactive_result()
    )

    exit_code = main(["init", str(basic_project)])
    assert exit_code == cli.EXIT_CANCELLED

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


# ---------------------------------------------------------------------------
# Self-repository safety
# ---------------------------------------------------------------------------


def test_init_on_self_repo_is_blocked_from_finalization(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "is_orch_source_repository", lambda root: True)

    interactive_calls = []
    monkeypatch.setattr(
        cli,
        "run_interactive_initialization",
        lambda *a, **k: interactive_calls.append((a, k)) or _fake_cancelled_interactive_result(),
    )

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_SUCCESS
    assert interactive_calls == []  # the interactive/finalization workflow must never run

    captured = capsys.readouterr()
    assert "blocked for safety" in captured.out.lower()
    assert "read-only" in captured.out.lower()
    assert "Analysis complete." in captured.out  # analysis itself is still shown
    assert not (basic_project / ".orch").exists()


def test_init_on_non_self_repo_enters_interactive_flow(basic_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "is_orch_source_repository", lambda root: False)

    interactive_calls = []
    monkeypatch.setattr(
        cli,
        "run_interactive_initialization",
        lambda *a, **k: interactive_calls.append((a, k)) or _fake_cancelled_interactive_result(),
    )

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_CANCELLED
    assert len(interactive_calls) == 1


# ---------------------------------------------------------------------------
# Write failures propagate as controlled, non-zero-exit errors
# ---------------------------------------------------------------------------


def test_init_write_failure_exits_nonzero_without_traceback(basic_project: Path, capsys, monkeypatch):
    from orch.errors import ProjectProfileWriteError

    def _raise(*a, **k):
        raise ProjectProfileWriteError("simulated disk failure")

    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "run_interactive_initialization", _raise)

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_GENERAL_ERROR
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert not (basic_project / ".orch").exists()


# ---------------------------------------------------------------------------
# Reconciliation failure prevents .orch creation/registration at the CLI level
# ---------------------------------------------------------------------------


def test_init_reconciliation_failure_exits_general_error_without_writes(
    basic_project: Path, capsys, monkeypatch
):
    reconciliation_failed_result = InteractiveInitResult(
        outcome=InteractiveInitOutcome.RECONCILIATION_FAILED,
        message="All configured analyzers failed to reconcile human answers.",
    )
    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(
        cli, "run_interactive_initialization", lambda *a, **k: reconciliation_failed_result
    )

    exit_code = main(["init", str(basic_project)])

    assert exit_code == cli.EXIT_GENERAL_ERROR
    captured = capsys.readouterr()
    assert "Project has NOT been initialized yet." in captured.out
    assert not (basic_project / ".orch").exists()


def test_init_passes_a_reconciliation_analyzer_chain_to_interactive_init(
    basic_project: Path, monkeypatch
):
    """The CLI must supply an analyzer chain for reconciliation reuse
    (`build_provider_chain`), not leave `run_interactive_initialization` to
    silently skip reconciliation in real (non-test) usage.
    """
    received: dict[str, object] = {}

    def _capture(*args, **kwargs):
        received["kwargs"] = kwargs
        return _fake_cancelled_interactive_result()

    monkeypatch.setattr(cli, "run_project_analysis_with_fallback", lambda session: _fake_success_result())
    monkeypatch.setattr(cli, "run_interactive_initialization", _capture)

    main(["init", str(basic_project)])

    assert "reconciliation_analyzers" in received["kwargs"]
    assert received["kwargs"]["reconciliation_analyzers"]  # non-empty chain


# ---------------------------------------------------------------------------
# orch plan
# ---------------------------------------------------------------------------


@pytest.fixture
def initialized_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "converter.py").write_text(
        "def to_celsius(f):\n    return (f - 32) * 5 / 9\n", encoding="utf-8"
    )
    (root / "tests" / "test_converter.py").write_text(
        "def test_placeholder():\n    assert True\n", encoding="utf-8"
    )
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(root),
        purpose="A temperature converter library.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=("tests",),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    registry = ProjectRegistry(registry_path=root.parent / "orch-home-unused" / "projects.json")
    finalize_project_initialization(root, profile, registry=registry)
    return root


@pytest.fixture
def initialized_project_with_rules(tmp_path: Path) -> Path:
    import dataclasses

    root = tmp_path / "myproject-with-rules"
    (root / "src").mkdir(parents=True)
    (root / "migrations").mkdir()
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(root),
        purpose="A project with a migrations directory.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    profile = dataclasses.replace(profile, project_rules=("Never modify files under migrations/.",))
    registry = ProjectRegistry(registry_path=root.parent / "orch-home-unused-2" / "projects.json")
    finalize_project_initialization(root, profile, registry=registry)
    return root


def _fake_plan(goal: str = "Replace the placeholder tests with real converter tests."):
    data = {
        "summary": "Replace placeholder tests with real converter tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Inspect converter functions",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s2",
                "title": "Replace placeholder tests",
                "description": "Edit tests/test_converter.py.",
                "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s1"],
            },
            {
                "step_id": "s3",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "command_spec": {"argv": [sys.executable, "-m", "pytest"], "cwd": ".", "purpose": "Run the test suite."},
                "rationale": "",
                "depends_on": ["s2"],
            },
        ],
        "verification_strategy": "Run pytest and confirm all tests pass.",
    }
    return parse_project_plan(data, goal=goal)


def _fake_routed_plan_success(goal: str = "Replace the placeholder tests with real converter tests.") -> RoutedPlanResult:
    return RoutedPlanResult(
        success=True,
        provider_name="claude",
        plan=_fake_plan(goal),
        attempts=(_attempt("claude", ProviderStatus.SUCCESS),),
        pending=None,
        message="Task plan complete.",
    )


def _fake_routed_plan_failure(*, attempts, pending=None) -> RoutedPlanResult:
    return RoutedPlanResult(
        success=False,
        provider_name=None,
        plan=None,
        attempts=tuple(attempts),
        pending=pending,
        message="All configured analyzers failed to produce a task plan.",
    )


def test_plan_requires_initialization_first(basic_project: Path, capsys):
    exit_code = main(["plan", str(basic_project), "Replace the placeholder tests."])

    assert exit_code != 0
    captured = capsys.readouterr()
    assert "has not been initialized" in captured.out.lower() or "not been initialized" in captured.err.lower()
    assert "orch init" in captured.out
    assert not (basic_project / ".orch").exists()


def test_plan_does_not_automatically_run_init(basic_project: Path, capsys):
    main(["plan", str(basic_project), "Replace the placeholder tests."])
    assert not (basic_project / ".orch").exists()


def test_plan_two_arg_form_path_then_goal(initialized_project: Path, capsys, monkeypatch):
    received: dict[str, object] = {}

    def _capture(session, **kwargs):
        received["goal"] = session.goal
        return _fake_routed_plan_success(session.goal)

    monkeypatch.setattr(cli, "run_planning_with_fallback", _capture)

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    assert received["goal"] == "Replace the placeholder tests."


def test_plan_one_arg_form_uses_cwd(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.chdir(initialized_project)
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS


def test_plan_friendly_output_states_not_executed(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "Orch Task Plan" in captured.out
    assert "This plan has NOT been executed." in captured.out
    assert "Traceback" not in captured.out


def test_plan_saves_state_under_orch_state_plans(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    main(["plan", str(initialized_project), "Replace the placeholder tests."])

    plans_dir = initialized_project / ".orch" / "state" / "plans"
    assert plans_dir.is_dir()
    saved = list(plans_dir.glob("*.json"))
    assert len(saved) == 1


def test_plan_does_not_modify_source_files(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )
    before = (initialized_project / "src" / "converter.py").read_bytes()
    before_tests = (initialized_project / "tests" / "test_converter.py").read_bytes()

    main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert (initialized_project / "src" / "converter.py").read_bytes() == before
    assert (initialized_project / "tests" / "test_converter.py").read_bytes() == before_tests


def test_plan_temperature_converter_scenario_all_automatic(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests with real converter tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "Approval required:\n    (none)" in captured.out.replace("\r\n", "\n")


def test_plan_provider_failure_reports_no_plan_created(initialized_project: Path, capsys, monkeypatch):
    result = _fake_routed_plan_failure(
        attempts=[_attempt("claude", ProviderStatus.FAILED, message="boom")]
    )
    monkeypatch.setattr(cli, "run_planning_with_fallback", lambda session, **k: result)

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code != 0
    captured = capsys.readouterr()
    assert "No plan was created." in captured.out
    assert "No files were modified." in captured.out
    assert "Traceback" not in captured.out


def test_plan_provider_failure_does_not_save_plan_state(initialized_project: Path, capsys, monkeypatch):
    result = _fake_routed_plan_failure(
        attempts=[_attempt("claude", ProviderStatus.FAILED, message="boom")]
    )
    monkeypatch.setattr(cli, "run_planning_with_fallback", lambda session, **k: result)

    main(["plan", str(initialized_project), "Replace the placeholder tests."])

    plans_dir = initialized_project / ".orch" / "state" / "plans"
    assert not plans_dir.exists() or not list(plans_dir.glob("*.json"))


def test_plan_never_executes_proposed_command(initialized_project: Path, capsys, monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not execute"))
    )
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "pytest" in captured.out


# ---------------------------------------------------------------------------
# AUDIT A: the CLI must surface project rules as an explicit caveat rather
# than let an "Automatic" step look fully authorized.
# ---------------------------------------------------------------------------


def _fake_routed_migrations_plan() -> RoutedPlanResult:
    data = {
        "summary": "Edit a migration file.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Edit migration",
                "description": "Edit migrations/001.sql.",
                "proposed_action_type": "edit_file",
                "target_paths": ["migrations/001.sql"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    plan = parse_project_plan(data, goal="Edit the migration.")
    return RoutedPlanResult(
        success=True,
        provider_name="claude",
        plan=plan,
        attempts=(_attempt("claude", ProviderStatus.SUCCESS),),
        pending=None,
        message="Task plan complete.",
    )


def test_plan_cli_shows_caveat_when_project_has_rules(
    initialized_project_with_rules: Path, capsys, monkeypatch
):
    monkeypatch.setattr(cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_migrations_plan())

    exit_code = main(["plan", str(initialized_project_with_rules), "Edit the migration."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "NOT automatically checked" in captured.out
    assert "Never modify files under migrations/." in captured.out
    # The step is still (correctly) shown as Automatic -- the caveat warns
    # about it rather than silently reclassifying it.
    assert "Edit migration" in captured.out.split("Approval required:")[0]


def test_plan_cli_shows_no_caveat_when_project_has_no_rules(
    initialized_project: Path, capsys, monkeypatch
):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "NOT automatically checked" not in captured.out


def test_plan_cli_persists_project_rules_alongside_the_plan(
    initialized_project_with_rules: Path, capsys, monkeypatch
):
    monkeypatch.setattr(cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_migrations_plan())

    main(["plan", str(initialized_project_with_rules), "Edit the migration."])

    plans_dir = initialized_project_with_rules / ".orch" / "state" / "plans"
    saved = list(plans_dir.glob("*.json"))
    assert len(saved) == 1
    import json

    data = json.loads(saved[0].read_text(encoding="utf-8"))
    assert data["project_rules"] == ["Never modify files under migrations/."]


# ---------------------------------------------------------------------------
# Fingerprint coverage: the CLI must not silently claim full coverage when
# the underlying scan was truncated.
# ---------------------------------------------------------------------------


def test_plan_cli_notes_incomplete_fingerprint_coverage(initialized_project: Path, capsys, monkeypatch):
    from orch.plan_permissions import classify_plan_steps
    from orch.project_planning import PlanningSession
    from orch.snapshot_fingerprint import SnapshotFingerprint
    from orch.state import build_persisted_plan

    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    def _fake_finalize_plan(session: PlanningSession, routed):
        decisions = classify_plan_steps(routed.plan, session.loaded_project.root)
        incomplete = SnapshotFingerprint(
            tree_digest="deadbeef",
            profile_digest="deadbeef",
            coverage_complete=False,
            limitations=("Project tree listing was truncated due to size limits.",),
        )
        persisted = build_persisted_plan(
            project_name=session.loaded_project.profile.project_name,
            project_root=str(session.loaded_project.root),
            goal=session.goal,
            provider_used=routed.provider_name or "",
            plan=routed.plan,
            permissions=decisions,
            fingerprint=incomplete,
        )
        return decisions, persisted

    monkeypatch.setattr(cli, "finalize_plan", _fake_finalize_plan)

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "could not be fully scanned" in captured.out
    assert "truncated" in captured.out


def test_plan_cli_no_coverage_note_for_a_complete_fingerprint(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(
        cli, "run_planning_with_fallback", lambda session, **k: _fake_routed_plan_success(session.goal)
    )

    exit_code = main(["plan", str(initialized_project), "Replace the placeholder tests."])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "could not be fully scanned" not in captured.out


# ---------------------------------------------------------------------------
# `orch start` -- thin CLI adapter over `orch.executor`
# ---------------------------------------------------------------------------


def _fingerprint():
    from orch.snapshot_fingerprint import SnapshotFingerprint

    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run_record(
    *,
    status,
    step_statuses: dict[str, "object"],
    error_message: str = "",
    file_changes=None,
    command_result=None,
    current_step_id=None,
    approval_ids=None,
    approval_requests=(),
):
    from orch.run_model import RunRecord, RunStatus, RunStepState

    approval_ids = approval_ids or {}
    steps = tuple(
        RunStepState(
            step_id=step_id,
            status=step_status,
            file_changes=(file_changes.get(step_id, ()) if file_changes else ()),
            command_result=(command_result.get(step_id) if command_result else None),
            approval_id=approval_ids.get(step_id),
        )
        for step_id, step_status in step_statuses.items()
    )
    return RunRecord(
        run_id="run-abc123",
        schema_version=1,
        plan_id="plan-1",
        project_name="myproject",
        project_root="C:/fake/myproject",
        goal="Replace the placeholder tests with real converter tests",
        created_at="2026-01-01T00:00:00+00:00",
        started_at="2026-01-01T00:00:01+00:00",
        completed_at="2026-01-01T00:00:02+00:00",
        status=status,
        steps=steps,
        current_step_id=current_step_id,
        fingerprint_at_start=_fingerprint(),
        error_message=error_message,
        approval_requests=approval_requests,
    )


def _start_outcome(*, started: bool, run=None, refusals=()):
    from orch.executor import StartEligibility, StartOutcome

    return StartOutcome(started=started, eligibility=StartEligibility(preflight=None, refusals=refusals), run=run)


def test_start_two_arg_form_path_then_plan_id(initialized_project: Path, monkeypatch):
    from orch.run_model import RunStatus

    received: dict[str, object] = {}

    def _fake_start_run(target, plan_id, **kwargs):
        received["target"] = target
        received["plan_id"] = plan_id
        run = _run_record(status=RunStatus.SUCCEEDED, step_statuses={})
        return _start_outcome(started=True, run=run)

    monkeypatch.setattr(cli, "start_run", _fake_start_run)

    exit_code = main(["start", str(initialized_project), "my-plan-id"])

    assert exit_code == cli.EXIT_SUCCESS
    assert str(received["target"]) == str(initialized_project)
    assert received["plan_id"] == "my-plan-id"


def test_start_one_arg_form_uses_cwd(initialized_project: Path, monkeypatch):
    from orch.run_model import RunStatus

    monkeypatch.chdir(initialized_project)
    monkeypatch.setattr(
        cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=_run_record(status=RunStatus.SUCCEEDED, step_statuses={}))
    )

    exit_code = main(["start", "my-plan-id"])

    assert exit_code == cli.EXIT_SUCCESS


def test_start_refusal_exits_with_start_refused_code_and_no_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.executor import StartRefusal, StartRefusalCode

    monkeypatch.setattr(
        cli,
        "start_run",
        lambda target, plan_id, **k: _start_outcome(
            started=False,
            refusals=(StartRefusal(StartRefusalCode.PLAN_SCHEMA_NOT_V2, "This plan was created under an older schema."),),
        ),
    )

    exit_code = main(["start", str(initialized_project), "some-plan-id"])

    assert exit_code == cli.EXIT_START_REFUSED
    captured = capsys.readouterr()
    assert "cannot be started" in captured.out.lower()
    assert "no files were modified" in captured.out.lower()
    assert "no command was executed" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_start_success_reports_success_exit_code_and_files_changed(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import CommandResult, FileApplicationStatus, FileChangeRecord, RollbackStatus, RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.SUCCEEDED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.SUCCEEDED, "s3": StepStatus.SUCCEEDED},
        file_changes={
            "s2": (
                FileChangeRecord(
                    relative_path="tests/test_converter.py",
                    operation="edit",
                    existed_before=True,
                    pre_change_hash="a" * 64,
                    backup_location="C:/fake/.orch/state/run-artifacts/run-abc123/backups/s2/x",
                    after_hash="c" * 64,
                    application_status=FileApplicationStatus.APPLIED,
                    rollback_status=RollbackStatus.NOT_APPLICABLE,
                ),
            )
        },
        command_result={
            "s3": CommandResult(
                argv=("pytest",), cwd=".", return_code=0, started_at="t1", completed_at="t2", stdout="1 passed", stderr=""
            )
        },
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_SUCCESS
    captured = capsys.readouterr()
    assert "Run completed successfully" in captured.out
    assert "tests/test_converter.py" in captured.out
    assert "pytest -- passed" in captured.out
    assert "run-abc123" in captured.out
    assert "Traceback" not in captured.out


def test_start_execution_failure_reports_failed_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.FAILED},
        error_message="Command exited with code 1.",
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_EXECUTION_FAILED
    captured = capsys.readouterr()
    assert "Run failed" in captured.out
    assert "Command exited with code 1" in captured.out


def test_start_cancellation_reports_cancelled_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.CANCELLED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.CANCELLED},
        error_message="Run cancelled by user.",
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_CANCELLED
    captured = capsys.readouterr()
    assert "Run was cancelled" in captured.out


def test_start_rollback_failure_reports_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import FileApplicationStatus, FileChangeRecord, RollbackStatus, RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.FAILED},
        error_message="Command failed. ROLLBACK INCOMPLETE.",
        file_changes={
            "s2": (
                FileChangeRecord(
                    relative_path="tests/test_converter.py",
                    operation="edit",
                    existed_before=True,
                    application_status=FileApplicationStatus.APPLIED,
                    rollback_status=RollbackStatus.FAILED,
                ),
            )
        },
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_ROLLBACK_FAILED
    captured = capsys.readouterr()
    out_lower = captured.out.lower()
    assert "automatic restoration was incomplete" in out_lower
    assert "manual attention required" in out_lower
    assert "tests/test_converter.py" in captured.out


def test_start_failed_run_with_successful_rollback_reports_restored(
    initialized_project: Path, capsys, monkeypatch
):
    """After a successful rollback, the CLI must say the project was
    restored -- never leave "Files changed:" standing, which would
    misleadingly imply the failed run left the project modified.
    """
    from orch.run_model import FileApplicationStatus, FileChangeRecord, RollbackStatus, RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.FAILED},
        error_message="Command failed.",
        file_changes={
            "s1": (
                FileChangeRecord(
                    relative_path="tests/test_converter.py",
                    operation="edit",
                    existed_before=True,
                    application_status=FileApplicationStatus.APPLIED,
                    rollback_status=RollbackStatus.COMPLETED,
                ),
            )
        },
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_EXECUTION_FAILED
    captured = capsys.readouterr()
    out_lower = captured.out.lower()
    assert "project changes were restored" in out_lower
    assert "files restored" in out_lower
    assert "tests/test_converter.py" in captured.out
    assert "files changed:" not in out_lower
    assert "restoration was incomplete" not in out_lower


def test_start_failed_run_with_no_mutation_reports_no_files_modified(
    initialized_project: Path, capsys, monkeypatch
):
    from orch.run_model import RunStatus, StepStatus

    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s3": StepStatus.FAILED},
        error_message="Command exited with code 1.",
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_EXECUTION_FAILED
    captured = capsys.readouterr()
    out_lower = captured.out.lower()
    assert "no project files were modified" in out_lower
    assert "files restored" not in out_lower
    assert "manual attention required" not in out_lower


def test_start_command_failure_surfaces_bounded_stdout_diagnostic(
    initialized_project: Path, capsys, monkeypatch
):
    """Regression test for the real smoke-test run: a failing pytest
    invocation's actual diagnostic (in `CommandResult.stdout`) must reach
    the CLI without requiring the user to open the saved RunRecord JSON.
    """
    from orch.run_model import CommandResult, RunStatus, StepStatus

    stdout = (
        "collecting...\n"
        "ImportError while importing test module 'tests/test_converter.py'.\n"
        "ModuleNotFoundError: No module named 'src'\n"
        "1 error in 0.12s\n"
    )
    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s3": StepStatus.FAILED},
        error_message="Command ['pytest'] exited with code 2.",
        command_result={
            "s3": CommandResult(
                argv=("pytest",),
                cwd=".",
                return_code=2,
                started_at="t1",
                completed_at="t2",
                stdout=stdout,
                stderr="",
            )
        },
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_EXECUTION_FAILED
    captured = capsys.readouterr()
    assert "ModuleNotFoundError: No module named 'src'" in captured.out
    assert "Command ['pytest'] exited with code 2." in captured.out
    assert "Traceback" not in captured.out


def test_start_command_failure_diagnostic_is_bounded(initialized_project: Path, capsys, monkeypatch):
    """A runaway amount of captured stdout must never be dumped whole into
    the CLI -- only a bounded tail, with truncation clearly marked.
    """
    from orch.run_model import CommandResult, RunStatus, StepStatus

    huge_stdout = "\n".join(f"line {i}" for i in range(5000))
    run = _run_record(
        status=RunStatus.FAILED,
        step_statuses={"s3": StepStatus.FAILED},
        error_message="Command ['pytest'] exited with code 1.",
        command_result={
            "s3": CommandResult(
                argv=("pytest",),
                cwd=".",
                return_code=1,
                started_at="t1",
                completed_at="t2",
                stdout=huge_stdout,
                stderr="",
            )
        },
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_EXECUTION_FAILED
    captured = capsys.readouterr()
    assert len(captured.out) < len(huge_stdout)
    assert "line 4999" in captured.out  # the tail (most recent output) is kept
    assert "line 0" not in captured.out  # the head is dropped
    assert "truncated" in captured.out.lower()


def test_start_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import PlanNotFoundError

    def _raise(target, plan_id, **k):
        raise PlanNotFoundError(f"No saved plan with ID '{plan_id}'.")

    monkeypatch.setattr(cli, "start_run", _raise)

    exit_code = main(["start", str(initialized_project), "missing-plan"])

    assert exit_code == cli.EXIT_START_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# orch recover
# ---------------------------------------------------------------------------


def _recovery_outcome(
    *,
    attempted: bool,
    run=None,
    refusals=(),
    recovered_paths=(),
    already_resolved_paths=(),
    manual_attention_paths=(),
    lock_released=False,
    message="",
):
    from orch.crash_recovery import RecoveryEligibility, RecoveryOutcome

    return RecoveryOutcome(
        attempted=attempted,
        eligibility=RecoveryEligibility(run=run, refusals=refusals),
        run=run,
        recovered_paths=recovered_paths,
        already_resolved_paths=already_resolved_paths,
        manual_attention_paths=manual_attention_paths,
        lock_released=lock_released,
        message=message,
    )


def test_recover_two_arg_form_path_then_run_id(initialized_project: Path, monkeypatch):
    from orch.run_model import RunStatus

    received: dict[str, object] = {}

    def _fake_recover_run(target, run_id, **kwargs):
        received["target"] = target
        received["run_id"] = run_id
        run = _run_record(status=RunStatus.FAILED, step_statuses={})
        return _recovery_outcome(attempted=True, run=run, recovered_paths=("a.py",))

    monkeypatch.setattr(cli, "recover_run", _fake_recover_run)

    exit_code = main(["recover", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RECOVER_SUCCEEDED
    assert str(received["target"]) == str(initialized_project)
    assert received["run_id"] == "run-abc123"


def test_recover_one_arg_form_uses_cwd(initialized_project: Path, monkeypatch):
    from orch.run_model import RunStatus

    monkeypatch.chdir(initialized_project)
    run = _run_record(status=RunStatus.FAILED, step_statuses={})
    monkeypatch.setattr(
        cli, "recover_run", lambda target, run_id, **k: _recovery_outcome(attempted=True, run=run)
    )

    exit_code = main(["recover", "run-abc123"])

    assert exit_code == cli.EXIT_RECOVER_NOT_NEEDED


def test_recover_refusal_exits_with_refused_code_and_no_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.crash_recovery import RecoveryRefusal, RecoveryRefusalCode

    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=False,
            refusals=(RecoveryRefusal(RecoveryRefusalCode.RUN_NOT_FOUND, "No saved run with ID 'missing'."),),
        ),
    )

    exit_code = main(["recover", str(initialized_project), "missing"])

    assert exit_code == cli.EXIT_RECOVER_REFUSED
    captured = capsys.readouterr()
    assert "recovery refused" in captured.out.lower()
    assert "no files were changed" in captured.out.lower()
    assert "No saved run with ID 'missing'" in captured.out
    assert "Traceback" not in captured.out


def test_recover_success_reports_succeeded_exit_code_and_restored_files(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import RunStatus, StepStatus

    run = _run_record(status=RunStatus.FAILED, step_statuses={"s2": StepStatus.FAILED}, error_message="Execution was interrupted.")
    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=True, run=run, recovered_paths=("tests/test_converter.py",), lock_released=True
        ),
    )

    exit_code = main(["recover", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RECOVER_SUCCEEDED
    captured = capsys.readouterr()
    assert "Restored tests/test_converter.py" in captured.out
    assert "Project restored" in captured.out
    assert "Execution lock released" in captured.out
    assert "remains failed/interrupted" in captured.out
    assert "Traceback" not in captured.out


def test_recover_not_needed_when_nothing_to_do(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import RunStatus

    run = _run_record(status=RunStatus.SUCCEEDED, step_statuses={})
    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=True, run=run, message="Run already succeeded; its changes were retained, not rolled back."
        ),
    )

    exit_code = main(["recover", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RECOVER_NOT_NEEDED
    captured = capsys.readouterr()
    assert "No project file recovery was needed" in captured.out
    assert "succeeded; its changes remain in place" in captured.out


def test_recover_incomplete_reports_manual_attention_and_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.run_model import RunStatus, StepStatus

    run = _run_record(status=RunStatus.FAILED, step_statuses={"s2": StepStatus.FAILED})
    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=True,
            run=run,
            recovered_paths=("a.py",),
            manual_attention_paths=("b.py",),
            lock_released=False,
        ),
    )

    exit_code = main(["recover", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RECOVER_INCOMPLETE
    captured = capsys.readouterr()
    assert "Restored a.py" in captured.out
    assert "Could not safely restore b.py" in captured.out
    assert "Manual attention required" in captured.out
    assert "will not start another run" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_recover_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import RunNotFoundError

    def _raise(target, run_id, **k):
        raise RunNotFoundError(f"No saved run with ID '{run_id}'.")

    monkeypatch.setattr(cli, "recover_run", _raise)

    exit_code = main(["recover", str(initialized_project), "missing-run"])

    assert exit_code == cli.EXIT_RECOVER_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_recover_refuses_with_clear_message_when_owner_process_is_alive(
    initialized_project: Path, capsys, monkeypatch
):
    from orch.crash_recovery import RecoveryRefusal, RecoveryRefusalCode

    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=False,
            refusals=(
                RecoveryRefusal(
                    RecoveryRefusalCode.OWNER_PROCESS_ALIVE,
                    "Run 'abc123' is still owned by an active Orch process (process 4242). "
                    "Refusing recovery -- no files were changed.",
                ),
            ),
        ),
    )

    exit_code = main(["recover", str(initialized_project), "abc123"])

    assert exit_code == cli.EXIT_RECOVER_REFUSED
    captured = capsys.readouterr()
    assert "still owned by an active Orch process" in captured.out
    assert "no files were changed" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_recover_refuses_with_clear_message_for_concurrent_recovery(initialized_project: Path, capsys, monkeypatch):
    from orch.crash_recovery import RecoveryRefusal, RecoveryRefusalCode

    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=False,
            refusals=(
                RecoveryRefusal(
                    RecoveryRefusalCode.RECOVERY_ALREADY_IN_PROGRESS,
                    "Another Orch recovery is already in progress for this project (process 4243, "
                    "recovering run 'abc123').",
                ),
            ),
        ),
    )

    exit_code = main(["recover", str(initialized_project), "abc123"])

    assert exit_code == cli.EXIT_RECOVER_REFUSED
    captured = capsys.readouterr()
    assert "already in progress" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_recover_refuses_with_clear_message_when_owner_liveness_is_unknown(
    initialized_project: Path, capsys, monkeypatch
):
    from orch.crash_recovery import RecoveryRefusal, RecoveryRefusalCode

    monkeypatch.setattr(
        cli,
        "recover_run",
        lambda target, run_id, **k: _recovery_outcome(
            attempted=False,
            refusals=(
                RecoveryRefusal(
                    RecoveryRefusalCode.OWNER_LIVENESS_UNKNOWN,
                    "Orch could not determine whether the process that owns run 'abc123' "
                    "(process 4242 on host 'other-machine') has stopped. Refusing automatic recovery "
                    "rather than act underneath a possibly still-active execution.",
                ),
            ),
        ),
    )

    exit_code = main(["recover", str(initialized_project), "abc123"])

    assert exit_code == cli.EXIT_RECOVER_REFUSED
    captured = capsys.readouterr()
    assert "could not determine whether the process" in captured.out.lower()
    assert "no files were changed" in captured.out.lower()


# ---------------------------------------------------------------------------
# orch start pausing for approval
# ---------------------------------------------------------------------------


def test_start_pause_shows_approval_details_and_waiting_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.approval_model import ApprovalRequest, ApprovalStatus
    from orch.run_model import RunStatus, StepStatus

    approval = ApprovalRequest(
        approval_id="appr-1", run_id="run-abc123", plan_id="plan-1", step_id="s2", action_type="edit_file",
        targets=("config/legacy.json",), command_spec=None,
        reason="This action requires human approval.", requested_at="2026-01-01T00:00:02+00:00",
    )
    run = _run_record(
        status=RunStatus.WAITING_FOR_APPROVAL,
        step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.WAITING_FOR_APPROVAL, "s3": StepStatus.PENDING},
        current_step_id="s2",
        approval_ids={"s2": "appr-1"},
        approval_requests=(approval,),
    )
    monkeypatch.setattr(cli, "start_run", lambda target, plan_id, **k: _start_outcome(started=True, run=run))

    exit_code = main(["start", str(initialized_project), "plan-1"])

    assert exit_code == cli.EXIT_START_WAITING_FOR_APPROVAL
    captured = capsys.readouterr()
    assert "Approval required" in captured.out
    assert "This action requires human approval." in captured.out
    assert "config/legacy.json" in captured.out
    assert "orch approve run-abc123" in captured.out
    assert "orch reject run-abc123" in captured.out
    assert "Traceback" not in captured.out


# ---------------------------------------------------------------------------
# orch approve
# ---------------------------------------------------------------------------


def _approval_outcome(*, decided: bool, already_decided: bool = False, refusals=(), run=None, approval=None):
    from orch.executor import ApprovalDecisionOutcome

    return ApprovalDecisionOutcome(decided=decided, already_decided=already_decided, refusals=refusals, run=run, approval=approval)


def test_approve_two_arg_form_path_then_run_id(initialized_project: Path, monkeypatch):
    received: dict[str, object] = {}

    def _fake_approve_run(target, run_id, **kwargs):
        received["target"] = target
        received["run_id"] = run_id
        received["note"] = kwargs.get("note")
        return _approval_outcome(decided=True, run=_run_record(status=RunStatus.WAITING_FOR_APPROVAL, step_statuses={}))

    monkeypatch.setattr(cli, "approve_run", _fake_approve_run)

    exit_code = main(["approve", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_APPROVE_RECORDED
    assert str(received["target"]) == str(initialized_project)
    assert received["run_id"] == "run-abc123"
    assert received["note"] is None


def test_approve_one_arg_form_uses_cwd(initialized_project: Path, monkeypatch):
    monkeypatch.chdir(initialized_project)
    monkeypatch.setattr(
        cli, "approve_run",
        lambda target, run_id, **k: _approval_outcome(decided=True, run=_run_record(status=RunStatus.WAITING_FOR_APPROVAL, step_statuses={})),
    )

    exit_code = main(["approve", "run-abc123"])

    assert exit_code == cli.EXIT_APPROVE_RECORDED


def test_approve_with_note_passes_it_through(initialized_project: Path, monkeypatch):
    received: dict[str, object] = {}

    def _fake_approve_run(target, run_id, **kwargs):
        received["note"] = kwargs.get("note")
        return _approval_outcome(decided=True, run=_run_record(status=RunStatus.WAITING_FOR_APPROVAL, step_statuses={}))

    monkeypatch.setattr(cli, "approve_run", _fake_approve_run)

    main(["approve", str(initialized_project), "run-abc123", "--note", "looks fine"])

    assert received["note"] == "looks fine"


def test_approve_recorded_shows_resume_hint(initialized_project: Path, capsys, monkeypatch):
    run = _run_record(status=RunStatus.WAITING_FOR_APPROVAL, step_statuses={})
    monkeypatch.setattr(cli, "approve_run", lambda target, run_id, **k: _approval_outcome(decided=True, run=run))

    exit_code = main(["approve", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_APPROVE_RECORDED
    captured = capsys.readouterr()
    assert "Approval recorded" in captured.out
    assert "orch resume run-abc123" in captured.out
    assert "Traceback" not in captured.out


def test_approve_already_decided_reports_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.approval_model import ApprovalRequest, ApprovalStatus

    approval = ApprovalRequest(
        approval_id="appr-1", run_id="run-abc123", plan_id="plan-1", step_id="s2", action_type="edit_file",
        targets=(), command_spec=None, reason="r", requested_at="2026-01-01T00:00:00+00:00",
        status=ApprovalStatus.APPROVED, decided_at="2026-01-01T00:00:05+00:00",
    )
    run = _run_record(status=RunStatus.WAITING_FOR_APPROVAL, step_statuses={})
    monkeypatch.setattr(
        cli, "approve_run", lambda target, run_id, **k: _approval_outcome(decided=False, already_decided=True, run=run, approval=approval)
    )

    exit_code = main(["approve", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_APPROVE_ALREADY_DECIDED
    captured = capsys.readouterr()
    assert "already approved" in captured.out.lower()


def test_approve_refused_exit_code_and_no_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.executor import ApprovalDecisionRefusal, ApprovalDecisionRefusalCode

    monkeypatch.setattr(
        cli, "approve_run",
        lambda target, run_id, **k: _approval_outcome(
            decided=False,
            refusals=(ApprovalDecisionRefusal(ApprovalDecisionRefusalCode.RUN_NOT_FOUND, "No saved run with ID 'missing'."),),
        ),
    )

    exit_code = main(["approve", str(initialized_project), "missing"])

    assert exit_code == cli.EXIT_APPROVE_REFUSED
    captured = capsys.readouterr()
    assert "refused" in captured.out.lower()
    assert "No saved run with ID 'missing'" in captured.out
    assert "Traceback" not in captured.out


def test_approve_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import RunNotFoundError

    def _raise(target, run_id, **k):
        raise RunNotFoundError(f"No saved run with ID '{run_id}'.")

    monkeypatch.setattr(cli, "approve_run", _raise)

    exit_code = main(["approve", str(initialized_project), "missing-run"])

    assert exit_code == cli.EXIT_APPROVE_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# orch reject
# ---------------------------------------------------------------------------


def _rejection_outcome(
    *, rejected: bool, already_decided: bool = False, refusals=(), run=None, approval=None,
    rolled_back_paths=(), manual_attention_paths=(), lock_released=False,
):
    from orch.executor import RejectionOutcome

    return RejectionOutcome(
        rejected=rejected, already_decided=already_decided, refusals=refusals, run=run, approval=approval,
        rolled_back_paths=rolled_back_paths, manual_attention_paths=manual_attention_paths, lock_released=lock_released,
    )


def test_reject_completed_reports_completed_exit_code(initialized_project: Path, capsys, monkeypatch):
    run = _run_record(status=RunStatus.CANCELLED, step_statuses={})
    monkeypatch.setattr(
        cli, "reject_run",
        lambda target, run_id, **k: _rejection_outcome(rejected=True, run=run, rolled_back_paths=("a.py",), lock_released=True),
    )

    exit_code = main(["reject", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_REJECT_COMPLETED
    captured = capsys.readouterr()
    assert "Approval rejected" in captured.out
    assert "restored" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_reject_incomplete_rollback_reports_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    run = _run_record(status=RunStatus.CANCELLED, step_statuses={})
    monkeypatch.setattr(
        cli, "reject_run",
        lambda target, run_id, **k: _rejection_outcome(rejected=True, run=run, manual_attention_paths=("b.py",), lock_released=False),
    )

    exit_code = main(["reject", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_REJECT_INCOMPLETE_ROLLBACK
    captured = capsys.readouterr()
    assert "manual attention" in captured.out.lower()
    assert "will not start another run" in captured.out.lower()


def test_reject_already_decided_reports_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    run = _run_record(status=RunStatus.CANCELLED, step_statuses={})
    monkeypatch.setattr(
        cli, "reject_run", lambda target, run_id, **k: _rejection_outcome(rejected=False, already_decided=True, run=run)
    )

    exit_code = main(["reject", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_REJECT_ALREADY_DECIDED
    captured = capsys.readouterr()
    assert "already rejected" in captured.out.lower()


def test_reject_refused_exit_code_and_no_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.executor import ApprovalDecisionRefusal, ApprovalDecisionRefusalCode

    monkeypatch.setattr(
        cli, "reject_run",
        lambda target, run_id, **k: _rejection_outcome(
            rejected=False,
            refusals=(ApprovalDecisionRefusal(ApprovalDecisionRefusalCode.NOT_WAITING_FOR_APPROVAL, "Run is not waiting."),),
        ),
    )

    exit_code = main(["reject", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_REJECT_REFUSED
    captured = capsys.readouterr()
    assert "refused" in captured.out.lower()
    assert "Traceback" not in captured.out


def test_reject_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import RunNotFoundError

    def _raise(target, run_id, **k):
        raise RunNotFoundError(f"No saved run with ID '{run_id}'.")

    monkeypatch.setattr(cli, "reject_run", _raise)

    exit_code = main(["reject", str(initialized_project), "missing-run"])

    assert exit_code == cli.EXIT_REJECT_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# orch resume
# ---------------------------------------------------------------------------


def _resume_outcome(*, resumed: bool, run=None, refusals=()):
    from orch.executor import ResumeOutcome

    return ResumeOutcome(resumed=resumed, refusals=refusals, run=run)


def test_resume_two_arg_form_path_then_run_id(initialized_project: Path, monkeypatch):
    received: dict[str, object] = {}

    def _fake_resume_run(target, run_id, **kwargs):
        received["target"] = target
        received["run_id"] = run_id
        run = _run_record(status=RunStatus.SUCCEEDED, step_statuses={})
        return _resume_outcome(resumed=True, run=run)

    monkeypatch.setattr(cli, "resume_run", _fake_resume_run)

    exit_code = main(["resume", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RESUME_SUCCEEDED
    assert str(received["target"]) == str(initialized_project)
    assert received["run_id"] == "run-abc123"


def test_resume_one_arg_form_uses_cwd(initialized_project: Path, monkeypatch):
    monkeypatch.chdir(initialized_project)
    monkeypatch.setattr(
        cli, "resume_run",
        lambda target, run_id, **k: _resume_outcome(resumed=True, run=_run_record(status=RunStatus.SUCCEEDED, step_statuses={})),
    )

    exit_code = main(["resume", "run-abc123"])

    assert exit_code == cli.EXIT_RESUME_SUCCEEDED


def test_resume_succeeded_exit_code(initialized_project: Path, capsys, monkeypatch):
    run = _run_record(status=RunStatus.SUCCEEDED, step_statuses={"s1": StepStatus.SUCCEEDED, "s2": StepStatus.SUCCEEDED})
    monkeypatch.setattr(cli, "resume_run", lambda target, run_id, **k: _resume_outcome(resumed=True, run=run))

    exit_code = main(["resume", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RESUME_SUCCEEDED
    captured = capsys.readouterr()
    assert "Run completed successfully" in captured.out


def test_resume_paused_again_reports_distinct_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.approval_model import ApprovalRequest

    approval = ApprovalRequest(
        approval_id="appr-2", run_id="run-abc123", plan_id="plan-1", step_id="s4", action_type="delete_file",
        targets=("src/generated.py",), command_spec=None, reason="requires approval",
        requested_at="2026-01-01T00:00:02+00:00",
    )
    run = _run_record(
        status=RunStatus.WAITING_FOR_APPROVAL,
        step_statuses={"s2": StepStatus.SUCCEEDED, "s4": StepStatus.WAITING_FOR_APPROVAL},
        current_step_id="s4",
        approval_ids={"s4": "appr-2"},
        approval_requests=(approval,),
    )
    monkeypatch.setattr(cli, "resume_run", lambda target, run_id, **k: _resume_outcome(resumed=True, run=run))

    exit_code = main(["resume", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RESUME_PAUSED_AGAIN
    captured = capsys.readouterr()
    assert "Approval required" in captured.out
    assert "orch approve run-abc123" in captured.out


def test_resume_refused_exit_code_and_no_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.executor import ResumeRefusal, ResumeRefusalCode

    monkeypatch.setattr(
        cli, "resume_run",
        lambda target, run_id, **k: _resume_outcome(
            resumed=False,
            refusals=(ResumeRefusal(ResumeRefusalCode.PAUSE_FINGERPRINT_CHANGED, "The project changed while waiting."),),
        ),
    )

    exit_code = main(["resume", str(initialized_project), "run-abc123"])

    assert exit_code == cli.EXIT_RESUME_REFUSED
    captured = capsys.readouterr()
    assert "refused" in captured.out.lower()
    assert "The project changed while waiting." in captured.out
    assert "Traceback" not in captured.out


def test_resume_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import RunNotFoundError

    def _raise(target, run_id, **k):
        raise RunNotFoundError(f"No saved run with ID '{run_id}'.")

    monkeypatch.setattr(cli, "resume_run", _raise)

    exit_code = main(["resume", str(initialized_project), "missing-run"])

    assert exit_code == cli.EXIT_RESUME_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
    assert "Traceback" not in captured.out


# ---------------------------------------------------------------------------
# orch orchestrate
# ---------------------------------------------------------------------------


def _orchestration_session(**overrides):
    from orch.manager_decision import ManagerDecision, ManagerDecisionType
    from orch.orchestration_session import OrchestrationStatus, new_orchestration_session
    import dataclasses

    session = new_orchestration_session(project_name="myproject", project_root="/tmp/myproject", original_goal="Add authentication tests")
    fields = dict(status=OrchestrationStatus.CYCLE_COMPLETE)
    fields.update(overrides)
    return dataclasses.replace(session, **fields)


def test_orchestrate_two_arg_form_path_then_goal(initialized_project: Path, monkeypatch):
    captured_args = {}

    def _fake(target, goal, **k):
        captured_args["target"] = target
        captured_args["goal"] = goal
        return _orchestration_session()

    monkeypatch.setattr(cli, "run_orchestration_cycle", _fake)

    exit_code = main(["orchestrate", str(initialized_project), "Add authentication tests"])

    assert exit_code == cli.EXIT_ORCHESTRATE_CYCLE_COMPLETE
    assert captured_args["goal"] == "Add authentication tests"


def test_orchestrate_one_arg_form_uses_cwd(initialized_project: Path, monkeypatch):
    monkeypatch.chdir(initialized_project)
    monkeypatch.setattr(cli, "run_orchestration_cycle", lambda target, goal, **k: _orchestration_session())

    exit_code = main(["orchestrate", "Add authentication tests"])

    assert exit_code == cli.EXIT_ORCHESTRATE_CYCLE_COMPLETE


def test_orchestrate_goal_already_complete_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestration_session import OrchestrationStatus

    monkeypatch.setattr(
        cli, "run_orchestration_cycle",
        lambda target, goal, **k: _orchestration_session(status=OrchestrationStatus.GOAL_ALREADY_COMPLETE),
    )

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_ORCHESTRATE_GOAL_ALREADY_COMPLETE
    captured = capsys.readouterr()
    assert "already complete" in captured.out.lower()


def test_orchestrate_awaiting_human_input_never_implies_continuation(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestration_session import OrchestrationStatus

    monkeypatch.setattr(
        cli, "run_orchestration_cycle",
        lambda target, goal, **k: _orchestration_session(status=OrchestrationStatus.AWAITING_HUMAN_INPUT, human_questions=("Which provider?",)),
    )

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_ORCHESTRATE_AWAITING_HUMAN_INPUT
    captured = capsys.readouterr()
    assert "Which provider?" in captured.out
    assert "no answer was fabricated" in captured.out.lower()
    assert "Automatic next-iteration" not in captured.out  # this branch returns before that line


def test_orchestrate_waiting_for_approval_shows_approve_reject_commands(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestration_session import OrchestrationStatus

    monkeypatch.setattr(
        cli, "run_orchestration_cycle",
        lambda target, goal, **k: _orchestration_session(
            status=OrchestrationStatus.WAITING_FOR_APPROVAL, pending_run_id="run-123", pending_approval_id="approval-456"
        ),
    )

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_ORCHESTRATE_WAITING_FOR_APPROVAL
    captured = capsys.readouterr()
    assert "orch approve run-123" in captured.out
    assert "orch reject run-123" in captured.out
    assert "orch orchestrate-resume" in captured.out


def test_orchestrate_cycle_complete_never_implies_second_iteration_ran(initialized_project: Path, capsys, monkeypatch):
    from orch.manager_decision import ManagerDecision, ManagerDecisionType
    from orch.worker_result import WorkerResult, WorkerResultKind

    decision1 = ManagerDecision(decision_type=ManagerDecisionType.DELEGATE_TASK, summary="delegating", task_id="t1", objective="Add tests", instructions="do it")
    decision2 = ManagerDecision(decision_type=ManagerDecisionType.DELEGATE_TASK, summary="need more", task_id="t2", objective="Add invalid-token coverage", instructions="do more")
    session = _orchestration_session(
        manager_decisions=(decision1, decision2),
        worker_results=(WorkerResult(task_id="t1", kind=WorkerResultKind.PROPOSED_PLAN, provider_name="claude", plan_id="p1"),),
        run_ids=("run-1",),
        plan_ids=("p1",),
    )
    monkeypatch.setattr(cli, "run_orchestration_cycle", lambda target, goal, **k: session)

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_ORCHESTRATE_CYCLE_COMPLETE
    captured = capsys.readouterr()
    assert "Add invalid-token coverage" in captured.out
    assert "Orchestration completed." in captured.out
    assert "No further automatic iteration will occur." in captured.out


def test_orchestrate_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import ProjectNotInitializedError

    def _raise(target, goal, **k):
        raise ProjectNotInitializedError("not initialized")

    monkeypatch.setattr(cli, "run_orchestration_cycle", _raise)

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_GENERAL_ERROR
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_orchestrate_max_iterations_flag_is_passed_through(initialized_project: Path, monkeypatch):
    captured_kwargs = {}

    def _fake(target, goal, **k):
        captured_kwargs.update(k)
        return _orchestration_session()

    monkeypatch.setattr(cli, "run_orchestration_cycle", _fake)

    exit_code = main(["orchestrate", str(initialized_project), "goal", "--max-iterations", "3"])

    assert exit_code == cli.EXIT_ORCHESTRATE_CYCLE_COMPLETE
    assert captured_kwargs["max_iterations"] == 3


def test_orchestrate_waiting_for_provider_shows_resume_command(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestration_session import OrchestrationStatus, ProviderWaitInfo

    monkeypatch.setattr(
        cli, "run_orchestration_cycle",
        lambda target, goal, **k: _orchestration_session(
            status=OrchestrationStatus.WAITING_FOR_PROVIDER,
            pending_provider_wait=ProviderWaitInfo(role="manager", provider="openai", invocation_type="analyze_goal", status="usage_limited", reason="included usage exhausted"),
        ),
    )

    exit_code = main(["orchestrate", str(initialized_project), "goal"])

    assert exit_code == cli.EXIT_ORCHESTRATE_WAITING_FOR_PROVIDER
    captured = capsys.readouterr()
    assert "included usage exhausted" in captured.out
    assert "orch orchestrate-resume" in captured.out


# ---------------------------------------------------------------------------
# orch orchestrate-resume
# ---------------------------------------------------------------------------


def test_orchestrate_resume_two_arg_form(initialized_project: Path, monkeypatch):
    from orch.orchestrator import ResumeOrchestrationOutcome

    captured_args = {}

    def _fake(target, orchestration_id, **k):
        captured_args["target"] = target
        captured_args["orchestration_id"] = orchestration_id
        return ResumeOrchestrationOutcome(resumed=True, refusals=(), session=_orchestration_session())

    monkeypatch.setattr(cli, "resume_orchestration_cycle", _fake)

    exit_code = main(["orchestrate-resume", str(initialized_project), "orch-123"])

    assert exit_code == cli.EXIT_ORCHESTRATE_CYCLE_COMPLETE
    assert captured_args["orchestration_id"] == "orch-123"


def test_orchestrate_resume_refusal_exit_code_and_message(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestrator import OrchestrationRefusal, OrchestrationRefusalCode, ResumeOrchestrationOutcome

    monkeypatch.setattr(
        cli, "resume_orchestration_cycle",
        lambda target, orchestration_id, **k: ResumeOrchestrationOutcome(
            resumed=False, refusals=(OrchestrationRefusal(OrchestrationRefusalCode.NOT_RESUMABLE, "not resumable"),), session=None,
        ),
    )

    exit_code = main(["orchestrate-resume", str(initialized_project), "orch-123"])

    assert exit_code == cli.EXIT_ORCHESTRATE_RESUME_REFUSED
    captured = capsys.readouterr()
    assert "not resumable" in captured.out
    assert "Traceback" not in captured.out


def test_orchestrate_resume_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import OrchestrationNotFoundError

    def _raise(target, orchestration_id, **k):
        raise OrchestrationNotFoundError("no such session")

    monkeypatch.setattr(cli, "resume_orchestration_cycle", _raise)

    exit_code = main(["orchestrate-resume", str(initialized_project), "missing"])

    assert exit_code == cli.EXIT_ORCHESTRATE_RESUME_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# orch orchestrate-answer
# ---------------------------------------------------------------------------


def test_orchestrate_answer_records_and_shows_resume_command(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestrator import SubmitAnswersOutcome

    captured_args = {}

    def _fake(target, orchestration_id, answers, **k):
        captured_args["orchestration_id"] = orchestration_id
        captured_args["answers"] = answers
        return SubmitAnswersOutcome(recorded=True, refusals=(), session=_orchestration_session())

    monkeypatch.setattr(cli, "submit_human_answers", _fake)

    exit_code = main(["orchestrate-answer", str(initialized_project), "orch-123", "--answer", "OAuth2", "--answer", "Postgres"])

    assert exit_code == cli.EXIT_ORCHESTRATE_ANSWER_RECORDED
    assert captured_args["orchestration_id"] == "orch-123"
    assert captured_args["answers"] == ["OAuth2", "Postgres"]
    captured = capsys.readouterr()
    assert "recorded" in captured.out.lower()
    assert "orch orchestrate-resume" in captured.out


def test_orchestrate_answer_refusal_exit_code(initialized_project: Path, capsys, monkeypatch):
    from orch.orchestrator import OrchestrationRefusal, OrchestrationRefusalCode, SubmitAnswersOutcome

    monkeypatch.setattr(
        cli, "submit_human_answers",
        lambda target, orchestration_id, answers, **k: SubmitAnswersOutcome(
            recorded=False, refusals=(OrchestrationRefusal(OrchestrationRefusalCode.ANSWER_COUNT_MISMATCH, "count mismatch"),), session=None,
        ),
    )

    exit_code = main(["orchestrate-answer", str(initialized_project), "orch-123", "--answer", "x"])

    assert exit_code == cli.EXIT_ORCHESTRATE_ANSWER_REFUSED
    captured = capsys.readouterr()
    assert "count mismatch" in captured.out
    assert "Traceback" not in captured.out


def test_orchestrate_answer_never_raises_orch_error_as_traceback(initialized_project: Path, capsys, monkeypatch):
    from orch.errors import OrchestrationNotFoundError

    def _raise(target, orchestration_id, answers, **k):
        raise OrchestrationNotFoundError("no such session")

    monkeypatch.setattr(cli, "submit_human_answers", _raise)

    exit_code = main(["orchestrate-answer", str(initialized_project), "missing", "--answer", "x"])

    assert exit_code == cli.EXIT_ORCHESTRATE_ANSWER_REFUSED
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
