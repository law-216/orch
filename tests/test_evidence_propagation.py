"""Tests that the manager AUTOMATICALLY receives `OrchestrationEvidence` --
see `orch.orchestrator._build_evidence` and this milestone's core fix for
the TaskFlow smoke ("the human was used as a database"). No real
provider/model calls -- fully scripted, matching `tests/test_orchestrator.py`'s
conventions.
"""

from __future__ import annotations

from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestrator import run_orchestration_cycle
from orch.plan_model import parse_project_plan
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanRequest, PlanResponse, ProviderStatus

from tests.test_executor import (
    _initialize,
    _real_test_content,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import _delegate, _success_response, _ScriptedManager


def _plan_dict_with_edit_and_question() -> dict:
    return {
        "summary": "Replace placeholder tests.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "Edit", "description": "d", "proposed_action_type": "edit_file",
             "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"]},
        ],
        "structured_questions": [
            {"question_id": "q1", "text": "Should the helper be named _fmt?", "classification": "routine_implementation"}
        ],
    }


class _EchoPlanAnalyzer(_ScriptedPlanAnalyzer):
    def __init__(self) -> None:
        super().__init__([])

    def plan(self, request: PlanRequest) -> PlanResponse:
        plan = parse_project_plan(_plan_dict_with_edit_and_question(), goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


def _edit_change_set() -> ChangeSet:
    return ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )


def test_manager_evaluation_receives_worker_question_and_file_evidence(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    delegate = _delegate()
    evaluation = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager = _ScriptedManager([_success_response(delegate), _success_response(evaluation)])
    worker = _EchoPlanAnalyzer()

    session = run_orchestration_cycle(
        project_root, "Add real tests", manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert session.status.value == "cycle_complete"
    assert len(manager.evaluation_requests) == 1
    evidence = manager.evaluation_requests[0].evidence

    # The worker's routine question is automatically present -- the
    # manager never has to ask "what did the worker ask?".
    assert len(evidence.worker_questions) == 1
    assert evidence.worker_questions[0].text == "Should the helper be named _fmt?"
    assert evidence.worker_questions[0].resolved is True

    # The real file change (with its hash / content_changed / rollback
    # state) is automatically present.
    assert len(evidence.runs) == 1
    file_changes = evidence.runs[0].file_changes
    assert any(fc.relative_path == "tests/test_converter.py" and fc.content_changed for fc in file_changes)

    assert evidence.rollback.complete is True

    # The GOAL prompt (first call) had no evidence yet -- nothing has
    # happened yet at that point.
    assert manager.goal_requests[0].evidence.is_empty is True
