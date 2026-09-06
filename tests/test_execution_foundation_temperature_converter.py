"""End-to-end execution-foundation tests using the same temperature-converter
fixture project as `tests/test_project_planning.py`'s
`test_temperature_converter_end_to_end_all_automatic`.

Exercises the full foundation pipeline this milestone builds:

    orch init -> orch plan (PersistedPlan, saved + reloaded)
        -> ExecutionPreflight (fresh fingerprint, MATCH, no project rules,
           every step classified AUTOMATIC by current policy, command
           schema safety)
        -> RunRecord (READY, every step PENDING) -- only when eligible
        -> saved run state, reloaded strictly

THREE fixtures are exercised:

    1. A v1 historical plan, whose `run_tests` step carries a v1
       `proposed_command = "pytest"`. Planning, plan loading, the
       fingerprint, and permission classification are all still valid --
       but `ExecutionPreflight` must report the plan as NOT eligible,
       because a v1 `proposed_command` is planning-only text with no
       execution-safe contract (see `orch.execution_preflight`'s "COMMAND
       SCHEMA SAFETY" and `orch.command_spec`'s "SCHEMA-VERSION DECISION").
       `create_run_from_plan` must refuse to build a `RunRecord` for it.
    2. A v1 plan with no command-bearing steps at all, which remains fully
       eligible and produces a READY `RunRecord` -- proving the
       foundation machinery itself is sound; only command-bearing v1
       steps are blocked.
    3. A CURRENT (v2) plan with a `run_tests` step carrying a structured
       `CommandSpec(argv=[trusted_python, "-m", "pytest"], cwd=".")` -- the
       scenario ProjectPlan v2 exists to make execution-ready. This one
       clears EVERY
       foundation-level check, including command-schema readiness, and
       produces a genuine READY `RunRecord` whose step carries the
       already-validated `CommandSpec` verbatim.

No source or test file is ever modified, and no command (in particular
`pytest`) is ever actually run -- everything past `orch plan` remains
inert state construction, exactly as this milestone requires.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from orch.errors import RunNotEligibleError
from orch.execution_preflight import PreflightBlockerCode, compute_execution_preflight
from orch.permissions import PermissionOutcome
from orch.plan_loader import load_plan
from orch.plan_model import PLAN_SCHEMA_VERSION_V3, parse_project_plan, parse_project_plan_v1
from orch.project_finalize import finalize_project_initialization
from orch.project_planning import finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_profile import build_project_profile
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
from orch.run_creation import create_run_from_plan
from orch.run_loader import load_run
from orch.run_model import RunStatus, StepStatus
from orch.run_state import save_run
from orch.snapshot_fingerprint import FingerprintComparison
from orch.state import save_plan


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "temp-converter"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "converter.py").write_text(
        "def to_celsius(fahrenheit):\n    return (fahrenheit - 32) * 5 / 9\n", encoding="utf-8"
    )
    (root / "tests" / "test_converter.py").write_text(
        "def test_placeholder():\n    assert True\n", encoding="utf-8"
    )
    return root


def _initialize(project_root: Path, registry: ProjectRegistry) -> None:
    profile = build_project_profile(
        project_name="temp-converter",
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


class _ScriptedPlanAnalyzer(ProjectAnalyzer):
    def __init__(self, name: str, responses: list[PlanResponse]) -> None:
        self.name = name
        self._responses = list(responses)

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError("reconcile() should never be called")

    def plan(self, request: PlanRequest) -> PlanResponse:
        return self._responses.pop(0)


def _v1_plan_data() -> dict:
    return {
        "summary": "Replace placeholder tests with real converter tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Inspect converter functions",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "proposed_command": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s2",
                "title": "Replace placeholder tests",
                "description": "Edit tests/test_converter.py.",
                "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"],
                "proposed_command": None,
                "rationale": "",
                "depends_on": ["s1"],
            },
            {
                "step_id": "s3",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "proposed_command": "pytest",
                "rationale": "",
                "depends_on": ["s2"],
            },
        ],
        "verification_strategy": "Run pytest and confirm all tests pass.",
    }


def _v1_safe_plan_data() -> dict:
    """The v1 fixture, minus the command-bearing `run_tests` step -- no
    step anywhere in this plan has a non-null `proposed_command`.
    """
    data = _v1_plan_data()
    data["steps"] = [s for s in data["steps"] if s["proposed_action_type"] != "run_tests"]
    return data


def _v2_plan_data() -> dict:
    """The CURRENT (v2) temperature-converter plan: same scenario, with a
    structured CommandSpec instead of a raw proposed_command string.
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
                "title": "Inspect existing tests",
                "description": "Read tests/test_converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s3",
                "title": "Replace placeholder tests",
                "description": "Edit tests/test_converter.py.",
                "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s1", "s2"],
            },
            {
                "step_id": "s4",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": {
                    "argv": [sys.executable, "-m", "pytest"], "cwd": ".", "purpose": "Run the project's pytest suite."
                },
                "rationale": "",
                "depends_on": ["s3"],
            },
        ],
        "verification_strategy": "Run pytest and confirm all tests pass.",
    }


