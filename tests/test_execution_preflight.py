from __future__ import annotations

import dataclasses
import os
import sys
from pathlib import Path

import pytest

from orch.execution_preflight import PreflightBlockerCode, compute_execution_preflight, merge_permissions_stricter
from orch.permissions import ActionType, PermissionEngine, PermissionOutcome
from orch.plan_model import parse_project_plan, parse_project_plan_v1
from orch.plan_permissions import PlanStepPermission, TargetPermission, classify_plan_steps
from orch.project_finalize import finalize_project_initialization
from orch.project_planning import finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
from orch.providers.base import AnalysisRequest, AnalysisResponse, PlanRequest, PlanResponse, ProjectAnalyzer, ProviderAvailability, ProviderStatus, ReconciliationRequest
from orch.snapshot_fingerprint import FingerprintComparison


PYTHON = sys.executable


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


def _profile_kwargs(project_root: Path, **overrides) -> dict:
    defaults: dict[str, object] = dict(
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
    defaults.update(overrides)
    return defaults


def _initialize(project_root: Path, registry: ProjectRegistry, *, project_rules: tuple[str, ...] = ()) -> None:
    profile = build_project_profile(**_profile_kwargs(project_root))
    if project_rules:
        profile = dataclasses.replace(profile, project_rules=project_rules)
    finalize_project_initialization(project_root, profile, registry=registry)


def _valid_plan_data() -> dict:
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
        ],
    }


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


