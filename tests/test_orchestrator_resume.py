from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.executor import approve_run, resume_run
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import IterationStage, OrchestrationStatus
from orch.permissions import DEFAULT_ACTION_POLICY, ActionType, PermissionEngine, PermissionOutcome
from orch.project_loader import load_initialized_project
from orch.project_registry import ProjectRegistry
from orch.providers.base import PlanRequest, PlanResponse, ProviderAvailability, ProviderStatus
from orch.providers.manager_base import ManagerResponse
from orch.recovery_claim import acquire_recovery_claim
from orch.run_loader import load_run
from orch.run_model import RunStatus

from orch.errors import OrchestrationClaimHeldError
from orch.orchestrator import resume_orchestration_cycle, run_orchestration_cycle, submit_human_answers

from tests.test_executor import (
    PYTHON,
    _initialize,
    _plan_dict,
    _real_test_content,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import (
    _delegate,
    _edit_change_set,
    _EchoGoalPlanAnalyzer,
    _ScriptedManager,
    _success_response,
    _worker_plan_dict,
)


def _second_edit_plan_dict() -> dict:
    return {
        "summary": "s2",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "Edit again", "description": "d", "proposed_action_type": "edit_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"]},
        ],
    }


def _second_change_set() -> ChangeSet:
    return ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="src/converter.py", new_content="def fahrenheit_to_celsius(v):\n    return (v - 32) * 5 / 9 * 2\n"),),
    )


class _TwoPlansAnalyzer(_ScriptedPlanAnalyzer):
    """Returns `_worker_plan_dict()` on the first call and
    `_second_edit_plan_dict()` on the second -- lets a two-iteration test
    give each iteration a genuinely different plan.
    """

    def __init__(self) -> None:
        super().__init__([])
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        from orch.plan_model import parse_project_plan

        self.received_requests.append(request)
        plan_dict = _worker_plan_dict() if len(self.received_requests) == 1 else _second_edit_plan_dict()
        plan = parse_project_plan(plan_dict, goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


# ---------------------------------------------------------------------------
# 27. Happy multi-iteration (two genuinely successful iterations).
# ---------------------------------------------------------------------------


def test_two_successful_iterations_then_goal_complete(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    delegate_a = _delegate(task_id="tA", objective="Add tests")
    delegate_b = _delegate(task_id="tB", objective="Improve implementation")
    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="both done")
    manager = _ScriptedManager([_success_response(delegate_a), _success_response(delegate_b), _success_response(complete)])
    worker = _TwoPlansAnalyzer()

    session = run_orchestration_cycle(
        project_root, "Improve the converter", manager=manager,
        worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set()), _success(_second_change_set())])],
    )

    assert session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert session.current_iteration == 2
    assert len(worker.received_requests) == 2
    assert len(session.run_ids) == 2
    assert len(session.plan_ids) == 2
    assert len(manager.goal_requests) == 1
    assert len(manager.evaluation_requests) == 2
    assert [i.stage for i in session.iterations] == [IterationStage.EVALUATED, IterationStage.EVALUATED]
    assert [i.iteration_number for i in session.iterations] == [1, 2]

    loaded = load_initialized_project(project_root)
    for run_id in session.run_ids:
        assert load_run(loaded.orch_dir, run_id).status == RunStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# 31. Provider wait stages -- A (analyze_goal), B (worker plan), C (evaluate_result).
# ---------------------------------------------------------------------------


def test_provider_wait_at_initial_analyze_goal_then_resume(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([ManagerResponse(status=ProviderStatus.USAGE_LIMITED, provider_name="openai", message="usage limited")])

    session = run_orchestration_cycle(project_root, "goal", manager=manager)
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.pending_provider_wait.invocation_type == "analyze_goal"
    assert session.iterations == ()

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager2)
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.GOAL_ALREADY_COMPLETE
    assert len(manager2.goal_requests) == 1


