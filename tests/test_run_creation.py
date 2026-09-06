from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orch.command_spec import CommandSpec
from orch.errors import RunNotEligibleError
from orch.execution_preflight import ExecutionPreflight, compute_execution_preflight
from orch.plan_model import parse_project_plan, parse_project_plan_v1
from orch.project_finalize import finalize_project_initialization
from orch.project_planning import finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
from orch.providers.base import AnalysisRequest, AnalysisResponse, PlanRequest, PlanResponse, ProjectAnalyzer, ProviderAvailability, ProviderStatus, ReconciliationRequest
from orch.run_creation import create_run_from_plan
from orch.run_model import RunStatus, StepStatus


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
    )
    finalize_project_initialization(project_root, profile, registry=registry)


class _ScriptedPlanAnalyzer(ProjectAnalyzer):
    def __init__(self, name: str, responses: list[PlanResponse]) -> None:
        self.name = name
        self._responses = list(responses)

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError

    def plan(self, request: PlanRequest) -> PlanResponse:
        return self._responses.pop(0)


def _v2_plan_no_command(goal: str) -> dict:
    return {
        "summary": "Read the converter.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Read converter",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
        ],
    }


def _v1_plan_with_command(goal: str, command: str) -> dict:
    return {
        "summary": "Run the tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Read converter",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "proposed_command": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s2",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "proposed_command": command,
                "rationale": "",
                "depends_on": ["s1"],
            },
        ],
    }


def _v2_plan_with_command(goal: str, *, argv: tuple[str, ...] = ("pytest",), cwd: str = ".") -> dict:
    return {
        "summary": "Run the tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Read converter",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s2",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "command_spec": {"argv": list(argv), "cwd": cwd, "purpose": "Run the test suite."},
                "rationale": "",
                "depends_on": ["s1"],
            },
        ],
    }