def test_v1_command_bearing_plan_is_not_execution_eligible(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """Planning/plan-loading/fingerprint are all valid for this plan, but
    its `run_tests` step carries a v1 `proposed_command = "pytest"`, which
    has no execution-safe contract -- v1 never carries a structured
    `command_spec` at all, so `run_tests`'s own validation-before-policy
    check (see `orch.plan_permissions._classify_run_tests_step`) ALSO
    denies it outright, independent of (and in addition to) the
    schema-safety check below. `ExecutionPreflight` must report the plan
    ineligible, with structured codes, and `create_run_from_plan` must
    refuse it, rather than a READY `RunRecord` being fabricated that a
    future GUI could offer to "Start."
    """

    def _boom(*args, **kwargs):
        raise AssertionError("No command may ever be executed during this milestone's pipeline")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    project_files_before = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }

    # --- orch init ---------------------------------------------------
    _initialize(project_root, registry)

    # --- orch plan (v1, historical) ---------------------------------------
    session = prepare_planning_session(project_root, "Replace the placeholder tests with real converter tests.")
    plan = parse_project_plan_v1(_v1_plan_data(), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    decisions, persisted = finalize_plan(session, routed)

    # Planning state: valid, EXCEPT the v1 run_tests step (s3), which is
    # always denied -- it has no structured command_spec (v1 cannot carry
    # one), and run_tests's own validation fails closed for that.
    by_step_id = {d.step_id: d for d in decisions}
    assert by_step_id["s3"].outcome == PermissionOutcome.DENIED
    assert all(d.outcome == PermissionOutcome.AUTOMATIC for d in decisions if d.step_id != "s3")
    assert persisted.project_rules == ()

    # Plan loading: valid.
    orch_dir = project_root / ".orch"
    save_plan(orch_dir, persisted)
    reloaded_plan = load_plan(orch_dir, persisted.plan_id)
    assert reloaded_plan.plan_id == persisted.plan_id
    assert reloaded_plan.plan.schema_version == 1

    # --- execution preflight --------------------------------------------
    preflight = compute_execution_preflight(reloaded_plan, project_root)

    # Fingerprint: MATCH. Permissions: automatic except the v1 run_tests step.
    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.project_identity_matches is True
    assert preflight.project_rules_block_execution is False
    by_permission_step = {p.step_id: p for p in preflight.current_permissions}
    assert by_permission_step["s3"].outcome == PermissionOutcome.DENIED
    assert all(p.outcome == PermissionOutcome.AUTOMATIC for p in preflight.current_permissions if p.step_id != "s3")

    # BUT: not eligible -- blocked by TWO independent, structured codes:
    # the v1 command-schema-safety check, AND run_tests's own permission
    # denial (no structured command_spec is even possible under v1).
    assert preflight.eligible is False
    assert preflight.command_schema_blocks_execution is True
    assert preflight.command_replan_step_ids == ("s3",)
    blocker_codes = {b.code for b in preflight.blockers}
    assert PreflightBlockerCode.REPLAN_REQUIRED_COMMAND_SCHEMA in blocker_codes
    assert PreflightBlockerCode.STEP_DENIED in blocker_codes
    assert any(
        "schema v1" in reason and "re-plan" in reason.lower() for reason in preflight.blocking_reasons
    )

    # --- run creation must refuse ----------------------------------------
    with pytest.raises(RunNotEligibleError):
        create_run_from_plan(reloaded_plan, preflight)

    # --- nothing in src/ or tests/ was ever touched, and no run was saved -
    project_files_after = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }
    assert project_files_before == project_files_after
    assert not (orch_dir / "state" / "runs").exists()