def test_provider_wait_at_worker_plan_then_resume_never_recalls_manager(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])

    class _FlakyOnceAnalyzer(_ScriptedPlanAnalyzer):
        def __init__(self) -> None:
            super().__init__([])
            self.attempts = 0

        def plan(self, request: PlanRequest) -> PlanResponse:
            from orch.plan_model import parse_project_plan

            self.attempts += 1
            if self.attempts == 1:
                return PlanResponse(status=ProviderStatus.AUTH_REQUIRED, provider_name="claude", message="not logged in")
            plan = parse_project_plan(_worker_plan_dict(), goal=request.goal)
            return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")

    worker = _FlakyOnceAnalyzer()
    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.pending_provider_wait.role == "worker"
    assert session.pending_provider_wait.invocation_type == "plan"
    assert len(manager.goal_requests) == 1  # analyze_goal already succeeded, never repeated

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    # Re-use the SAME manager instance -- it must NOT be asked analyze_goal again.
    manager._responses.append(_success_response(complete))
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert worker.attempts == 2
    assert len(manager.goal_requests) == 1  # still just once, total


def test_provider_wait_at_evaluate_result_then_resume_never_reruns_worker_or_execution(project_root: Path, registry: ProjectRegistry):
    """Most important provider-wait case -- see this milestone's "resume
    after provider limit" requirement C: after resuming a paused
    `evaluate_result`, the worker is NOT called again and the run is NOT
    executed again.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), ManagerResponse(status=ProviderStatus.USAGE_LIMITED, provider_name="openai", message="usage limited")])
    worker = _EchoGoalPlanAnalyzer()

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.pending_provider_wait.role == "manager"
    assert session.pending_provider_wait.invocation_type == "evaluate_result"
    assert len(session.run_ids) == 1
    assert len(worker.received_requests) == 1

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager._responses.append(_success_response(complete))
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([])])
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(worker.received_requests) == 1  # never called again
    assert len(outcome.session.run_ids) == 1  # never executed again


# ---------------------------------------------------------------------------
# 32. Approval resume.
# ---------------------------------------------------------------------------


def test_approval_pause_then_resume_reuses_run_result_and_continues_loop(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])
    worker = _EchoGoalPlanAnalyzer()
    engine = PermissionEngine(project_root, action_policy={**DEFAULT_ACTION_POLICY, ActionType.EDIT_FILE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED})

    session = run_orchestration_cycle(project_root, "goal", manager=manager, engine=engine, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.WAITING_FOR_APPROVAL
    assert session.iterations[-1].stage == IterationStage.RUN_WAITING_FOR_APPROVAL

    # Resuming orchestration BEFORE the run itself is approved must leave
    # it exactly where it was -- never re-planning/re-executing.
    outcome_early = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker])
    assert outcome_early.resumed is True
    assert outcome_early.session.status == OrchestrationStatus.WAITING_FOR_APPROVAL
    assert len(worker.received_requests) == 1

    approve_run(project_root, session.pending_run_id)
    resume_run(project_root, session.pending_run_id)

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager._responses.append(_success_response(complete))
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([])])
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(worker.received_requests) == 1  # never re-planned
    assert len(outcome.session.run_ids) == 1  # never re-executed
    assert outcome.session.iterations[-1].stage == IterationStage.EVALUATED


# ---------------------------------------------------------------------------
# 33. Human input (single and multiple questions).
# ---------------------------------------------------------------------------


def test_human_input_single_question_answer_resume(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    ask = ManagerDecision(decision_type=ManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need info", questions=("Which auth provider?",))
    manager = _ScriptedManager([_success_response(ask)])

    session = run_orchestration_cycle(project_root, "Add auth", manager=manager)
    assert session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.human_questions == ("Which auth provider?",)

    answer_outcome = submit_human_answers(project_root, session.orchestration_id, ["OAuth2"])
    assert answer_outcome.recorded is True
    assert answer_outcome.session.human_answers[-1].question == "Which auth provider?"
    assert answer_outcome.session.human_answers[-1].answer == "OAuth2"
    assert answer_outcome.session.human_questions == ()

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="ok")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager2)
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.GOAL_ALREADY_COMPLETE

    request = manager2.goal_requests[0]
    assert request.goal == "Add auth"  # original goal never touched
    assert request.human_answers[0].answer == "OAuth2"


def test_human_input_multiple_questions_require_matching_answer_count(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    ask = ManagerDecision(
        decision_type=ManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need info",
        questions=("Which auth provider?", "Which database?"),
    )
    manager = _ScriptedManager([_success_response(ask)])
    session = run_orchestration_cycle(project_root, "Add auth", manager=manager)
    assert session.human_questions == ("Which auth provider?", "Which database?")

    mismatched = submit_human_answers(project_root, session.orchestration_id, ["OAuth2"])
    assert mismatched.recorded is False
    assert mismatched.refusals[0].code.value == "answer_count_mismatch"

    matched = submit_human_answers(project_root, session.orchestration_id, ["OAuth2", "Postgres"])
    assert matched.recorded is True
    assert [a.answer for a in matched.session.human_answers] == ["OAuth2", "Postgres"]


def test_human_input_mid_loop_from_evaluation_never_reruns_worker(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    ask = ManagerDecision(decision_type=ManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need info", questions=("Continue how?",))
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(ask)])
    worker = _EchoGoalPlanAnalyzer()

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.iterations[-1].stage == IterationStage.EVALUATED  # this iteration IS closed

    submit_human_answers(project_root, session.orchestration_id, ["Wrap up"])
    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager._responses.append(_success_response(complete))
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker])
    assert outcome.resumed is True
    # This is a RE-EVALUATION of iteration 1 (via evaluate_result, now with
    # the human's answer) -- CYCLE_COMPLETE, not GOAL_ALREADY_COMPLETE
    # (which is reserved for a GOAL_COMPLETE reached via analyze_goal).
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(worker.received_requests) == 1  # never re-planned for the closed iteration
    assert len(manager.evaluation_requests) == 2  # the original NEEDS_HUMAN_INPUT ask + the re-ask with the answer
    assert manager.evaluation_requests[-1].human_answers[0].answer == "Wrap up"


def test_human_input_after_execution_refusal_resume_does_not_repeat_start_run(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """See module docstring "HUMAN INPUT AFTER EXECUTION REFUSAL": a
    refused (no-`RunRecord`) iteration's evaluation may itself return
    `NEEDS_HUMAN_INPUT`. A later resume must re-derive the SAME bounded
    refusal evidence and evaluate again WITH the human's answer -- without
    ever fabricating a `RunRecord`, and without repeating the worker or
    `start_run`.
    """
    _initialize(project_root, registry)
    import orch.executor as executor_mod

    monkeypatch.setattr(executor_mod, "is_orch_source_repository", lambda root: True)

    ask = ManagerDecision(decision_type=ManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need info", questions=("Proceed anyway?",))
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(ask)])
    worker = _EchoGoalPlanAnalyzer()

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )
    assert session.status == OrchestrationStatus.AWAITING_HUMAN_INPUT
    assert session.run_ids == ()  # refused before any RunRecord was ever created
    assert session.iterations[-1].stage == IterationStage.EVALUATED
    assert session.iterations[-1].run_id is None
    assert session.iterations[-1].execution_refusal_reasons is not None
    assert len(worker.received_requests) == 1

    answer_outcome = submit_human_answers(project_root, session.orchestration_id, ["Yes, proceed"])
    assert answer_outcome.recorded is True

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager2, worker_plan_analyzers=[worker])
    assert outcome.resumed is True
    assert len(worker.received_requests) == 1  # worker NOT called again
    assert len(manager2.evaluation_requests) == 1  # re-evaluated with the SAME refusal evidence
    assert manager2.evaluation_requests[0].human_answers[0].answer == "Yes, proceed"
    assert manager2.evaluation_requests[0].execution_summary.refusal_reasons == session.iterations[-1].execution_refusal_reasons
    # ORCH'S OBSERVED STATE IS AUTHORITATIVE: still no successful execution,
    # so a GOAL_COMPLETE decision cannot mean CYCLE_COMPLETE.
    assert outcome.session.status == OrchestrationStatus.EXECUTION_FAILED
    assert outcome.session.run_ids == ()  # never fabricated a RunRecord


def test_crash_during_evaluate_result_after_refusal_resume_may_retry_the_provider_call(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """Closes the one remaining untested crash window -- see module
    docstring "EXACTLY-ONCE STAGE HANDLING": worker planning completed ->
    `start_run` refuses before any `RunRecord` is created -> the bounded
    `execution_refusal_reasons` are durably persisted on `IterationRecord`
    -> `manager.evaluate_result` is invoked -> the process/provider is
    interrupted BEFORE that response is ever durably persisted.

    LOCAL completed stages (the refusal itself, already persisted) must
    NEVER be repeated: the worker is not asked again, planning is not
    repeated, `start_run` is not called again, and no `RunRecord` is ever
    fabricated -- the SAME persisted refusal evidence is reused. But the
    AMBIGUOUS `evaluate_result` call itself -- for which no response was
    ever durably persisted -- MAY be retried on resume; this is
    intentional at-least-once behavior for provider calls (see that
    section), never claimed to be exactly-once.
    """
    _initialize(project_root, registry)
    import orch.executor as executor_mod

    monkeypatch.setattr(executor_mod, "is_orch_source_repository", lambda root: True)

    manager1 = _ScriptedManager([_success_response(_delegate())])
    worker = _EchoGoalPlanAnalyzer()

    evaluate_calls = {"n": 0}

    def _crash_on_evaluate(request):
        evaluate_calls["n"] += 1
        # The request WAS sent to the provider -- just no response was
        # ever durably persisted before the simulated crash.
        manager1.evaluation_requests.append(request)
        raise RuntimeError("simulated crash during evaluate_result, before response was persisted")

    monkeypatch.setattr(manager1, "evaluate_result", _crash_on_evaluate)

    with pytest.raises(RuntimeError, match="simulated crash during evaluate_result"):
        run_orchestration_cycle(
            project_root, "goal", manager=manager1, worker_plan_analyzers=[worker],
            worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
        )

    assert evaluate_calls["n"] == 1
    assert len(worker.received_requests) == 1  # planning happened exactly once, before the refusal

    loaded = load_initialized_project(project_root)
    from orch.orchestration_state import load_orchestration, orchestrations_dir

    saved_id = next(p.stem for p in orchestrations_dir(loaded.orch_dir).glob("*.json"))
    crashed_session = load_orchestration(loaded.orch_dir, saved_id)
    assert crashed_session.status == OrchestrationStatus.RUNNING
    assert crashed_session.iterations[-1].stage == IterationStage.RUN_STARTED  # never advanced to EVALUATED
    assert crashed_session.iterations[-1].run_id is None  # refused before any RunRecord was ever created
    refusal_reasons = crashed_session.iterations[-1].execution_refusal_reasons
    assert refusal_reasons is not None  # the bounded refusal evidence WAS durably persisted
    assert crashed_session.run_ids == ()

    complete = ManagerDecision(decision_type=ManagerDecisionType.CANNOT_PROCEED, summary="stop", reason="self-repository block")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(project_root, saved_id, manager=manager2, worker_plan_analyzers=[worker])

    assert outcome.resumed is True
    assert len(worker.received_requests) == 1  # worker NOT called again -- planning NOT repeated
    # start_run was NOT called again -- no RunRecord was ever fabricated.
    assert outcome.session.run_ids == ()
    from orch.run_loader import list_runs

    assert list_runs(loaded.orch_dir) == ()

    # The provider call itself MAY be retried -- and was, exactly once here
    # -- with the SAME bounded refusal evidence, never a fabricated one.
    assert len(manager2.evaluation_requests) == 1
    assert manager2.evaluation_requests[0].execution_summary.refusal_reasons == refusal_reasons
    assert manager2.evaluation_requests[0].original_goal == "goal"  # original human goal remains unchanged
    # The manager's decision is advisory data, faithfully recorded, but
    # Orch's own observed state (a refused, never-executed iteration) is
    # what actually drives the final status -- see module docstring
    # "ORCH'S OBSERVED STATE IS AUTHORITATIVE".
    assert outcome.session.manager_decisions[-1].decision_type == ManagerDecisionType.CANNOT_PROCEED
    assert outcome.session.status == OrchestrationStatus.CANNOT_PROCEED
    assert outcome.session.error_message == "self-repository block"


# ---------------------------------------------------------------------------
# 35. Crash/resume stages -- constructed persisted states, no real process kill.
# ---------------------------------------------------------------------------


def test_resume_from_worker_completed_stage_does_not_recall_worker(project_root: Path, registry: ProjectRegistry, monkeypatch):
    """Simulates a driver-process CRASH right after this iteration's run ID
    was durably RESERVED but before `start_run` ever RETURNED -- see module
    docstring "DURABLY RESERVE RUN ID BEFORE EXECUTION": `_advance_reserve_run`
    persists the reservation (stage `RUN_STARTED`, `run_id` set) BEFORE
    `_advance_run_started` ever calls `start_run`, so a crash inside/around
    that call leaves `status == RUNNING` with the iteration already at
    `RUN_STARTED` and its reserved `run_id` recorded -- which
    `OrchestrationStatus.is_resumable` explicitly treats as resumable for
    exactly this reason. The crash is simulated by making `start_run`
    raise on its first call only, so the underlying plan/project are
    genuinely never touched -- exactly like a real hard kill.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])
    worker = _EchoGoalPlanAnalyzer()

    import orch.orchestrator as orchestrator_mod

    real_start_run = orchestrator_mod.start_run
    call_count = {"n": 0}

    def _crash_once(*args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated hard crash inside start_run")
        return real_start_run(*args, **kwargs)

    monkeypatch.setattr(orchestrator_mod, "start_run", _crash_once)

    with pytest.raises(RuntimeError, match="simulated hard crash"):
        run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])

    loaded = load_initialized_project(project_root)
    from orch.orchestration_state import load_orchestration, orchestrations_dir

    saved_id = next(p.stem for p in orchestrations_dir(loaded.orch_dir).glob("*.json"))
    crashed_session = load_orchestration(loaded.orch_dir, saved_id)
    assert crashed_session.status == OrchestrationStatus.RUNNING
    assert crashed_session.iterations[-1].stage == IterationStage.RUN_STARTED
    reserved_run_id = crashed_session.iterations[-1].run_id
    assert reserved_run_id is not None  # the reservation persisted BEFORE start_run was ever called
    assert crashed_session.run_ids == ()  # never appended -- start_run itself never returned
    assert len(worker.received_requests) == 1  # the worker planning call itself already completed

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(project_root, saved_id, manager=manager2, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert outcome.resumed is True
    # The worker was NOT asked to plan again -- resume moved straight from
    # RUN_STARTED to executing the ALREADY-reserved run ID.
    assert len(worker.received_requests) == 1  # still just the ORIGINAL call, from before the crash
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(outcome.session.run_ids) == 1
    assert outcome.session.run_ids[0] == reserved_run_id  # the SAME reservation, never a fresh ID


def test_resume_from_run_terminal_stage_does_not_reexecute(project_root: Path, registry: ProjectRegistry):
    """Simulates a crash right after a run reached a terminal state but
    before `evaluate_result` was ever called.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), ManagerResponse(status=ProviderStatus.USAGE_LIMITED, provider_name="openai", message="x")])
    worker = _EchoGoalPlanAnalyzer()

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.iterations[-1].stage == IterationStage.RUN_TERMINAL
    assert len(session.run_ids) == 1

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager._responses.append(_success_response(complete))
    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager, worker_plan_analyzers=[worker])
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert len(worker.received_requests) == 1  # never re-planned
    assert len(outcome.session.run_ids) == 1  # never re-executed


def test_resume_from_evaluated_stage_never_recalls_manager_or_worker(project_root: Path, registry: ProjectRegistry):
    """Simulates a crash right after the FIRST iteration's evaluation
    decision (`DELEGATE_TASK`, for a second iteration) was durably
    persisted (`stage == EVALUATED`) but BEFORE the second iteration was
    ever allocated -- see module docstring "ITERATION STATE MODEL": this
    leaves `status == RUNNING` with the last iteration already fully
    `EVALUATED`. Resume must re-derive "allocate iteration 2" from the
    already-persisted decision alone, WITHOUT calling `evaluate_result`
    (or the worker) again for iteration 1.
    """
    _initialize(project_root, registry)
    fix_it = _delegate(task_id="t2", objective="Second task")
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(fix_it)])
    worker = _TwoPlansAnalyzer()

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, max_iterations=1,
        worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )
    assert session.status == OrchestrationStatus.ITERATION_LIMIT_REACHED
    assert session.iterations[-1].stage == IterationStage.EVALUATED
    assert len(manager.evaluation_requests) == 1
    assert len(worker.received_requests) == 1

    from orch.orchestration_state import save_orchestration

    loaded = load_initialized_project(project_root)
    # Raise the budget and rewind status to RUNNING -- exactly what a crash
    # right after EVALUATED (before allocating iteration 2) would leave,
    # now with enough budget for iteration 2 to actually proceed.
    rewound = dataclasses.replace(session, status=OrchestrationStatus.RUNNING, max_iterations=5)
    save_orchestration(loaded.orch_dir, rewound)

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(
        project_root, session.orchestration_id, manager=manager2,
        worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_second_change_set())])],
    )
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert outcome.session.current_iteration == 2
    assert len(worker.received_requests) == 2  # iteration 2's own (new) worker call
    assert len(outcome.session.run_ids) == 2
    # manager2 was only asked to evaluate iteration 2 -- iteration 1's
    # evaluation is NOT repeated (it used `manager`, not `manager2`).
    assert len(manager2.evaluation_requests) == 1
    assert manager2.goal_requests == []


# ---------------------------------------------------------------------------
# 35b. Reserved-run-ID crash windows -- see module docstring "DURABLY
# RESERVE RUN ID BEFORE EXECUTION" / "RESUME RULE FOR RESERVED RUN": a
# process crash AFTER `start_run` fully concluded (successfully OR with a
# completed rollback) but BEFORE the orchestration session's own checkpoint
# advanced past its `RUN_STARTED` reservation must never cause a resume to
# re-execute the SAME plan a second time -- regardless of whether the
# project's fingerprint would still look "unchanged"/"eligible".
# ---------------------------------------------------------------------------


class _FailingCommandPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Produces a plan whose command step ALWAYS fails -- lets a test drive
    a genuinely FAILED, rolled-back `RunRecord` through the REAL executor,
    never faked.
    """

    def __init__(self) -> None:
        super().__init__([])
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        from orch.plan_model import parse_project_plan

        self.received_requests.append(request)
        plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"))
        plan = parse_project_plan(plan_dict, goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


def _read_test_only_plan_dict() -> dict:
    return {
        "summary": "Read-only verification.",
        "steps": [
            {"step_id": "s1", "title": "Read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "Run pytest", "description": "d", "proposed_action_type": "run_tests",
             "target_paths": [], "command_spec": {"argv": [PYTHON, "-m", "pytest", "--version"], "cwd": ".", "purpose": "Verify."},
             "rationale": "", "depends_on": ["s1"]},
        ],
    }


class _ReadTestOnlyPlanAnalyzer(_ScriptedPlanAnalyzer):
    """Produces a plan with NO `edit_file` step at all -- a successful run
    of it mutates nothing, so the project's fingerprint is IDENTICAL before
    and after (see module docstring: fingerprint comparison alone can never
    prove an execution already happened).
    """

    def __init__(self) -> None:
        super().__init__([])
        self.received_requests: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanResponse:
        from orch.plan_model import parse_project_plan

        self.received_requests.append(request)
        plan = parse_project_plan(_read_test_only_plan_dict(), goal=request.goal)
        return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")


def test_crash_after_failed_and_rolled_back_run_before_checkpoint_is_not_reexecuted(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """THE most important regression test in this hardening pass -- see
    module docstring "RESUME RULE FOR RESERVED RUN" case A. Simulates a
    driver-process CRASH AFTER `start_run` fully completed (a REAL
    `RunRecord` reaches FAILED, rollback COMPLETED, project restored
    exactly) but BEFORE the orchestration session was ever updated past its
    `RUN_STARTED` reservation. On resume, the EXISTING FAILED `RunRecord`
    must be loaded and reused: `start_run` must NOT be called again, the
    worker must NOT be asked again, the plan must NOT be executed again,
    and the manager must receive the existing execution result exactly
    once.
    """
    _initialize(project_root, registry)
    original_test_content = (project_root / "tests" / "test_converter.py").read_text()

    manager = _ScriptedManager([_success_response(_delegate())])
    worker = _FailingCommandPlanAnalyzer()

    import orch.orchestrator as orchestrator_mod

    real_start_run = orchestrator_mod.start_run

    def _crash_after_start_run(*args, **kwargs):
        real_start_run(*args, **kwargs)  # let the REAL execution + rollback fully complete first
        raise RuntimeError("simulated hard crash right after start_run returned")

    monkeypatch.setattr(orchestrator_mod, "start_run", _crash_after_start_run)

    with pytest.raises(RuntimeError, match="simulated hard crash"):
        run_orchestration_cycle(
            project_root, "goal", manager=manager, worker_plan_analyzers=[worker],
            worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
        )

    loaded = load_initialized_project(project_root)
    from orch.orchestration_state import load_orchestration, orchestrations_dir
    from orch.run_loader import list_runs

    saved_id = next(p.stem for p in orchestrations_dir(loaded.orch_dir).glob("*.json"))
    crashed_session = load_orchestration(loaded.orch_dir, saved_id)
    assert crashed_session.status == OrchestrationStatus.RUNNING
    assert crashed_session.iterations[-1].stage == IterationStage.RUN_STARTED  # never advanced to RUN_TERMINAL
    reserved_run_id = crashed_session.iterations[-1].run_id
    assert reserved_run_id is not None
    assert crashed_session.run_ids == ()  # the orchestrator's own bookkeeping never got that far

    # But the REAL RunRecord (created by the REAL start_run before the
    # simulated crash) already exists, is terminal, and rollback completed.
    real_run = load_run(loaded.orch_dir, reserved_run_id)
    assert real_run.status == RunStatus.FAILED
    edit_step = next(s for s in real_run.steps if s.step_id == "s2")
    assert edit_step.file_changes[0].rollback_status.value == "completed"
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content

    monkeypatch.undo()  # resume must work with the REAL start_run -- and simply never call it

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(
        project_root, saved_id, manager=manager2, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([])],  # would raise if ever called
    )

    assert outcome.resumed is True
    assert len(list_runs(loaded.orch_dir)) == 1  # start_run NOT called again -- no second RunRecord
    assert len(worker.received_requests) == 1  # worker NOT called again
    assert len(manager2.evaluation_requests) == 1  # manager receives the result exactly once
    # ORCH'S OBSERVED STATE IS AUTHORITATIVE: a FAILED run means the
    # manager's GOAL_COMPLETE cannot mean CYCLE_COMPLETE.
    assert outcome.session.status == OrchestrationStatus.EXECUTION_FAILED
    assert outcome.session.run_ids == (reserved_run_id,)  # the SAME run, appended exactly once
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content  # never re-mutated


def test_crash_after_successful_no_mutation_run_before_checkpoint_is_not_reexecuted(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    """Mirrors the FAILED case above for a SUCCEEDED, read/test-only run --
    a run that mutates nothing leaves the project's fingerprint IDENTICAL
    to before, so fingerprint comparison alone could never distinguish
    "already executed" from "never attempted". Resume must still reuse the
    EXISTING successful `RunRecord` rather than re-running anything.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])
    worker = _ReadTestOnlyPlanAnalyzer()

    import orch.orchestrator as orchestrator_mod

    real_start_run = orchestrator_mod.start_run

    def _crash_after_start_run(*args, **kwargs):
        real_start_run(*args, **kwargs)
        raise RuntimeError("simulated hard crash right after start_run returned")

    monkeypatch.setattr(orchestrator_mod, "start_run", _crash_after_start_run)

    with pytest.raises(RuntimeError, match="simulated hard crash"):
        run_orchestration_cycle(
            project_root, "goal", manager=manager, worker_plan_analyzers=[worker],
            worker_change_generators=[_ScriptedChangeGenerator([])],  # no edit step -- never called
        )

    loaded = load_initialized_project(project_root)
    from orch.orchestration_state import load_orchestration, orchestrations_dir
    from orch.run_loader import list_runs

    saved_id = next(p.stem for p in orchestrations_dir(loaded.orch_dir).glob("*.json"))
    crashed_session = load_orchestration(loaded.orch_dir, saved_id)
    assert crashed_session.iterations[-1].stage == IterationStage.RUN_STARTED
    reserved_run_id = crashed_session.iterations[-1].run_id
    assert reserved_run_id is not None

    real_run = load_run(loaded.orch_dir, reserved_run_id)
    assert real_run.status == RunStatus.SUCCEEDED
    assert all(not s.file_changes for s in real_run.steps)  # genuinely no project mutation

    monkeypatch.undo()

    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    manager2 = _ScriptedManager([_success_response(complete)])
    outcome = resume_orchestration_cycle(
        project_root, saved_id, manager=manager2, worker_plan_analyzers=[worker],
        worker_change_generators=[_ScriptedChangeGenerator([])],
    )

    assert outcome.resumed is True
    assert len(list_runs(loaded.orch_dir)) == 1  # command/read steps NOT executed again
    assert len(worker.received_requests) == 1
    assert len(manager2.evaluation_requests) == 1
    assert outcome.session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert outcome.session.run_ids == (reserved_run_id,)


def test_resume_with_reserved_run_still_running_never_starts_a_second_run(project_root: Path, registry: ProjectRegistry):
    """CASE C of "RESUME RULE FOR RESERVED RUN": if the reserved run's
    `RunRecord` still exists and is genuinely `RUNNING` (as a real hard
    kill mid-step would leave it), a resume must NEVER start a second run
    for that reservation -- it fails closed and stops, exactly like any
    other stuck execution lock.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), ManagerResponse(status=ProviderStatus.USAGE_LIMITED, provider_name="openai", message="x")])
    worker = _EchoGoalPlanAnalyzer()

    session = run_orchestration_cycle(project_root, "goal", manager=manager, worker_plan_analyzers=[worker], worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])])
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.iterations[-1].stage == IterationStage.RUN_TERMINAL
    assert len(session.run_ids) == 1
    real_run_id = session.run_ids[0]

    loaded = load_initialized_project(project_root)
    from orch.orchestration_state import save_orchestration
    from orch.run_loader import list_runs
    from orch.run_state import save_run

    # Overwrite the ALREADY-terminal RunRecord to look like it is still
    # genuinely RUNNING (as if a hard kill happened mid-step), and rewind
    # the session's iteration back to its RUN_STARTED reservation -- exactly
    # what a crash mid-execution (before RUN_TERMINAL was ever recorded)
    # would leave on disk.
    running_run = dataclasses.replace(load_run(loaded.orch_dir, real_run_id), status=RunStatus.RUNNING)
    save_run(loaded.orch_dir, running_run)
    rewound = dataclasses.replace(
        session, status=OrchestrationStatus.RUNNING,
        iterations=(dataclasses.replace(session.iterations[-1], stage=IterationStage.RUN_STARTED),),
    )
    save_orchestration(loaded.orch_dir, rewound)

    class _NeverCalledManager:
        name = "openai"

        def check_availability(self):
            raise AssertionError("must never be called")

        def analyze_goal(self, request):
            raise AssertionError("must never be called")

        def evaluate_result(self, request):
            raise AssertionError("must never be called")

    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=_NeverCalledManager(), worker_plan_analyzers=[worker])
    assert outcome.resumed is True
    assert outcome.session.status == OrchestrationStatus.RUNNING  # unchanged -- fails closed, stops
    assert outcome.session.iterations[-1].stage == IterationStage.RUN_STARTED  # unchanged
    assert outcome.session.iterations[-1].run_id == real_run_id  # unchanged
    assert outcome.session.run_ids == (real_run_id,)  # never appended -- no run was ever (re-)started
    assert len(worker.received_requests) == 1  # not called again
    assert len(list_runs(loaded.orch_dir)) == 1  # no second RunRecord was ever created