def _build_persisted_plan(project_root: Path, registry: ProjectRegistry, *, project_rules: tuple[str, ...] = ()):
    _initialize(project_root, registry, project_rules=project_rules)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    plan = parse_project_plan(_valid_plan_data(), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    return persisted


# ---------------------------------------------------------------------------
# MATCH -> eligible
# ---------------------------------------------------------------------------


def test_unchanged_project_is_eligible(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.project_identity_matches is True
    assert preflight.project_rules == ()
    assert preflight.eligible is True
    assert preflight.blocking_reasons == ()


def test_eligible_preflight_never_modifies_project_files(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    before = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}

    compute_execution_preflight(persisted, project_root)

    after = {p: p.read_bytes() for p in project_root.rglob("*") if p.is_file() and ".orch" not in p.parts}
    assert before == after


# ---------------------------------------------------------------------------
# CHANGED -> blocked
# ---------------------------------------------------------------------------


def test_changed_project_is_blocked(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    (project_root / "src" / "converter.py").write_text("def to_celsius(f):\n    return 0\n", encoding="utf-8")

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.CHANGED
    assert preflight.eligible is False
    assert any("changed" in r.lower() or "match" in r.lower() for r in preflight.blocking_reasons)


def test_new_file_added_since_planning_is_blocked(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    (project_root / "src" / "new_module.py").write_text("y = 1\n", encoding="utf-8")

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.CHANGED
    assert preflight.eligible is False


# ---------------------------------------------------------------------------
# UNKNOWN -> blocked (fail-closed even though nothing else changed)
# ---------------------------------------------------------------------------


def test_incomplete_coverage_at_planning_time_is_unknown_and_blocked(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    stale_fingerprint = dataclasses.replace(persisted.fingerprint, coverage_complete=False)
    persisted = dataclasses.replace(persisted, fingerprint=stale_fingerprint)

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.fingerprint_comparison == FingerprintComparison.UNKNOWN
    assert preflight.eligible is False


# ---------------------------------------------------------------------------
# Non-empty project_rules -> blocked
# ---------------------------------------------------------------------------


def test_non_empty_project_rules_blocks_execution(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(
        project_root, registry, project_rules=("Never modify files under migrations/.",)
    )

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.project_rules == ("Never modify files under migrations/.",)
    assert preflight.project_rules_block_execution is True
    assert preflight.eligible is False
    assert any("rule" in r.lower() for r in preflight.blocking_reasons)


def test_empty_project_rules_does_not_block(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    preflight = compute_execution_preflight(persisted, project_root)
    assert preflight.project_rules_block_execution is False


# ---------------------------------------------------------------------------
# Project identity mismatch -> blocked
# ---------------------------------------------------------------------------


def test_project_identity_mismatch_blocks(project_root: Path, registry: ProjectRegistry, tmp_path: Path):
    persisted = _build_persisted_plan(project_root, registry)
    other_root = tmp_path / "otherproject"
    other_root.mkdir()
    forged = dataclasses.replace(persisted, project_root=str(other_root))

    preflight = compute_execution_preflight(forged, project_root)

    assert preflight.project_identity_matches is False
    assert preflight.eligible is False
    assert any("project" in r.lower() for r in preflight.blocking_reasons)


def test_plan_copied_into_different_project_directory_is_never_eligible(
    project_root: Path, registry: ProjectRegistry, tmp_path: Path
):
    """A plan built for project A, if its saved JSON were copied under
    project B's .orch/state/plans/, must never preflight as eligible
    against project B -- see execution_preflight's module docstring.
    """
    persisted = _build_persisted_plan(project_root, registry)

    project_b = tmp_path / "projectB"
    (project_b / "src").mkdir(parents=True)
    registry_b = ProjectRegistry(registry_path=tmp_path / "orch-home-b" / "projects.json")
    _initialize(project_b, registry_b)

    preflight = compute_execution_preflight(persisted, project_b)

    assert preflight.eligible is False
    assert preflight.project_identity_matches is False


# ---------------------------------------------------------------------------
# Current stricter permission classification always wins.
# ---------------------------------------------------------------------------


def test_current_stricter_policy_overrides_historical_automatic(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    read_permission = next(p for p in persisted.permissions if p.step_id == "s1")
    assert read_permission.outcome == PermissionOutcome.AUTOMATIC

    stricter_policy = {ActionType.READ_FILE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED}
    from orch.permissions import DEFAULT_ACTION_POLICY

    full_policy = dict(DEFAULT_ACTION_POLICY)
    full_policy.update(stricter_policy)
    engine = PermissionEngine(project_root, action_policy=full_policy)

    preflight = compute_execution_preflight(persisted, project_root, engine=engine)

    s1 = next(p for p in preflight.current_permissions if p.step_id == "s1")
    assert s1.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_historical_stricter_classification_is_not_discarded_by_a_looser_current_policy(
    project_root: Path, registry: ProjectRegistry
):
    """Persisted permissions are historical evidence -- even if current
    policy loosened, the merge takes whichever of (current, historical) is
    stricter, never silently trusting a loosened policy over a stricter
    historical record.
    """
    persisted = _build_persisted_plan(project_root, registry)

    def _tighten(p: PlanStepPermission) -> PlanStepPermission:
        if p.step_id != "s1":
            return p
        tightened_targets = tuple(
            dataclasses.replace(tp, outcome=PermissionOutcome.HUMAN_APPROVAL_REQUIRED, reason="was strict")
            for tp in p.target_permissions
        )
        return dataclasses.replace(
            p,
            outcome=PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
            reason="was strict",
            target_permissions=tightened_targets,
        )

    tightened = tuple(_tighten(p) for p in persisted.permissions)
    persisted = dataclasses.replace(persisted, permissions=tightened)

    preflight = compute_execution_preflight(persisted, project_root)

    s1 = next(p for p in preflight.current_permissions if p.step_id == "s1")
    assert s1.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_pathless_step_classification_is_recomputed_and_merged(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Push a commit.")
    plan = parse_project_plan(
        {
            "summary": "Push.",
            "steps": [
                {
                    "step_id": "s1",
                    "title": "Push",
                    "description": "git push",
                    "proposed_action_type": "git_push",
                    "target_paths": [],
                    "command_spec": None,
                    "rationale": "",
                    "depends_on": [],
                }
            ],
        },
        goal=session.goal,
    )
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    assert persisted.permissions[0].outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    assert persisted.permissions[0].target_permissions == ()

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.steps_requiring_approval
    assert preflight.steps_requiring_approval[0].step_id == "s1"


# ---------------------------------------------------------------------------
# Approval-required / automatic / denied summaries.
# ---------------------------------------------------------------------------


def test_approval_required_and_automatic_summaries(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    preflight = compute_execution_preflight(persisted, project_root)

    assert {p.step_id for p in preflight.steps_automatic} == {"s1", "s2"}
    assert preflight.steps_requiring_approval == ()
    assert preflight.steps_denied == ()
    # An approval-required step does not, by itself, block eligibility.
    assert preflight.eligible is True


def test_denied_step_blocks_eligibility(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan(project_root, registry)
    engine = PermissionEngine(project_root, always_deny=frozenset({ActionType.READ_FILE}))

    preflight = compute_execution_preflight(persisted, project_root, engine=engine)

    assert preflight.steps_denied
    assert preflight.eligible is False
    assert any("denied" in r.lower() for r in preflight.blocking_reasons)


# ---------------------------------------------------------------------------
# merge_permissions_stricter unit behavior
# ---------------------------------------------------------------------------


def test_merge_prefers_stricter_target_level_outcome():
    current = (
        PlanStepPermission(
            step_id="s1",
            action_type="edit_file",
            outcome=PermissionOutcome.AUTOMATIC,
            reason="ok now",
            target_path="a.py",
            target_permissions=(TargetPermission(target_path="a.py", outcome=PermissionOutcome.AUTOMATIC, reason="ok"),),
        ),
    )
    historical = (
        PlanStepPermission(
            step_id="s1",
            action_type="edit_file",
            outcome=PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
            reason="was strict",
            target_path="a.py",
            target_permissions=(
                TargetPermission(target_path="a.py", outcome=PermissionOutcome.HUMAN_APPROVAL_REQUIRED, reason="was strict"),
            ),
        ),
    )
    merged = merge_permissions_stricter(current, historical)
    assert merged[0].outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_merge_with_no_historical_counterpart_keeps_current():
    current = (
        PlanStepPermission(step_id="s1", action_type="read_file", outcome=PermissionOutcome.AUTOMATIC, reason="ok"),
    )
    merged = merge_permissions_stricter(current, ())
    assert merged[0].outcome == PermissionOutcome.AUTOMATIC


# ---------------------------------------------------------------------------
# COMMAND SCHEMA SAFETY (v1): a v1 command-bearing step blocks eligibility,
# even when every other check (fingerprint, identity, project rules,
# permissions) passes cleanly.
# ---------------------------------------------------------------------------


def _v1_plan_with_command_step(goal: str, command: str, *, action_type: str = "run_tests") -> dict:
    return {
        "summary": "Run the tests.",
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
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": action_type,
                "target_paths": [],
                "proposed_command": command,
                "rationale": "",
                "depends_on": ["s1"],
            },
        ],
    }


def _build_persisted_plan_with_v1_command(
    project_root: Path, registry: ProjectRegistry, *, command: str, action_type: str = "run_tests"
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Run the test suite.")
    plan = parse_project_plan_v1(_v1_plan_with_command_step(session.goal, command, action_type=action_type), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    return persisted


@pytest.mark.parametrize("command", ["pytest", "npm test", "python -m pytest"])
def test_simple_looking_v1_command_still_blocks_eligibility(
    project_root: Path, registry: ProjectRegistry, command: str
):
    """Even a plain, unambiguous-looking v1 proposed_command (no shell
    metacharacters) must never be treated as execution-ready -- simplicity
    of the string is not evidence it was ever validated as argv.
    """
    persisted = _build_persisted_plan_with_v1_command(project_root, registry, command=command)

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.eligible is False
    assert preflight.command_schema_blocks_execution is True
    assert preflight.command_replan_step_ids == ("s2",)
    # A v1 `run_tests` step is ALSO always permission-DENIED (V1 never
    # carries a structured `command_spec` at all -- see
    # `orch.plan_permissions._classify_run_tests_step`'s fail-closed
    # branch), so this is blocked by TWO independent, legitimate checks;
    # assert membership, not a specific order.
    blocker_codes = {b.code for b in preflight.blockers}
    assert PreflightBlockerCode.REPLAN_REQUIRED_COMMAND_SCHEMA in blocker_codes
    assert PreflightBlockerCode.STEP_DENIED in blocker_codes


def test_shell_metacharacter_v1_command_is_treated_identically_to_simple_one(
    tmp_path: Path,
):
    """No special-casing exists between a 'simple' and a 'shell-meaningful'
    v1 command string -- ALL non-null v1 proposed_command values are
    equally non-executable, and this test proves both paths produce the
    exact same blocking outcome.
    """
    simple_root = tmp_path / "simple"
    (simple_root / "src").mkdir(parents=True)
    (simple_root / "tests").mkdir()
    (simple_root / "src" / "converter.py").write_text("x = 1\n", encoding="utf-8")
    simple_registry = ProjectRegistry(registry_path=tmp_path / "orch-home-simple" / "projects.json")

    dangerous_root = tmp_path / "dangerous"
    (dangerous_root / "src").mkdir(parents=True)
    (dangerous_root / "tests").mkdir()
    (dangerous_root / "src" / "converter.py").write_text("x = 1\n", encoding="utf-8")
    dangerous_registry = ProjectRegistry(registry_path=tmp_path / "orch-home-dangerous" / "projects.json")

    simple = _build_persisted_plan_with_v1_command(simple_root, simple_registry, command="pytest")
    dangerous = _build_persisted_plan_with_v1_command(
        dangerous_root, dangerous_registry, command="pytest && rm -rf /"
    )

    simple_preflight = compute_execution_preflight(simple, simple_root)
    dangerous_preflight = compute_execution_preflight(dangerous, dangerous_root)

    assert simple_preflight.eligible is False
    assert dangerous_preflight.eligible is False
    assert simple_preflight.command_replan_step_ids == dangerous_preflight.command_replan_step_ids == ("s2",)


def test_command_blocking_reason_names_replan_and_structured_schema(
    project_root: Path, registry: ProjectRegistry
):
    persisted = _build_persisted_plan_with_v1_command(project_root, registry, command="pytest")

    preflight = compute_execution_preflight(persisted, project_root)

    assert any(
        "schema v1" in reason and "re-plan" in reason.lower() for reason in preflight.blocking_reasons
    )


def test_permissions_can_still_be_all_automatic_while_command_blocks_eligibility(
    project_root: Path, registry: ProjectRegistry
):
    """Permission classification and command-schema safety are independent
    checks -- a plan can pass permissions cleanly and still be ineligible.

    Uses `run_build` (never `run_tests`/`run_project_command`) -- those two
    get their own validation-before-policy pre-check (see
    `orch.plan_permissions`), so a v1 step of either NEVER classifies
    automatic (no structured `command_spec` is even possible under v1).
    `run_build` has no such special-casing, so it stays automatic purely
    from its action-type baseline while the v1 command-schema-safety check
    still (separately) blocks eligibility.
    """
    persisted = _build_persisted_plan_with_v1_command(project_root, registry, command="pytest", action_type="run_build")

    preflight = compute_execution_preflight(persisted, project_root)

    assert all(p.outcome == PermissionOutcome.AUTOMATIC for p in preflight.current_permissions)
    assert preflight.command_schema_blocks_execution is True
    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.project_identity_matches is True
    assert preflight.project_rules_block_execution is False
    assert preflight.eligible is False


def test_plan_with_no_command_bearing_steps_is_not_blocked_by_command_schema_safety(
    project_root: Path, registry: ProjectRegistry
):
    persisted = _build_persisted_plan(project_root, registry)

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.command_replan_step_ids == ()
    assert preflight.command_schema_blocks_execution is False
    assert preflight.eligible is True


# ---------------------------------------------------------------------------
# COMMAND SCHEMA SAFETY (v2): a structurally-valid CommandSpec never blocks
# eligibility by itself; only a cwd that fails to resolve inside the
# project root does.
# ---------------------------------------------------------------------------


def _v2_plan_with_command_step(goal: str, *, cwd: str = ".") -> dict:
    return {
        "summary": "Run the tests.",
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
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "command_spec": {"argv": [PYTHON, "-m", "pytest"], "cwd": cwd, "purpose": "Run the test suite."},
                "rationale": "",
                "depends_on": ["s1"],
            },
        ],
    }


def _build_persisted_plan_with_v2_command(project_root: Path, registry: ProjectRegistry, *, cwd: str = "."):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Run the test suite.")
    plan = parse_project_plan(_v2_plan_with_command_step(session.goal, cwd=cwd), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    return persisted


def test_v2_command_bearing_step_with_safe_cwd_is_eligible(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan_with_v2_command(project_root, registry, cwd=".")

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.command_schema_blocks_execution is False
    assert preflight.command_cwd_blocks_execution is False
    assert preflight.command_cwd_escape_step_ids == ()
    assert preflight.eligible is True
    s2 = next(s for s in persisted.plan.steps if s.step_id == "s2")
    assert s2.command_spec is not None
    assert s2.command_spec.argv == (PYTHON, "-m", "pytest")


def test_v2_command_bearing_step_with_subdirectory_cwd_is_eligible(
    project_root: Path, registry: ProjectRegistry
):
    (project_root / "src" / "subdir").mkdir(parents=True)
    persisted = _build_persisted_plan_with_v2_command(project_root, registry, cwd="src")

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.eligible is True


@pytest.mark.skipif(os.name != "nt", reason="exercises a Windows directory junction specifically")
def test_v2_command_cwd_escaping_via_junction_is_blocked(project_root: Path, registry: ProjectRegistry, tmp_path: Path):
    """A CommandSpec.cwd that is syntactically project-relative (no
    absolute path, no '..') can still escape the project at execution
    time if a path component is a symlink/junction pointing elsewhere --
    see orch.execution_preflight's "COMMAND SCHEMA SAFETY" and
    orch.change_set_validator's identical defense.
    """
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()

    junction = project_root / "redirected"
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr

    persisted = _build_persisted_plan_with_v2_command(project_root, registry, cwd="redirected")

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.command_cwd_blocks_execution is True
    assert preflight.command_cwd_escape_step_ids == ("s2",)
    assert preflight.eligible is False
    # The escaping cwd is ALSO caught directly by `run_tests`'s own
    # validation (`orch.project_command.validate_test_command_spec`,
    # mirroring `run_project_command`'s identical cwd check) -- so this is
    # blocked by two independent, legitimate mechanisms; assert
    # membership, not a specific order.
    blocker_codes = {b.code for b in preflight.blockers}
    assert PreflightBlockerCode.COMMAND_CWD_ESCAPES_PROJECT in blocker_codes
    assert PreflightBlockerCode.STEP_DENIED in blocker_codes


def test_v2_plan_permissions_all_automatic_and_command_ready_together(
    project_root: Path, registry: ProjectRegistry
):
    persisted = _build_persisted_plan_with_v2_command(project_root, registry, cwd=".")

    preflight = compute_execution_preflight(persisted, project_root)

    assert all(p.outcome == PermissionOutcome.AUTOMATIC for p in preflight.current_permissions)
    assert preflight.fingerprint_comparison == FingerprintComparison.MATCH
    assert preflight.eligible is True
    assert preflight.blockers == ()


# ---------------------------------------------------------------------------
# Unresolved plan questions -> blocked (fail closed; never auto-decided)
# ---------------------------------------------------------------------------


def _valid_plan_data_with_questions(questions: list[str], *, classification: str = "human_decision_required") -> dict:
    data = _valid_plan_data()
    data["structured_questions"] = [
        {"question_id": f"q{i}", "text": text, "classification": classification}
        for i, text in enumerate(questions)
    ]
    return data


def _build_persisted_plan_with_questions(
    project_root: Path, registry: ProjectRegistry, *, questions: list[str], classification: str = "human_decision_required"
):
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    plan = parse_project_plan(_valid_plan_data_with_questions(questions, classification=classification), goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    return persisted


def test_unresolved_questions_block_eligibility(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan_with_questions(
        project_root, registry, questions=["Should floats use pytest.approx?"]
    )

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.eligible is False
    assert preflight.questions_block_execution is True
    assert any(b.code == PreflightBlockerCode.UNRESOLVED_PLAN_QUESTIONS for b in preflight.blockers)
    assert any("unresolved question" in r.lower() for r in preflight.blocking_reasons)


def test_no_questions_does_not_block_eligibility(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan_with_questions(project_root, registry, questions=[])

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.questions_block_execution is False
    assert preflight.eligible is True
    assert not any(b.code == PreflightBlockerCode.UNRESOLVED_PLAN_QUESTIONS for b in preflight.blockers)


def test_routine_classified_question_does_not_block_eligibility(project_root: Path, registry: ProjectRegistry):
    """A v3 plan question classified `routine_implementation` must never
    block eligibility -- only `human_decision_required` does (see
    `orch.plan_model.ProjectPlan.has_blocking_questions` and
    `orch.question_classification`).
    """
    persisted = _build_persisted_plan_with_questions(
        project_root, registry, questions=["Should the helper be named _fmt or _format?"], classification="routine_implementation"
    )

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.questions_block_execution is False
    assert preflight.eligible is True
    assert not any(b.code == PreflightBlockerCode.UNRESOLVED_PLAN_QUESTIONS for b in preflight.blockers)


def test_capability_classified_question_does_not_block_eligibility(project_root: Path, registry: ProjectRegistry):
    persisted = _build_persisted_plan_with_questions(
        project_root, registry, questions=["Can Orch run a network request?"], classification="capability_limitation"
    )

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.questions_block_execution is False
    assert preflight.eligible is True


def test_assumptions_and_uncertainties_never_block_eligibility(project_root: Path, registry: ProjectRegistry):
    """Only explicit `questions` fail closed -- `assumptions`/`uncertainties`
    are the plan's other free-text fields and must never be treated the
    same way (see `orch.execution_preflight`'s "UNRESOLVED PLAN QUESTIONS"
    docstring).
    """
    data = _valid_plan_data()
    data["assumptions"] = ["Assumes pytest is already installed."]
    data["uncertainties"] = ["Unclear if a build backend is configured."]
    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Replace the placeholder tests.")
    plan = parse_project_plan(data, goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")]
    )
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)

    preflight = compute_execution_preflight(persisted, project_root)

    assert preflight.eligible is True
    assert preflight.questions_block_execution is False
