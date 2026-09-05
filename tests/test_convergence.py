"""Tests for evidence-fingerprint convergence detection/enforcement -- see
`orch.convergence` and `orch.orchestrator`'s "CONVERGENCE ENFORCEMENT, NOT
INFERENCE". No real provider/model calls -- fully scripted, matching
`tests/test_orchestrator.py`'s conventions.

Distinct from the PRE-EXISTING exact-duplicate-task protection
(`orch.orchestrator._is_duplicate_delegate`, `DUPLICATE_TASK_DETECTED`):
that fires on an EXACT structural repeat of objective/instructions/etc, one
iteration sooner than this milestone's threshold. To exercise convergence
detection specifically (not the pre-existing exact-duplicate path), the
scripted objectives below vary only in trivial formatting (case/whitespace/
trailing punctuation) -- different exact strings, same normalized
fingerprint -- exactly the "trivial wording changes must not bypass
convergence protection" case this milestone calls out.
"""

from __future__ import annotations

from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import OrchestrationStatus
from orch.orchestrator import run_orchestration_cycle
from orch.project_registry import ProjectRegistry

from tests.test_executor import (
    _initialize,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import _EchoGoalPlanAnalyzer, _success_response, _ScriptedManager


def _delegate_variant(task_id: str, suffix: str) -> ManagerDecision:
    """A delegate decision whose objective/instructions vary only in
    trivial formatting from one call to the next -- see module docstring.
    """
    return ManagerDecision(
        decision_type=ManagerDecisionType.DELEGATE_TASK, summary="delegating", task_id=task_id,
        objective=f"Add real tests{suffix}", instructions=f"Replace the placeholder test with a real one{suffix}",
    )


def test_no_progress_triggers_forced_notice_then_convergence_block(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    # 1 initial delegate + 4 evaluate-triggered delegates -- the 4th
    # evaluate call receives force_convergence_notice=True (the previous 3
    # evaluate calls all recorded the same normalized objective and no
    # material evidence delta) and STILL proposes an equivalent task, so
    # Orch blocks rather than dispatching a 5th worker task.
    manager = _ScriptedManager(
        [
            _success_response(_delegate_variant("t1", "")),
            _success_response(_delegate_variant("t2", ".")),
            _success_response(_delegate_variant("t3", "  ")),
            _success_response(_delegate_variant("t4", "!")),
            _success_response(_delegate_variant("t5", "?")),
        ]
    )
    # A read-only worker plan -- no file mutation, so evidence never
    # materially changes between iterations regardless of run ID.
    worker = _ScriptedPlanAnalyzer([])

    from orch.plan_model import parse_project_plan
    from orch.providers.base import PlanResponse, ProviderStatus

    class _ReadOnlyPlanAnalyzer(_ScriptedPlanAnalyzer):
        def __init__(self) -> None:
            super().__init__([])
            self.calls = 0

        def plan(self, request):
            self.calls += 1
            data = {
                "summary": "Inspect only.",
                "steps": [
                    {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
                     "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
                ],
            }
            plan = parse_project_plan(data, goal=request.goal)
            return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")

    worker = _ReadOnlyPlanAnalyzer()

    session = run_orchestration_cycle(
        project_root, "Add real tests for the converter", manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[], max_iterations=10,
    )

    assert session.status == OrchestrationStatus.CONVERGENCE_BLOCKED
    # Exactly 4 worker tasks dispatched (t1..t4) -- the 5th scripted
    # response (for a would-be t5) is never consumed.
    assert worker.calls == 4
    assert len(session.convergence_log) == 4
    assert all(not r.material_delta for r in session.convergence_log)
    # All 4 share the same normalized objective fingerprint despite
    # different exact text.
    assert len({r.objective_fingerprint for r in session.convergence_log}) == 1

    # The manager only received the forced-convergence notice starting at
    # the 4th evaluate call (the first 3 evaluations established the
    # repeated-no-progress pattern; only then does Orch warn) -- never a
    # separate extra round-trip beyond what was already scheduled.
    assert len(manager.evaluation_requests) == 4
    assert [r.force_convergence_notice for r in manager.evaluation_requests] == [False, False, False, True]


def test_material_progress_never_blocks_despite_similar_wording(project_root: Path, registry: ProjectRegistry):
    """Each iteration produces a GENUINELY different file edit -- material
    evidence delta every time -- so convergence must never trigger even
    though the objective wording is trivially similar each round.
    """
    _initialize(project_root, registry)

    manager = _ScriptedManager(
        [
            _success_response(_delegate_variant("t1", "")),
            _success_response(_delegate_variant("t2", ".")),
            _success_response(_delegate_variant("t3", "  ")),
            _success_response(ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")),
        ]
    )
    worker = _EchoGoalPlanAnalyzer()

    def _edit_change_set(content: str) -> ChangeSet:
        return ChangeSet(
            step_id="s2",
            changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=content),),
        )

    generator = _ScriptedChangeGenerator(
        [
            _success(_edit_change_set("def test_real():\n    assert 1 == 1\n")),
            _success(_edit_change_set("def test_real():\n    assert 2 == 2\n")),
            _success(_edit_change_set("def test_real():\n    assert 3 == 3\n")),
        ]
    )

    session = run_orchestration_cycle(
        project_root, "Add real tests for the converter", manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[generator], max_iterations=10,
    )

    assert session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(session.convergence_log) == 3
    assert all(r.material_delta for r in session.convergence_log)


def test_materially_different_objective_after_notice_is_allowed(project_root: Path, registry: ProjectRegistry):
    """After 3 stuck (no-progress) iterations trigger the forced notice, a
    GENUINELY different follow-up objective must be allowed to proceed --
    convergence blocking must never punish real course-correction.
    """
    _initialize(project_root, registry)

    from orch.plan_model import parse_project_plan
    from orch.providers.base import PlanResponse, ProviderStatus

    class _ReadOnlyPlanAnalyzer(_ScriptedPlanAnalyzer):
        def __init__(self) -> None:
            super().__init__([])
            self.calls = 0

        def plan(self, request):
            self.calls += 1
            data = {
                "summary": "Inspect only.",
                "steps": [
                    {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
                     "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
                ],
            }
            plan = parse_project_plan(data, goal=request.goal)
            return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")

    worker = _ReadOnlyPlanAnalyzer()

    different_task = ManagerDecision(
        decision_type=ManagerDecisionType.DELEGATE_TASK, summary="delegating", task_id="t4",
        objective="Investigate the README instead", instructions="Read README.md and summarize it",
    )
    manager = _ScriptedManager(
        [
            _success_response(_delegate_variant("t1", "")),
            _success_response(_delegate_variant("t2", ".")),
            _success_response(_delegate_variant("t3", "  ")),
            _success_response(different_task),
            _success_response(ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="stop", reason="test stop")),
        ]
    )

    session = run_orchestration_cycle(
        project_root, "Add real tests for the converter", manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[], max_iterations=10,
    )

    # Never blocked -- the 4th delegate was materially different.
    assert session.status != OrchestrationStatus.CONVERGENCE_BLOCKED
    assert worker.calls == 4
