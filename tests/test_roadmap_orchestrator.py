from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.orchestration_session import OrchestrationStatus
from orch.project_loader import load_initialized_project
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanRequest, PlanResponse, ProviderAvailability, ProviderStatus
from orch.providers.manager_base import (
    ManagerEvaluationRequest,
    ManagerGoalRequest,
    ManagerProvider,
    ManagerResponse,
    StageManagerEvaluationRequest,
    StageManagerGoalRequest,
    StageManagerResponse,
)
from orch.recovery_claim import RecoveryClaimHeldError, acquire_recovery_claim, release_recovery_claim
from orch.roadmap_loader import roadmap_yaml_path
from orch.roadmap_state import RoadmapStatus, StageStatus, load_roadmap_run
from orch.stage_decision import StageManagerDecision, StageManagerDecisionType
from orch.verification_requirement import RequiredVerificationCommand

import orch.roadmap_orchestrator as roadmap_orchestrator_mod
from orch.roadmap_orchestrator import (
    describe_roadmap_run,
    resume_roadmap_run,
    start_roadmap_run,
    submit_roadmap_human_answers,
)

from tests.test_executor import (
    PYTHON,
    _initialize,
    _real_test_content,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _plan_dict,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _write_roadmap(project_root: Path, stages: list[dict], *, name: str = "TaskFlow", goal: str = "Build TaskFlow.") -> None:
    data = {"name": name, "goal": goal, "stages": stages}
    path = roadmap_yaml_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _two_stage_roadmap(project_root: Path) -> None:
    _write_roadmap(
        project_root,
        [
            {"id": "foundation", "title": "Foundation", "objective": "Add real converter tests."},
            {"id": "verification", "title": "Verification", "objective": "Verify the converter tests."},
        ],
    )


class _ScriptedStageManager(ManagerProvider):
    """Stage-mode test double, mirrors `tests.test_orchestrator._ScriptedManager`
    but for `analyze_stage_goal`/`evaluate_stage_result` -- never invokes a
    real provider. `analyze_goal`/`evaluate_result` (freeform) raise --
    this fake is stage-mode-only.
    """

    name = "openai"

    def __init__(self, responses: list[StageManagerResponse]) -> None:
        self._responses = list(responses)
        self.goal_requests: list[StageManagerGoalRequest] = []
        self.evaluation_requests: list[StageManagerEvaluationRequest] = []

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze_goal(self, request: ManagerGoalRequest) -> ManagerResponse:
        raise AssertionError("_ScriptedStageManager is stage-only")

    def evaluate_result(self, request: ManagerEvaluationRequest) -> ManagerResponse:
        raise AssertionError("_ScriptedStageManager is stage-only")

    def analyze_stage_goal(self, request: StageManagerGoalRequest) -> StageManagerResponse:
        self.goal_requests.append(request)
        if not self._responses:
            raise AssertionError("stage manager called more times than scripted (analyze_stage_goal)")
        return self._responses.pop(0)

    def evaluate_stage_result(self, request: StageManagerEvaluationRequest) -> StageManagerResponse:
        self.evaluation_requests.append(request)
        if not self._responses:
            raise AssertionError("stage manager called more times than scripted (evaluate_stage_result)")
        return self._responses.pop(0)


def _stage_delegate(task_id: str = "t1", objective: str = "Add real tests", **overrides) -> StageManagerDecision:
    fields = dict(
        decision_type=StageManagerDecisionType.DELEGATE_STAGE_TASK, summary="delegating", task_id=task_id,
        objective=objective, instructions="Replace the placeholder test with a real one",
    )
    fields.update(overrides)
    return StageManagerDecision(**fields)


def _stage_complete(summary: str = "stage looks complete") -> StageManagerDecision:
    return StageManagerDecision(decision_type=StageManagerDecisionType.STAGE_COMPLETE, summary=summary)


def _stage_needs_human_input(*questions: str) -> StageManagerDecision:
    return StageManagerDecision(decision_type=StageManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need input", questions=questions)


def _stage_success(decision: StageManagerDecision) -> StageManagerResponse:
    return StageManagerResponse(status=ProviderStatus.SUCCESS, provider_name="openai", decision=decision)


def _read_only_plan_dict() -> dict:
    return {
        "summary": "Verify the converter tests.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
        ],
    }


class _StageEchoPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Builds an edit-file plan against `tests/test_converter.py` for ANY
    request -- reusable across multiple stage attempts without needing a
    pre-scripted response queue (mirrors
    `tests.test_orchestrator._EchoGoalPlanAnalyzer`).
    """

    def __init__(self) -> None:
        super().__init__([])
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        from orch.plan_model import parse_project_plan

        self.received_requests.append(request)
        plan_dict = {
            "summary": "Replace placeholder tests.",
            "steps": [
                {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
                 "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
                {"step_id": "s2", "title": "Edit", "description": "d", "proposed_action_type": "edit_file",
                 "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"]},
            ],
        }
        plan = parse_project_plan(plan_dict, goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


class _ReadOnlyPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Always proposes a single read-only step -- no change generator needed."""

    def __init__(self) -> None:
        super().__init__([])

    def plan(self, request: PlanRequest) -> PlanResponse:
        from orch.plan_model import parse_project_plan

        plan = parse_project_plan(_read_only_plan_dict(), goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


def _edit_change_set() -> ChangeSet:
    return ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )


# ---------------------------------------------------------------------------
# A/C/D/E/O: two-stage happy path -- automatic advance, PROJECT_COMPLETE
# only after the LAST stage, manager cannot skip/reorder (structurally --
# it never sees a stage-selecting field).
# ---------------------------------------------------------------------------


def test_two_stage_roadmap_advances_automatically_then_completes(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _two_stage_roadmap(project_root)

    stage1_manager = _ScriptedStageManager([_stage_success(_stage_delegate()), _stage_success(_stage_complete("stage 1 done"))])
    stage2_manager = _ScriptedStageManager([_stage_success(_stage_complete("stage 2 already fine"))])

    # `_RoutingManager` proves stage 2 starts AUTOMATICALLY within the SAME
    # `start_roadmap_run` call, with no separate human command in between.
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root,
        manager=_RoutingManager([stage1_manager, stage2_manager]),
        worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    assert state.stages[0].status == StageStatus.COMPLETE
    assert state.stages[1].status == StageStatus.COMPLETE
    assert state.stages[0].completion_summary == "stage 1 done"
    assert state.stages[1].completion_summary == "stage 2 already fine"
    assert state.current_stage_index == 1

    # Structural non-skippability: each manager instance only ever
    # received requests scoped to its own stage.
    assert stage1_manager.goal_requests[0].current_stage_id == "foundation"
    assert stage2_manager.goal_requests[0].current_stage_id == "verification"


class _RoutingManager(ManagerProvider):
    """Routes stage-mode calls to successive delegate managers, one per
    stage, in order -- lets a single `start_roadmap_run` call exercise
    multiple stages each with their own scripted response queue.
    """

    name = "openai"

    def __init__(self, delegates: list[_ScriptedStageManager]) -> None:
        self._delegates = delegates
        self._by_stage: dict[str, _ScriptedStageManager] = {}
        self._order = list(delegates)

    def _for(self, current_stage_id: str) -> _ScriptedStageManager:
        if current_stage_id not in self._by_stage:
            self._by_stage[current_stage_id] = self._order.pop(0)
        return self._by_stage[current_stage_id]

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze_goal(self, request: ManagerGoalRequest) -> ManagerResponse:
        raise AssertionError("_RoutingManager is stage-only")

    def evaluate_result(self, request: ManagerEvaluationRequest) -> ManagerResponse:
        raise AssertionError("_RoutingManager is stage-only")

    def analyze_stage_goal(self, request: StageManagerGoalRequest) -> StageManagerResponse:
        return self._for(request.current_stage_id).analyze_stage_goal(request)

    def evaluate_stage_result(self, request: StageManagerEvaluationRequest) -> StageManagerResponse:
        return self._for(request.current_stage_id).evaluate_stage_result(request)


# ---------------------------------------------------------------------------
# B: manager says stage incomplete -> another bounded task, SAME stage.
# ---------------------------------------------------------------------------


def test_stage_incomplete_delegates_second_task_same_stage(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate(task_id="t1", objective="first pass")),
            _stage_success(_stage_delegate(task_id="t2", objective="second pass")),
            _stage_success(_stage_complete()),
        ]
    )
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set()), _success(_edit_change_set())])],
    )

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    assert state.stages[0].status == StageStatus.COMPLETE
    # Both delegated tasks happened within ONE attempt (one OrchestrationSession).
    assert len(state.stages[0].attempts) == 1
    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    session = view.stages[0].sessions[0]
    assert len(session.worker_tasks) == 2


