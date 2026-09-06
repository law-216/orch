"""End-to-end coverage for the structured verification-command contract:
`orch.stage_decision.StageManagerDecision.required_commands`/`mutation_allowed`
-> `orch.worker_task.WorkerTask` -> deterministic, bounded enforcement in
`orch.orchestrator._advance_worker_completed` -- see this milestone's
"MANAGER -> WORKER CONTRACT" / "NO-FILE-CHANGE VERIFICATION".

Covers: a worker plan omitting a required command triggers exactly ONE
same-iteration replan with exact structured feedback (never a second full
manager round-trip); a compliant plan (first try, or after that one replan)
is accepted as-is; a `mutation_allowed=False` task has any create/edit/
delete/directory step stripped before execution.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orch.plan_model import parse_project_plan
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanRequest, PlanResponse, ProviderStatus
from orch.roadmap_orchestrator import describe_roadmap_run, start_roadmap_run
from orch.roadmap_state import RoadmapStatus, StageStatus
from orch.stage_decision import StageManagerDecision, StageManagerDecisionType
from orch.verification_requirement import RequiredVerificationCommand

from tests.test_executor import (
    PYTHON,
    _initialize,
    _ScriptedPlanAnalyzer,
    project_root,  # noqa: F401
    registry,  # noqa: F401
)
from tests.test_roadmap_orchestrator import (
    _ScriptedStageManager,
    _stage_complete,
    _stage_delegate,
    _stage_success,
    _write_roadmap,
)

REQUIRED = (RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q")),)


def _read_only_plan_dict() -> dict:
    return {
        "summary": "Inspect only.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
        ],
    }


def _read_plus_run_tests_plan_dict() -> dict:
    return {
        "summary": "Inspect and verify.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "Run pytest", "description": "d", "proposed_action_type": "run_tests",
             "target_paths": [], "command_spec": {"argv": [PYTHON, "-m", "pytest", "-q"], "cwd": ".", "purpose": "Verify."},
             "rationale": "", "depends_on": ["s1"]},
        ],
    }


def _read_plus_edit_plan_dict() -> dict:
    return {
        "summary": "Inspect and edit.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "Edit", "description": "d", "proposed_action_type": "edit_file",
             "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"]},
        ],
    }


class _RecordingPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Records every `PlanRequest` (so a test can assert exactly how many
    planning calls happened, and inspect the replan's advisory feedback
    text) while still returning pre-scripted responses in order.
    """

    def __init__(self, responses: list[PlanResponse]) -> None:
        super().__init__(responses)
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.received_requests.append(request)
        return super().plan(request)


def _plan_response(plan_dict: dict, goal: str) -> PlanResponse:
    plan = parse_project_plan(plan_dict, goal=goal)
    return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


# ---------------------------------------------------------------------------
# D: a compliant worker plan (first try) is accepted -- no replan needed.
# ---------------------------------------------------------------------------


def test_compliant_plan_on_first_try_needs_no_replan(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "verify", "title": "Final Verification", "objective": "Confirm it works."}])

    worker = _RecordingPlanAnalyzer(
        [_plan_response(_read_plus_run_tests_plan_dict(), "goal"), _plan_response(_read_only_plan_dict(), "goal")]
    )
    manager = _ScriptedStageManager(
        [_stage_success(_stage_delegate(required_commands=REQUIRED)), _stage_success(_stage_complete())]
    )

    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker])

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    # Exactly ONE planning call -- the compliant plan needed no replan, so
    # the second scripted response was never consumed.
    assert len(worker.received_requests) == 1


# ---------------------------------------------------------------------------
# B/C: a non-compliant first plan triggers exactly ONE bounded, same-
# iteration replan with exact structured feedback naming the missing
# command; the compliant second plan is then accepted.
# ---------------------------------------------------------------------------