# ---------------------------------------------------------------------------
# 36. Concurrent session resume.
# ---------------------------------------------------------------------------


def test_concurrent_resume_is_refused(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    ask = ManagerDecision(decision_type=ManagerDecisionType.NEEDS_HUMAN_INPUT, summary="need", questions=("Q?",))
    manager = _ScriptedManager([_success_response(ask)])
    session = run_orchestration_cycle(project_root, "goal", manager=manager)
    submit_human_answers(project_root, session.orchestration_id, ["A"])

    loaded = load_initialized_project(project_root)
    acquire_recovery_claim(loaded.orch_dir, run_id=session.orchestration_id, host=None)

    outcome = resume_orchestration_cycle(project_root, session.orchestration_id, manager=manager)
    assert outcome.resumed is False
    assert outcome.refusals[0].code.value == "operation_already_in_progress"


def test_fresh_orchestrate_defers_when_operation_claim_already_held(project_root: Path, registry: ProjectRegistry):
    """A FRESH `run_orchestration_cycle` call must not race an in-progress
    `orch recover`/`orch approve`/`orch reject`/`orch resume`/`orch
    orchestrate-resume` -- see module docstring "ORCHESTRATION-SESSION
    CONCURRENCY CLAIM". When the shared claim is already held at the exact
    moment a brand-new session would start driving, `run_orchestration_cycle`
    must refuse structurally BEFORE ever creating a session -- NOT persist a
    session that misleadingly claims `RUNNING` as if a driver had actually
    started working it (see `orch.errors.OrchestrationClaimHeldError`). No
    provider is ever called, and no `.orch/state/orchestrations/*.json` is
    ever written for this attempt.
    """
    _initialize(project_root, registry)

    class _NeverCalledManager:
        name = "openai"

        def check_availability(self):
            raise AssertionError("must never be called")

        def analyze_goal(self, request):
            raise AssertionError("must never be called")

        def evaluate_result(self, request):
            raise AssertionError("must never be called")

    loaded = load_initialized_project(project_root)
    acquire_recovery_claim(loaded.orch_dir, run_id="someone-else-operation", host=None)

    from orch.orchestration_state import orchestrations_dir

    with pytest.raises(OrchestrationClaimHeldError):
        run_orchestration_cycle(project_root, "goal", manager=_NeverCalledManager())

    assert list(orchestrations_dir(loaded.orch_dir).glob("*.json")) == []
