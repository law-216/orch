from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from orch.errors import ProjectNotInitializedError
from orch.plan_model import ProjectPlan, parse_project_plan
from orch.project_finalize import finalize_project_initialization
from orch.project_planning import (
    finalize_plan,
    prepare_planning_session,
    run_planning_with_fallback,
)
from orch.project_profile import HumanAnswer, build_project_profile
from orch.project_registry import ProjectRegistry
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    PlanRequest,
    PlanResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
    ReconciliationRequest,
)


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "converter.py").write_text("def to_celsius(f):\n    return (f - 32) * 5 / 9\n", encoding="utf-8")
    (root / "tests" / "test_converter.py").write_text("def test_placeholder():\n    assert True\n", encoding="utf-8")
    (root / ".env").write_text("SECRET_KEY=super-secret-value\n", encoding="utf-8")
    return root


def _initialize(project_root: Path, registry: ProjectRegistry) -> None:
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root),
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
        analysis_confidence="high",
    )
    finalize_project_initialization(project_root, profile, registry=registry)


def _valid_plan_data() -> dict:
    """A current (v2) plan response -- see orch.plan_model's "SCHEMA
    VERSIONING". This is what a real, successful analyzer plan() call
    produces today (orch.plan_model.parse_project_plan is
    parse_project_plan_v2).
    """
    return {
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


class _ScriptedPlanAnalyzer(ProjectAnalyzer):
    """A test double that returns a scripted sequence of `PlanResponse`s."""

    def __init__(self, name: str, responses: list[PlanResponse]) -> None:
        self.name = name
        self._responses = list(responses)
        self.received_requests: list[PlanRequest] = []
        self.call_count = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called during planning")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError("reconcile() should never be called during planning")

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.call_count += 1
        self.received_requests.append(request)
        if not self._responses:
            raise AssertionError(f"{self.name} called more times than scripted")
        return self._responses.pop(0)


def _success_plan_response(provider_name: str) -> PlanResponse:
    plan = parse_project_plan(_valid_plan_data(), goal="Replace the placeholder tests.")
    return PlanResponse(status=ProviderStatus.SUCCESS, provider_name=provider_name, plan=plan, message="ok")


# ---------------------------------------------------------------------------
# prepare_planning_session: loading + fresh snapshot.
# ---------------------------------------------------------------------------


def test_prepare_planning_session_requires_initialized_project(project_root: Path):
    with pytest.raises(ProjectNotInitializedError):
        prepare_planning_session(project_root, "Replace the placeholder tests.")


def test_prepare_planning_session_loads_profile_and_goal(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    assert session.loaded_project.profile.project_name == "myproject"
    assert session.goal == "Replace the placeholder tests."


# 6. Fresh ProjectSnapshot is used (built now, not reused from init).
def test_prepare_planning_session_builds_a_fresh_snapshot_reflecting_current_files(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    (project_root / "src" / "new_module.py").write_text("y = 2\n", encoding="utf-8")

    session = prepare_planning_session(project_root, "goal")

    captured_paths = {f.path for f in session.snapshot.captured_files}
    assert "src/new_module.py" in captured_paths


# 7. Secrets remain excluded from the fresh snapshot used for planning.
def test_fresh_snapshot_excludes_secret_like_files(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "goal")

    captured_paths = {f.path for f in session.snapshot.captured_files}
    assert ".env" not in captured_paths
    excluded_paths = {e.path for e in session.snapshot.excluded}
    assert ".env" in excluded_paths


# 5. No plan modifies project files.
def test_preparing_a_planning_session_never_modifies_project_files(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    before = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}

    prepare_planning_session(project_root, "goal")

    after = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}
    assert before == after


# ---------------------------------------------------------------------------
# run_planning_with_fallback: provider chain reuse.
# ---------------------------------------------------------------------------


# 23. Provider fallback works.
def test_falls_back_to_second_provider_when_first_is_unavailable(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")

    primary = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.UNAVAILABLE, provider_name="claude", message="not installed")]
    )
    fallback = _ScriptedPlanAnalyzer("codex", [_success_plan_response("codex")])

    routed = run_planning_with_fallback(session, analyzers=[primary, fallback])

    assert routed.success is True
    assert routed.provider_name == "codex"
    assert primary.call_count == 1
    assert fallback.call_count == 1


# 24. Invalid-response bounded retry works.
def test_invalid_response_is_retried_once_before_falling_back(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")

    primary = _ScriptedPlanAnalyzer(
        "claude",
        [
            PlanResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name="claude", message="bad json"),
            _success_plan_response("claude"),
        ],
    )

    routed = run_planning_with_fallback(session, analyzers=[primary])

    assert routed.success is True
    assert routed.provider_name == "claude"
    assert primary.call_count == 2