# ---------------------------------------------------------------------------
# F: human question pauses current stage -> answer -> resume SAME stage.
# ---------------------------------------------------------------------------


def test_human_input_pauses_and_resumes_same_stage(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    manager = _ScriptedStageManager([_stage_success(_stage_needs_human_input("Which approach?"))])
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[_ReadOnlyPlanAnalyzer()])

    assert state.status == RoadmapStatus.AWAITING_HUMAN_INPUT
    assert state.stages[0].status == StageStatus.WAITING_FOR_HUMAN
    active = state.stages[0].active_attempt
    assert active is not None

    outcome = submit_roadmap_human_answers(project_root, state.roadmap_run_id, ["Use approach B."])
    assert outcome.recorded

    manager2 = _ScriptedStageManager([_stage_success(_stage_complete())])
    resumed = resume_roadmap_run(project_root, state.roadmap_run_id, manager=manager2, worker_plan_analyzers=[_ReadOnlyPlanAnalyzer()])

    assert resumed.status == RoadmapStatus.PROJECT_COMPLETE
    # SAME attempt (SAME orchestration_id) continued -- never a new one.
    assert resumed.stages[0].attempts[0].orchestration_id == active.orchestration_id
    assert len(resumed.stages[0].attempts) == 1
    assert manager2.goal_requests[0].human_answers[0].answer == "Use approach B."


