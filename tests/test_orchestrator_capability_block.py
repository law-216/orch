from __future__ import annotations

from pathlib import Path

from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import OrchestrationEventType, OrchestrationStatus
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanResponse, ProviderStatus

import orch.orchestrator as orchestrator_mod
from orch.orchestrator import run_orchestration_cycle

from tests.test_executor import (
    _initialize,
    _ScriptedPlanAnalyzer,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import _delegate, _ScriptedManager, _success_response


def _run_command_plan_dict(step_id: str = "s1") -> dict:
    """A schema-legal (v2) plan step that is NEVER executor-supported --
    `run_command` is command-bearing at the SCHEMA level but deliberately
    excluded from `orch.executor_capabilities.EXECUTOR_SUPPORTED_ACTION_TYPES`.
    """
    return {
        "summary": "Run an arbitrary command.",
        "steps": [
            {
                "step_id": step_id, "title": "Run a command", "description": "d",
                "proposed_action_type": "run_command", "target_paths": [],
                "command_spec": {"argv": ["echo", "hi"], "cwd": ".", "purpose": ""},
                "rationale": "", "depends_on": [],
            }
        ],
    }


def _install_dependency_plan_dict(step_id: str = "s1") -> dict:
    return {
        "summary": "Install a dependency.",
        "steps": [
            {
                "step_id": step_id, "title": "Install", "description": "d",
                "proposed_action_type": "install_dependency", "target_paths": [],
                "command_spec": {"argv": ["pip", "install", "x"], "cwd": ".", "purpose": ""},
                "rationale": "", "depends_on": [],
            }
        ],
    }


def _plan_response(plan_dict: dict, goal: str) -> PlanResponse:
    from orch.plan_model import parse_project_plan

    plan = parse_project_plan(plan_dict, goal=goal)
    return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


# ---------------------------------------------------------------------------
# W: worker planning prompt advertises ONLY executor-supported action
# types -- this is the direct root-cause fix (never needs a real provider;
# asserted against the actual prompt-building call chain).
# ---------------------------------------------------------------------------


def test_worker_planning_prompt_advertises_only_supported_action_types(project_root: Path, registry: ProjectRegistry):
    from orch.executor_capabilities import EXECUTOR_SUPPORTED_ACTION_TYPES
    from orch.providers.prompt import _step_schema_description
    from orch.project_planning import prepare_planning_session

    _initialize(project_root, registry)
    session = prepare_planning_session(
        project_root, "goal", supported_action_types=EXECUTOR_SUPPORTED_ACTION_TYPES,
    )
    assert session.supported_action_types == EXECUTOR_SUPPORTED_ACTION_TYPES

    # Check the narrowed "proposed_action_type" clause specifically --
    # NOT the whole prompt, since the (unrelated, schema-level) COMMAND_SPEC
    # RULES section always describes the full COMMAND_BEARING_ACTION_TYPES
    # set regardless of what the executor actually supports.
    narrowed_clause = _step_schema_description(EXECUTOR_SUPPORTED_ACTION_TYPES).split("COMMAND_SPEC RULES")[0]
    full_clause = _step_schema_description(None).split("COMMAND_SPEC RULES")[0]

    assert '"run_command"' not in narrowed_clause
    assert '"install_dependency"' not in narrowed_clause
    assert '"read_file"' in narrowed_clause
    assert '"create_directory"' in narrowed_clause
    assert '"run_command"' in full_clause  # the unnarrowed form still has it


def test_plain_orch_plan_still_advertises_full_vocabulary_unchanged(project_root: Path, registry: ProjectRegistry):
    """`supported_action_types=None` (the default, every ordinary `orch
    plan` call) must remain byte-for-byte the full vocabulary -- never
    narrowed just because this milestone exists.
    """
    from orch.project_planning import prepare_planning_session
    from orch.providers.prompt import build_planning_prompt

    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "goal")
    assert session.supported_action_types is None

    prompt = build_planning_prompt(session.goal, session.loaded_project.profile, session.snapshot)
    assert '"run_command"' in prompt


# ---------------------------------------------------------------------------
# J: first unsupported-action refusal -> ONE capability-aware replan is
# allowed (the manager IS asked to evaluate it and may delegate again).
# ---------------------------------------------------------------------------


def test_single_unsupported_action_refusal_still_reaches_manager_evaluation(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    manager = _ScriptedManager(
        [
            _success_response(_delegate(task_id="t1")),
            _success_response(ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="give up", reason="no supported approach")),
        ]
    )
    worker = _ScriptedPlanAnalyzer([_plan_response(_run_command_plan_dict(), "goal")])

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker])

    # The manager WAS asked to evaluate the refusal (one capability-aware
    # replan opportunity) -- both scripted responses were consumed.
    assert len(manager.evaluation_requests) == 1
    eval_request = manager.evaluation_requests[0]
    assert eval_request.execution_summary.unsupported_action_types == ("run_command",)
    assert session.status == OrchestrationStatus.CANNOT_PROCEED


# ---------------------------------------------------------------------------
# K: the SAME unsupported capability required on two consecutive
# iterations -> BLOCKED_CAPABILITY, WITHOUT a third manager call.
# ---------------------------------------------------------------------------


def test_same_unsupported_capability_twice_in_a_row_blocks_without_third_manager_call(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    manager = _ScriptedManager(
        [
            _success_response(_delegate(task_id="t1")),
            # Consumed by evaluate_result for iteration 1's refusal -- this
            # IS the one allowed capability-aware replan.
            _success_response(_delegate(task_id="t2", objective="try a different run_command approach")),
            # Deliberately NOT a third response -- if the orchestrator ever
            # tried to call evaluate_result a second time, `_ScriptedManager`
            # would raise AssertionError and fail this test.
        ]
    )
    worker = _ScriptedPlanAnalyzer(
        [_plan_response(_run_command_plan_dict("s1"), "goal"), _plan_response(_run_command_plan_dict("s1"), "goal")]
    )

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker])

    assert session.status == OrchestrationStatus.BLOCKED_CAPABILITY
    assert len(manager.evaluation_requests) == 1  # never asked a third time
    assert any(e.event_type == OrchestrationEventType.CAPABILITY_BLOCKED for e in session.events)
    assert "run_command" in session.error_message


# ---------------------------------------------------------------------------
# W: a DIFFERENT missing capability on the next iteration does NOT block --
# it is treated as a fresh capability discovery.
# ---------------------------------------------------------------------------


def test_different_unsupported_capability_does_not_block(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    manager = _ScriptedManager(
        [
            _success_response(_delegate(task_id="t1")),
            _success_response(_delegate(task_id="t2", objective="try installing something instead")),
            _success_response(ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="give up", reason="no supported approach")),
        ]
    )
    worker = _ScriptedPlanAnalyzer(
        [_plan_response(_run_command_plan_dict("s1"), "goal"), _plan_response(_install_dependency_plan_dict("s1"), "goal")]
    )

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker])

    # Reached the SECOND evaluation (never blocked after the first,
    # different-capability refusal) and consumed all three responses.
    assert len(manager.evaluation_requests) == 2
    assert manager.evaluation_requests[0].execution_summary.unsupported_action_types == ("run_command",)
    assert manager.evaluation_requests[1].execution_summary.unsupported_action_types == ("install_dependency",)
    assert session.status == OrchestrationStatus.CANNOT_PROCEED