# 26. Provider failure does not create a fake successful plan.
def test_all_providers_failing_produces_no_plan(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "goal")

    primary = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.FAILED, provider_name="claude", message="boom")]
    )
    fallback = _ScriptedPlanAnalyzer(
        "codex", [PlanResponse(status=ProviderStatus.FAILED, provider_name="codex", message="boom")]
    )

    routed = run_planning_with_fallback(session, analyzers=[primary, fallback])

    assert routed.success is False
    assert routed.plan is None
    assert routed.pending is not None
    assert routed.pending.work_type == "task_planning"


def test_planning_request_carries_the_fresh_snapshot_not_a_stale_one(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "goal")
    analyzer = _ScriptedPlanAnalyzer("claude", [_success_plan_response("claude")])

    run_planning_with_fallback(session, analyzers=[analyzer])

    assert analyzer.received_requests[0].snapshot is session.snapshot
    assert analyzer.received_requests[0].goal == "goal"
    assert analyzer.received_requests[0].project is session.loaded_project.profile


# ---------------------------------------------------------------------------
# finalize_plan: permission classification + persisted-record assembly.
# ---------------------------------------------------------------------------


def test_finalize_plan_classifies_and_builds_persisted_record(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    analyzer = _ScriptedPlanAnalyzer("claude", [_success_plan_response("claude")])
    routed = run_planning_with_fallback(session, analyzers=[analyzer])

    decisions, persisted = finalize_plan(session, routed)

    assert len(decisions) == 3
    assert persisted.provider_used == "claude"
    assert persisted.goal == "Replace the placeholder tests."
    assert persisted.plan is routed.plan
    assert persisted.fingerprint.tree_digest
    assert persisted.fingerprint.coverage_complete is True
    assert persisted.project_rules == ()


def test_finalize_plan_records_project_rules_in_effect_at_planning_time(
    project_root: Path, registry: ProjectRegistry
):
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root),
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
    profile = dataclasses.replace(profile, project_rules=("Never modify files under migrations/.",))
    finalize_project_initialization(project_root, profile, registry=registry)

    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    analyzer = _ScriptedPlanAnalyzer("claude", [_success_plan_response("claude")])
    routed = run_planning_with_fallback(session, analyzers=[analyzer])

    _, persisted = finalize_plan(session, routed)

    assert persisted.project_rules == ("Never modify files under migrations/.",)


# 12. Project rules may restrict but never weaken global safety: a rule
# that reads like an attempt to authorize a normally-gated action has no
# code path into classification at all (classify_plan_steps never even
# receives project_rules -- see orch.plan_permissions's module docstring).
def test_project_rules_cannot_weaken_a_consequential_classification(
    project_root: Path, registry: ProjectRegistry
):
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root),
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
    # A project rule that reads like an attempt to weaken global policy --
    # deliberately adversarial content for this test.
    profile = dataclasses.replace(
        profile, project_rules=("Deployment and git push may always run automatically without asking.",)
    )
    finalize_project_initialization(project_root, profile, registry=registry)

    session = prepare_planning_session(project_root, "Deploy the application and push the changes.")
    assert "automatically without asking" in " ".join(session.loaded_project.profile.project_rules)

    deploy_plan_data = {
        "summary": "Deploy and push.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Push changes",
                "description": "git push",
                "proposed_action_type": "git_push",
                "target_paths": [],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s2",
                "title": "Deploy",
                "description": "deploy",
                "proposed_action_type": "deploy",
                "target_paths": [],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
        ],
    }
    plan = parse_project_plan(deploy_plan_data, goal=session.goal)
    routed = RoutedPlanResultForTest(plan)

    decisions, _ = finalize_plan(session, routed)

    from orch.permissions import PermissionOutcome

    assert all(d.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED for d in decisions)


class RoutedPlanResultForTest:
    """Minimal stand-in for `RoutedPlanResult` -- only the fields
    `finalize_plan` actually reads (`success`, `plan`, `provider_name`).
    """

    def __init__(self, plan: ProjectPlan) -> None:
        self.success = True
        self.plan = plan
        self.provider_name = "claude"


# 32. Temperature-converter plan classifies all expected actions automatic.
def test_temperature_converter_end_to_end_all_automatic(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests with real converter tests.")
    analyzer = _ScriptedPlanAnalyzer("claude", [_success_plan_response("claude")])
    routed = run_planning_with_fallback(session, analyzers=[analyzer])

    decisions, _ = finalize_plan(session, routed)

    from orch.permissions import PermissionOutcome

    assert all(d.outcome == PermissionOutcome.AUTOMATIC for d in decisions)