def test_missing_required_command_triggers_exactly_one_replan_with_exact_feedback(
    project_root: Path, registry: ProjectRegistry
):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "verify", "title": "Final Verification", "objective": "Confirm it works."}])

    worker = _RecordingPlanAnalyzer(
        [_plan_response(_read_only_plan_dict(), "goal"), _plan_response(_read_plus_run_tests_plan_dict(), "goal")]
    )
    manager = _ScriptedStageManager(
        [_stage_success(_stage_delegate(required_commands=REQUIRED)), _stage_success(_stage_complete())]
    )

    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker])

    # Exactly two planning calls -- the omission was replanned ONCE, not
    # repeated indefinitely, and the compliant retry succeeded.
    assert len(worker.received_requests) == 2
    replan_advisory = worker.received_requests[1].advisory_decomposition
    assert "Missing required verification command" in replan_advisory
    assert " ".join((PYTHON, "-m", "pytest", "-q")) in replan_advisory

    # The bounded replan cost ZERO extra manager round-trips / iterations --
    # only ONE delegate + ONE evaluate happened for this stage attempt.
    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    session = view.stages[0].sessions[0]
    assert len(session.iterations) == 1

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    assert state.stages[0].status == StageStatus.COMPLETE


def test_still_missing_after_one_replan_proceeds_and_surfaces_the_gap_to_the_manager(
    project_root: Path, registry: ProjectRegistry
):
    """If the worker STILL omits the required command after the one bounded
    replan, Orch does not try a third time -- it proceeds with whatever the
    worker produced, but makes the gap STRUCTURED AND VISIBLE to the
    manager's next evaluation (never silently repeated/hidden).
    """
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "verify", "title": "Final Verification", "objective": "Confirm it works."}])

    worker = _RecordingPlanAnalyzer(
        [_plan_response(_read_only_plan_dict(), "goal"), _plan_response(_read_only_plan_dict(), "goal")]
    )
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate(required_commands=REQUIRED)),
            _stage_success(
                StageManagerDecision(decision_type=StageManagerDecisionType.CANNOT_PROCEED, summary="stopping", reason="no evidence")
            ),
        ]
    )

    start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker])

    # Exactly two planning calls -- bounded to one replan, never a third.
    assert len(worker.received_requests) == 2
    eval_request = manager.evaluation_requests[0]
    assert "Missing required verification command" in eval_request.worker_result.message


# ---------------------------------------------------------------------------
# I: a read-only (`mutation_allowed=False`) verification task deterministically
# rejects create/edit/delete/directory-mutation steps before execution.
# ---------------------------------------------------------------------------


def test_mutation_allowed_false_strips_edit_step_before_execution(project_root: Path, registry: ProjectRegistry):
    """A `mutation_allowed=False` violation gets the SAME bounded, one-time
    replan opportunity as a missing required command (see
    `_verification_plan_violations`); if the worker STILL proposes a
    mutation step afterward, it is deterministically stripped before
    execution -- never merely discouraged, never executed.
    """
    from orch.plan_loader import load_plan

    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "verify", "title": "Final Verification", "objective": "Confirm it works."}])

    worker = _RecordingPlanAnalyzer(
        [_plan_response(_read_plus_edit_plan_dict(), "goal"), _plan_response(_read_plus_edit_plan_dict(), "goal")]
    )
    manager = _ScriptedStageManager(
        [_stage_success(_stage_delegate(mutation_allowed=False)), _stage_success(_stage_complete())]
    )

    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[worker])

    # Bounded to exactly one replan attempt, exactly like a missing
    # required command.
    assert len(worker.received_requests) == 2
    replan_advisory = worker.received_requests[1].advisory_decomposition
    assert "READ-ONLY verification task" in replan_advisory or "read-only verification task" in replan_advisory.lower()

    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    session = view.stages[0].sessions[0]
    worker_result = session.worker_results[-1]
    assert worker_result.plan_id is not None

    persisted = load_plan(project_root / ".orch", worker_result.plan_id)
    action_types = {s.proposed_action_type.value for s in persisted.plan.steps}
    assert "edit_file" not in action_types
    assert "read_file" in action_types