def test_command_free_v1_plan_is_execution_eligible_and_produces_a_ready_run(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """A v1 plan with no command-bearing steps at all still clears every
    foundation-level check and produces a genuine READY `RunRecord` -- the
    execution-foundation machinery itself is sound; only command-bearing
    v1 steps are blocked.
    """

    def _boom(*args, **kwargs):
        raise AssertionError("No command may ever be executed during this milestone's pipeline")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    project_files_before = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }

    # --- orch init ---------------------------------------------------
    _initialize(project_root, registry)

    # --- orch plan (v1, historical) ---------------------------------------
    session = prepare_planning_session(project_root, "Replace the placeholder tests with real converter tests.")
    plan = parse_project_plan_v1(_v1_safe_plan_data(), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    decisions, persisted = finalize_plan(session, routed)

    assert all(d.outcome == PermissionOutcome.AUTOMATIC for d in decisions)
    assert persisted.project_rules == ()

    orch_dir = project_root / ".orch"
    save_plan(orch_dir, persisted)
    reloaded_plan = load_plan(orch_dir, persisted.plan_id)

    # --- execution preflight --------------------------------------------
    preflight = compute_execution_preflight(reloaded_plan, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.project_identity_matches is True
    assert preflight.project_rules_block_execution is False
    assert preflight.command_schema_blocks_execution is False
    assert preflight.command_replan_step_ids == ()
    assert all(p.outcome == PermissionOutcome.AUTOMATIC for p in preflight.current_permissions)
    assert preflight.eligible is True
    assert preflight.blocking_reasons == ()
    assert preflight.blockers == ()

    # --- run creation ----------------------------------------------------
    run = create_run_from_plan(reloaded_plan, preflight)

    assert run.status == RunStatus.READY
    assert len(run.steps) == 2
    assert all(s.status == StepStatus.PENDING for s in run.steps)
    assert all(s.command_spec is None and s.command_requires_replan is False for s in run.steps)

    # --- run persistence --------------------------------------------------
    saved_path = save_run(orch_dir, run)
    assert saved_path.is_relative_to(orch_dir / "state" / "runs")
    reloaded_run = load_run(orch_dir, run.run_id)
    assert reloaded_run == run

    # --- nothing in src/ or tests/ was ever touched -----------------------
    project_files_after = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }
    assert project_files_before == project_files_after


def test_v2_temperature_converter_plan_with_command_spec_is_execution_eligible(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """The CURRENT (v2) scenario: a `run_tests` step carrying a structured,
    validated `CommandSpec(argv=[trusted_python, "-m", "pytest"], cwd=".")`
    -- run_tests requires the trusted interpreter form, never a bare
    `"pytest"` (see `orch.project_command.validate_test_command_spec`).
    This is what ProjectPlan v2 exists to make possible -- every
    foundation-level check, INCLUDING command-schema readiness, clears,
    and a genuine READY `RunRecord` is produced whose step carries the
    already-validated `CommandSpec` verbatim. `pytest` is still never
    actually run.
    """

    def _boom(*args, **kwargs):
        raise AssertionError("No command may ever be executed during this milestone's pipeline")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    project_files_before = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }

    # --- orch init ---------------------------------------------------
    _initialize(project_root, registry)

    # --- orch plan (v2, current) -------------------------------------------
    session = prepare_planning_session(project_root, "Replace the placeholder tests with real converter tests.")
    plan = parse_project_plan(_v2_plan_data(), goal=session.goal)
    assert plan.schema_version == PLAN_SCHEMA_VERSION_V3
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    decisions, persisted = finalize_plan(session, routed)

    # Strict v2 parse succeeds; all targets classified AUTOMATIC.
    assert all(d.outcome == PermissionOutcome.AUTOMATIC for d in decisions)
    assert persisted.project_rules == ()

    # Plan loading: valid, still v2.
    orch_dir = project_root / ".orch"
    save_plan(orch_dir, persisted)
    reloaded_plan = load_plan(orch_dir, persisted.plan_id)
    assert reloaded_plan.plan.schema_version == PLAN_SCHEMA_VERSION_V3

    # --- execution preflight --------------------------------------------
    preflight = compute_execution_preflight(reloaded_plan, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.project_identity_matches is True
    assert preflight.project_rules_block_execution is False
    assert all(p.outcome == PermissionOutcome.AUTOMATIC for p in preflight.current_permissions)
    assert preflight.command_schema_blocks_execution is False
    assert preflight.command_cwd_blocks_execution is False
    assert preflight.eligible is True
    assert preflight.blockers == ()

    # --- run creation ----------------------------------------------------
    run = create_run_from_plan(reloaded_plan, preflight)

    assert run.status == RunStatus.READY
    assert len(run.steps) == 4
    assert all(s.status == StepStatus.PENDING for s in run.steps)

    s4 = next(s for s in run.steps if s.step_id == "s4")
    assert s4.command_spec is not None
    assert s4.command_spec.argv == (sys.executable, "-m", "pytest")
    assert s4.command_spec.cwd == "."
    assert s4.command_requires_replan is False

    # Every non-command step still has no CommandSpec.
    for step in run.steps:
        if step.step_id != "s4":
            assert step.command_spec is None

    # --- run persistence --------------------------------------------------
    saved_path = save_run(orch_dir, run)
    assert saved_path.is_relative_to(orch_dir / "state" / "runs")
    reloaded_run = load_run(orch_dir, run.run_id)
    assert reloaded_run == run
    assert reloaded_run.steps[3].command_spec.argv == (sys.executable, "-m", "pytest")

    # --- pytest was never executed, and nothing in src/ or tests/ changed -
    project_files_after = {
        p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts
    }
    assert project_files_before == project_files_after