def _build_persisted_and_preflight(project_root: Path, registry: ProjectRegistry):
    """The baseline, always-eligible fixture: a v2 plan with no command-bearing step."""
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Run the test suite.")
    plan = parse_project_plan(_v2_plan_no_command(session.goal), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    preflight = compute_execution_preflight(persisted, project_root)
    return persisted, preflight


def _build_persisted_and_preflight_with_v1_command(project_root: Path, registry: ProjectRegistry, *, command: str):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Run the test suite.")
    plan = parse_project_plan_v1(_v1_plan_with_command(session.goal, command), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    preflight = compute_execution_preflight(persisted, project_root)
    return persisted, preflight


def _build_persisted_and_preflight_with_v2_command(
    project_root: Path, registry: ProjectRegistry, *, argv: tuple[str, ...] = ("pytest",), cwd: str = "."
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Run the test suite.")
    plan = parse_project_plan(_v2_plan_with_command(session.goal, argv=argv, cwd=cwd), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    preflight = compute_execution_preflight(persisted, project_root)
    return persisted, preflight


# ---------------------------------------------------------------------------
# Eligible preflight creates a ready RunRecord.
# ---------------------------------------------------------------------------


def test_eligible_preflight_creates_ready_run(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    assert preflight.eligible is True

    run = create_run_from_plan(persisted, preflight)

    assert run.status == RunStatus.READY
    assert run.plan_id == persisted.plan_id
    assert run.project_name == persisted.project_name
    assert run.project_root == persisted.project_root
    assert run.goal == persisted.goal
    assert run.fingerprint_at_start == preflight.current_fingerprint
    assert run.current_step_id is None
    assert run.started_at is None
    assert run.completed_at is None
    assert run.approval_requests == ()


def test_every_step_begins_pending(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    run = create_run_from_plan(persisted, preflight)

    assert len(run.steps) == len(persisted.plan.steps)
    assert all(s.status == StepStatus.PENDING for s in run.steps)
    assert [s.step_id for s in run.steps] == [s.step_id for s in persisted.plan.steps]


def test_step_without_command_has_no_command_spec(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    run = create_run_from_plan(persisted, preflight)

    s1 = next(s for s in run.steps if s.step_id == "s1")
    assert s1.command_spec is None
    assert s1.command_requires_replan is False


def test_created_run_does_not_modify_project_files(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    before = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}

    create_run_from_plan(persisted, preflight)

    after = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}
    assert before == after


def test_pytest_is_never_actually_run_by_run_creation(project_root: Path, registry: ProjectRegistry, monkeypatch):
    """Regression guard for the milestone's hardest safety rule: building a
    RunRecord must never spawn a subprocess.
    """
    import subprocess

    def _boom(*args, **kwargs):
        raise AssertionError("run_creation must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    create_run_from_plan(persisted, preflight)


# ---------------------------------------------------------------------------
# Ineligible preflight cannot create a runnable record.
# ---------------------------------------------------------------------------


def test_ineligible_preflight_raises(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    (project_root / "src" / "converter.py").write_text("def to_celsius(f):\n    return 0\n", encoding="utf-8")
    stale_preflight = compute_execution_preflight(persisted, project_root)
    assert stale_preflight.eligible is False

    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(persisted, stale_preflight)


def test_ineligible_preflight_never_fabricates_a_partial_record(project_root: Path, registry: ProjectRegistry):
    from orch.execution_preflight import PreflightBlocker, PreflightBlockerCode

    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    forged = dataclasses.replace(
        preflight,
        eligible=False,
        blockers=(PreflightBlocker(PreflightBlockerCode.PROJECT_RULES_PRESENT, "forced test block"),),
    )

    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(persisted, forged)


def test_preflight_for_a_different_plan_is_rejected(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight(project_root, registry)
    mismatched = dataclasses.replace(preflight, plan_id="some-other-plan-id")

    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(persisted, mismatched)


# ---------------------------------------------------------------------------
# A v1 command-bearing plan is never eligible, so run creation always
# refuses it -- see orch.execution_preflight's "COMMAND SCHEMA SAFETY".
# No CommandSpec is ever derived from a v1 proposed_command, and this is
# never treated as a special case based on how the string looks.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["pytest", "npm test", "python -m pytest", "pytest && rm -rf /"])
def test_command_bearing_v1_plan_is_never_eligible_for_run_creation(
    project_root: Path, registry: ProjectRegistry, command: str
):
    persisted, preflight = _build_persisted_and_preflight_with_v1_command(project_root, registry, command=command)

    assert preflight.eligible is False
    assert preflight.command_schema_blocks_execution is True

    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(persisted, preflight)


def test_command_bearing_plan_rejection_never_creates_a_partial_run(
    project_root: Path, registry: ProjectRegistry
):
    persisted, preflight = _build_persisted_and_preflight_with_v1_command(project_root, registry, command="pytest")
    try:
        create_run_from_plan(persisted, preflight)
    except RunNotEligibleError:
        pass
    else:
        pytest.fail("expected RunNotEligibleError")


# ---------------------------------------------------------------------------
# A v2 command-bearing plan IS eligible (given a safe cwd), and its already-
# validated, structured CommandSpec is copied verbatim into RunStepState --
# no derivation, no tokenization, no reinterpretation.
# ---------------------------------------------------------------------------


def test_v2_command_bearing_plan_is_eligible_for_run_creation(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight_with_v2_command(project_root, registry)
    assert preflight.eligible is True

    run = create_run_from_plan(persisted, preflight)

    assert run.status == RunStatus.READY
    assert all(s.status == StepStatus.PENDING for s in run.steps)


def test_v2_command_spec_is_copied_verbatim_into_run_step_state(project_root: Path, registry: ProjectRegistry):
    persisted, preflight = _build_persisted_and_preflight_with_v2_command(
        project_root, registry, argv=("python", "-m", "pytest", "-q")
    )
    run = create_run_from_plan(persisted, preflight)

    s2 = next(s for s in run.steps if s.step_id == "s2")
    plan_step = next(s for s in persisted.plan.steps if s.step_id == "s2")
    assert s2.command_spec == plan_step.command_spec
    assert s2.command_spec == CommandSpec(
        argv=("python", "-m", "pytest", "-q"), cwd=".", purpose="Run the test suite."
    )
    assert s2.command_requires_replan is False


def test_v2_command_spec_is_never_tokenized_or_reinterpreted(project_root: Path, registry: ProjectRegistry):
    """The structured argv is copied as-is -- confirms this is a direct
    reference copy, not a round-trip through any string form.
    """
    persisted, preflight = _build_persisted_and_preflight_with_v2_command(
        project_root, registry, argv=("python", "-m", "pytest", "-k", "two words")
    )
    run = create_run_from_plan(persisted, preflight)

    s2 = next(s for s in run.steps if s.step_id == "s2")
    assert s2.command_spec.argv == ("python", "-m", "pytest", "-k", "two words")


def test_v2_plan_with_cwd_escaping_project_is_not_eligible_for_run_creation(
    project_root: Path, registry: ProjectRegistry
):
    persisted, preflight = _build_persisted_and_preflight_with_v2_command(project_root, registry, cwd=".")
    # Simulate a cwd that would resolve outside the project by forging the
    # preflight result (a real escape is covered end-to-end in
    # test_execution_preflight.py's junction-based test).
    forged = dataclasses.replace(preflight, eligible=False, command_cwd_escape_step_ids=("s2",))
    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(persisted, forged)
