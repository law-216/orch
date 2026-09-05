"""Tests for worker plan-question classification routing -- see
`orch.orchestrator`'s "WORKER-RAISED QUESTION ROUTING" and
`orch.question_classification`.

No real provider/model calls -- fully scripted managers/analyzers, exactly
matching the conventions established in `tests/test_orchestrator.py`.
"""

from __future__ import annotations

from pathlib import Path

from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import OrchestrationStatus
from orch.orchestrator import resume_orchestration_cycle, run_orchestration_cycle, submit_human_answers
from orch.plan_model import parse_project_plan
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanRequest, PlanResponse, ProviderStatus

from tests.test_executor import (
    _initialize,
    _ScriptedPlanAnalyzer,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import _delegate, _success_response, _ScriptedManager


def _plan_dict_with_question(classification: str, *, extra_steps: bool = True) -> dict:
    steps = [
        {
            "step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
            "target_paths": ["README.md"], "command_spec": None, "rationale": "", "depends_on": [],
        }
    ]
    return {
        "summary": "Do the thing.",
        "steps": steps,
        "structured_questions": [{"question_id": "q1", "text": "Should this use snake_case?", "classification": classification}],
    }


def _plan_dict_no_questions() -> dict:
    return {
        "summary": "Do the thing.",
        "steps": [
            {
                "step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
                "target_paths": ["README.md"], "command_spec": None, "rationale": "", "depends_on": [],
            }
        ],
    }


class _RecordingPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Records every `PlanRequest` (so a test can assert `human_answers`
    reached the worker prompt) and returns scripted plan dicts in order.
    """

    def __init__(self, plan_dicts: list[dict]) -> None:
        super().__init__([])
        self._plan_dicts = list(plan_dicts)
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.received_requests.append(request)
        data = self._plan_dicts.pop(0)
        plan = parse_project_plan(data, goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


# ---------------------------------------------------------------------------
# A/B. ROUTINE_IMPLEMENTATION -> never pauses; recorded, already resolved.
# ---------------------------------------------------------------------------


def test_routine_question_does_not_pause_and_is_recorded_resolved(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    delegate = _delegate()
    evaluation = ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="stop", reason="test stop")
    manager = _ScriptedManager([_success_response(delegate), _success_response(evaluation)])
    worker = _RecordingPlanAnalyzer([_plan_dict_with_question("routine_implementation")])

    session = run_orchestration_cycle(
        project_root, "Do the thing", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
    )

    # Never paused for human input at any point in this cycle.
    assert session.status != OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.human_questions == ()

    assert len(session.plan_questions) == 1
    recorded = session.plan_questions[0]
    assert recorded.text == "Should this use snake_case?"
    assert recorded.classification.value == "routine_implementation"
    assert recorded.resolved is True
    assert recorded.resolution_source == "orch_conservative_default"

    # The plan still proceeded to execution (worker result stayed a real plan).
    assert session.worker_results[0].kind.value == "proposed_plan"


# ---------------------------------------------------------------------------
# C. HUMAN_DECISION_REQUIRED -> pauses immediately, no extra manager call.
# ---------------------------------------------------------------------------


def test_human_decision_required_question_pauses_without_extra_manager_call(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    delegate = _delegate()
    # Only ONE manager response scripted -- if the orchestrator wrongly
    # called evaluate_result before pausing, `_ScriptedManager` would raise
    # on an empty queue.
    manager = _ScriptedManager([_success_response(delegate)])
    worker = _RecordingPlanAnalyzer([_plan_dict_with_question("human_decision_required")])

    session = run_orchestration_cycle(
        project_root, "Do the thing", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
    )

    assert session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.human_questions == ("Should this use snake_case?",)
    assert len(manager.goal_requests) == 1
    assert len(manager.evaluation_requests) == 0

    assert len(session.plan_questions) == 1
    assert session.plan_questions[0].resolved is False
    assert session.plan_questions[0].classification.value == "human_decision_required"

    # --- human answers, then resume: the worker gets the answer, and the
    # plan question record is durably marked resolved by "human".
    answer_outcome = submit_human_answers(project_root, session.orchestration_id, ["Yes, use snake_case."])
    assert answer_outcome.recorded is True
    assert answer_outcome.session.plan_questions[0].resolved is True
    assert answer_outcome.session.plan_questions[0].resolution_source == "human"
    assert answer_outcome.session.plan_questions[0].resolution_text == "Yes, use snake_case."

    evaluation = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager._responses.append(_success_response(evaluation))
    worker._plan_dicts.append(_plan_dict_no_questions())

    resumed = resume_orchestration_cycle(
        project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
    )
    assert resumed.resumed is True
    # The SECOND plan() call (the re-plan after the human's answer) must
    # have received the answer -- never a silent re-ask with no new
    # context.
    assert len(worker.received_requests) == 2
    assert worker.received_requests[1].human_answers[0].answer == "Yes, use snake_case."
    assert resumed.session.status != OrchestrationStatus.AWAITING_HUMAN_INPUT


# ---------------------------------------------------------------------------
# D. CAPABILITY_LIMITATION -> recorded as evidence, never pauses the human.
# ---------------------------------------------------------------------------


def test_capability_classified_question_never_pauses_human(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    delegate = _delegate()
    evaluation = ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="stop", reason="test stop")
    manager = _ScriptedManager([_success_response(delegate), _success_response(evaluation)])
    worker = _RecordingPlanAnalyzer([_plan_dict_with_question("capability_limitation")])

    session = run_orchestration_cycle(
        project_root, "Do the thing", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[],
    )

    assert session.status != OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.human_questions == ()
    assert len(session.plan_questions) == 1
    assert session.plan_questions[0].resolved is True
    assert session.plan_questions[0].resolution_source == "capability_handling"