# ---------------------------------------------------------------------------
# U: stage-local iteration limit reached -> stage stays incomplete/resumable
# -> next attempt (a NEW OrchestrationSession) stays on the SAME stage.
# ---------------------------------------------------------------------------


def test_iteration_limit_starts_new_attempt_same_stage(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    # Two delegate decisions with genuinely different objectives (never an
    # EXACT structural duplicate) so `_is_duplicate_delegate` never fires
    # -- max_stage_iterations=2 forces ITERATION_LIMIT_REACHED instead.
    # Since the total iteration budget (default 100) is nowhere near
    # exhausted, the roadmap driver starts a fresh, SECOND attempt for the
    # SAME stage automatically, WITHIN this same `start_roadmap_run` call
    # -- no separate human command needed (see this milestone's "bounded
    # continuation" requirement).
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate(task_id="t1", objective="pass one")),
            _stage_success(_stage_delegate(task_id="t2", objective="pass two")),
            # Consumed by evaluate_result for iteration 2, which is where
            # the iteration-limit check fires (BEFORE the worker is ever
            # invoked for t3) -- see `orch.orchestrator._branch_evaluation_outcome`.
            _stage_success(_stage_delegate(task_id="t3", objective="pass three")),
            # The SECOND attempt's first (and only) decision.
            _stage_success(_stage_complete()),
        ]
    )

    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())] * 2)],
        max_stage_iterations=2,
    )

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    assert len(state.stages[0].attempts) == 2
    assert state.stages[0].attempts[0].ended_status == "iteration_limit_reached"
    assert state.stages[0].attempts[0].outcome_note
    assert state.stages[0].attempts[1].orchestration_id != state.stages[0].attempts[0].orchestration_id
    # Prior attempt's outcome note was fed forward into the new attempt.
    assert manager.goal_requests[-1].prior_attempt_notes


# TOTAL_ITERATION_LIMIT_REACHED: the OVERALL roadmap budget (not just one
# stage's) is exhausted -- roadmap pauses (does NOT silently keep
# retrying), resumable with an explicit human-supplied budget increase.
# ---------------------------------------------------------------------------


def test_total_iteration_limit_reached_pauses_roadmap(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate(task_id="t1", objective="pass one")),
            _stage_success(_stage_delegate(task_id="t2", objective="pass two")),
        ]
    )
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
        max_stage_iterations=1, max_total_iterations=1,
    )

    assert state.status == RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED
    assert state.stages[0].status == StageStatus.INCOMPLETE_ITERATION_LIMIT
    assert len(state.stages[0].attempts) == 1

    manager._responses.append(_stage_success(_stage_complete()))
    resumed = resume_roadmap_run(
        project_root, state.roadmap_run_id, manager=manager, worker_plan_analyzers=[worker],
        max_total_iterations_override=10,
    )
    assert resumed.status == RoadmapStatus.PROJECT_COMPLETE
    assert resumed.max_total_iterations == 10


# ---------------------------------------------------------------------------
# S: roadmap driver's own project-operation claim does not self-deadlock,
# but DOES correctly serialize against a concurrent manual operation.
# ---------------------------------------------------------------------------


def test_roadmap_start_does_not_self_deadlock_on_its_own_claim(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    manager = _ScriptedStageManager([_stage_success(_stage_complete())])
    state = start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[_ReadOnlyPlanAnalyzer()])

    assert state.status == RoadmapStatus.PROJECT_COMPLETE
    loaded = load_initialized_project(project_root)
    from orch.recovery_claim import read_recovery_claim

    assert read_recovery_claim(loaded.orch_dir) is None


def test_concurrent_manual_operation_is_refused_while_roadmap_claim_held(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])
    loaded = load_initialized_project(project_root)

    held = acquire_recovery_claim(loaded.orch_dir, run_id="manual-op", host="test-host")
    try:
        manager = _ScriptedStageManager([_stage_success(_stage_complete())])
        with pytest.raises(Exception):
            start_roadmap_run(project_root, manager=manager, worker_plan_analyzers=[_ReadOnlyPlanAnalyzer()])
    finally:
        release_recovery_claim(loaded.orch_dir, process_id=held.process_id)


# ---------------------------------------------------------------------------
# Z: approval pause exposes exact run/approval linkage; resume continues
# the SAME stage/attempt afterward.
# ---------------------------------------------------------------------------


def test_approval_pause_exposes_linkage_and_resumes_same_stage(project_root: Path, registry: ProjectRegistry):
    from orch.executor import approve_run, resume_run
    from orch.permissions import DEFAULT_ACTION_POLICY, ActionType, PermissionEngine, PermissionOutcome

    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    policy = dict(DEFAULT_ACTION_POLICY)
    policy[ActionType.EDIT_FILE] = PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    engine = PermissionEngine(project_root, action_policy=policy)

    manager = _ScriptedStageManager([_stage_success(_stage_delegate())])
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])], engine=engine,
    )

    assert state.status == RoadmapStatus.WAITING_FOR_APPROVAL
    assert state.stages[0].status == StageStatus.WAITING_FOR_APPROVAL

    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    session = view.stages[0].sessions[0]
    assert session.pending_run_id is not None
    assert session.pending_approval_id is not None

    approve_outcome = approve_run(project_root, session.pending_run_id)
    assert approve_outcome.decided
    resume_outcome = resume_run(project_root, session.pending_run_id)
    assert resume_outcome.run is not None

    manager2 = _ScriptedStageManager([_stage_success(_stage_complete())])
    resumed = resume_roadmap_run(project_root, state.roadmap_run_id, manager=manager2, worker_plan_analyzers=[worker], engine=engine)
    assert resumed.status == RoadmapStatus.PROJECT_COMPLETE


# ---------------------------------------------------------------------------
# L/N: STAGE_FAILED blocker classification -- a generic manager
# `cannot_proceed` must never be labeled "provider"; the specific
# "verification" label requires real, structured evidence.
# ---------------------------------------------------------------------------


def test_generic_cannot_proceed_blocker_is_not_provider(project_root: Path, registry: ProjectRegistry):
    """A `cannot_proceed` decision with no `required_commands` on the
    delegated task has no structured evidence of a verification gap, so it
    classifies as the generic, provider-independent bucket -- never
    "provider" (the pre-fix behavior that mislabeled a real live incident).
    """
    _initialize(project_root, registry)
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])

    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate()),
            _stage_success(
                StageManagerDecision(
                    decision_type=StageManagerDecisionType.CANNOT_PROCEED, summary="stopping", reason="no clear path forward"
                )
            ),
        ]
    )
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert state.status == RoadmapStatus.STAGE_FAILED
    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    assert view.blockers == ("manager_cannot_proceed",)


def test_cannot_proceed_with_unmet_required_command_classifies_as_verification(
    project_root: Path, registry: ProjectRegistry
):
    """When the delegated task DID require a specific verification command
    and the worker's (echoed, read/edit-only) plan never satisfies it, the
    rich `describe_roadmap_run` view has real structured evidence of the
    gap -- so it (and ONLY it, never the bare/cheap status path) may
    classify this `cannot_proceed` as "verification".
    """
    _initialize(project_root, registry)
    _write_roadmap(
        project_root,
        [{"id": "verify", "title": "Final Verification", "objective": "Confirm everything works.",
          "acceptance_criteria": ["The complete pytest suite passes."]}],
    )

    required = (RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q")),)
    manager = _ScriptedStageManager(
        [
            _stage_success(_stage_delegate(required_commands=required)),
            _stage_success(
                StageManagerDecision(
                    decision_type=StageManagerDecisionType.CANNOT_PROCEED, summary="stopping",
                    reason="The acceptance criterion requiring the complete pytest suite to pass still lacks observed evidence.",
                )
            ),
        ]
    )
    worker = _StageEchoPlanAnalyzer()
    state = start_roadmap_run(
        project_root, manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert state.status == RoadmapStatus.STAGE_FAILED
    view = describe_roadmap_run(project_root, state.roadmap_run_id)
    assert view.blockers == ("verification",)

    # The bare, cheap (no evidence loaded) status path never upgrades to
    # "verification" on its own -- see `classify_stage_failure_blocker`'s
    # `verification_gap` default.
    from orch.api.schemas import roadmap_run_summary_from_state

    summary = roadmap_run_summary_from_state(state)
    assert summary.blockers == ("manager_cannot_proceed",)
