from __future__ import annotations

import pytest

from orch.errors import OrchestrationStateCorruptionError
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.stage_decision import StageManagerDecision, StageManagerDecisionType
from orch.verification_requirement import RequiredVerificationCommand
from orch.worker_task import (
    EXPECTED_RESULT_TYPE_PROJECT_PLAN,
    WorkerTask,
    build_worker_task_from_decision,
    compose_advisory_decomposition_text,
)


def _delegate_decision(**overrides) -> ManagerDecision:
    fields = dict(
        decision_type=ManagerDecisionType.DELEGATE_TASK,
        summary="need a task",
        task_id="t1",
        objective="Add tests",
        instructions="Replace the placeholder test",
        expected_outcome="Tests pass",
        verification_expectations=("existing tests still pass",),
        relevant_constraints=("do not touch src/legacy.py",),
    )
    fields.update(overrides)
    return ManagerDecision(**fields)


def test_build_worker_task_copies_whitelisted_fields():
    decision = _delegate_decision()
    task = build_worker_task_from_decision(
        decision, orchestration_id="orch-1", project_name="myproject", project_root="/tmp/myproject"
    )
    assert task.task_id == "t1"
    assert task.orchestration_id == "orch-1"
    assert task.objective == "Add tests"
    assert task.instructions == "Replace the placeholder test"
    assert task.expected_outcome == "Tests pass"
    assert task.verification_expectations == ("existing tests still pass",)
    assert task.relevant_constraints == ("do not touch src/legacy.py",)
    assert task.expected_result_type == EXPECTED_RESULT_TYPE_PROJECT_PLAN
    assert task.created_at


def test_build_worker_task_requires_delegate_task_decision():
    decision = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done")
    with pytest.raises(ValueError):
        build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")


def test_compose_advisory_decomposition_text_includes_task_fields_only():
    """The composed advisory text carries ONLY the manager-derived task
    fields -- never the original human goal (that is passed to the
    planning pipeline's `goal` parameter separately, unchanged -- see
    `orch.worker_task`'s "HUMAN GOAL MUST REMAIN AUTHORITATIVE").
    """
    task = build_worker_task_from_decision(
        _delegate_decision(), orchestration_id="o", project_name="p", project_root="/r"
    )
    text = compose_advisory_decomposition_text(task)

    assert "Add tests" in text
    assert "Replace the placeholder test" in text
    assert "Tests pass" in text
    assert "existing tests still pass" in text
    assert "do not touch src/legacy.py" in text


def test_compose_advisory_decomposition_text_omits_empty_optional_sections():
    decision = _delegate_decision(expected_outcome="", verification_expectations=(), relevant_constraints=())
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    text = compose_advisory_decomposition_text(task)
    assert "Expected outcome:" not in text
    assert "Verification expectations:" not in text
    assert "Relevant constraints" not in text


def test_compose_advisory_decomposition_text_bounds_long_fields():
    decision = _delegate_decision(instructions="x" * 10_000)
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    text = compose_advisory_decomposition_text(task)
    assert len(text) < 10_000
    assert "truncated" in text


def test_compose_advisory_decomposition_text_bounds_list_item_count():
    decision = _delegate_decision(relevant_constraints=tuple(f"constraint {i}" for i in range(100)))
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    text = compose_advisory_decomposition_text(task)
    assert text.count("constraint ") <= 20


def test_worker_task_round_trip_to_dict_and_back():
    task = build_worker_task_from_decision(_delegate_decision(), orchestration_id="o", project_name="p", project_root="/r")
    round_tripped = WorkerTask.from_dict(task.to_dict())
    assert round_tripped == task


def test_worker_task_from_dict_rejects_unexpected_field():
    task = build_worker_task_from_decision(_delegate_decision(), orchestration_id="o", project_name="p", project_root="/r")
    data = task.to_dict()
    data["approved"] = True
    with pytest.raises(OrchestrationStateCorruptionError):
        WorkerTask.from_dict(data)


def test_worker_task_from_dict_requires_non_empty_task_id():
    task = build_worker_task_from_decision(_delegate_decision(), orchestration_id="o", project_name="p", project_root="/r")
    data = task.to_dict()
    data["task_id"] = ""
    with pytest.raises(OrchestrationStateCorruptionError):
        WorkerTask.from_dict(data)


# ---------------------------------------------------------------------------
# Structured verification-command contract (see `orch.verification_requirement`).
# ---------------------------------------------------------------------------


def _stage_delegate_decision(**overrides) -> StageManagerDecision:
    fields = dict(
        decision_type=StageManagerDecisionType.DELEGATE_STAGE_TASK,
        summary="need a task",
        task_id="t1",
        objective="Verify the stage",
        instructions="Run the complete pytest suite.",
    )
    fields.update(overrides)
    return StageManagerDecision(**fields)


def test_worker_task_copies_required_commands_and_mutation_allowed_from_stage_decision():
    required = (
        RequiredVerificationCommand(
            action_type="run_tests", argv=("python", "-m", "pytest", "-q"), description="Full suite must pass."
        ),
    )
    decision = _stage_delegate_decision(required_commands=required, mutation_allowed=False)
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    assert task.required_commands == required
    assert task.mutation_allowed is False


def test_worker_task_defaults_required_commands_empty_and_mutation_allowed_true_for_freeform_decision():
    """A freeform `ManagerDecision` (see `orch.manager_decision`) has no
    `required_commands`/`mutation_allowed` fields at all -- `getattr`'s
    default in `build_worker_task_from_decision` must keep today's exact
    prior behavior for it.
    """
    task = build_worker_task_from_decision(_delegate_decision(), orchestration_id="o", project_name="p", project_root="/r")
    assert task.required_commands == ()
    assert task.mutation_allowed is True


def test_worker_task_required_commands_round_trip_to_dict_and_back():
    required = (RequiredVerificationCommand(action_type="run_tests", argv=("python", "-m", "pytest", "-q")),)
    decision = _stage_delegate_decision(required_commands=required, mutation_allowed=False)
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    round_tripped = WorkerTask.from_dict(task.to_dict())
    assert round_tripped == task
    assert round_tripped.required_commands == required
    assert round_tripped.mutation_allowed is False


def test_compose_advisory_decomposition_text_renders_required_commands_as_mandatory():
    required = (RequiredVerificationCommand(action_type="run_tests", argv=("python", "-m", "pytest", "-q")),)
    decision = _stage_delegate_decision(required_commands=required)
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    text = compose_advisory_decomposition_text(task)
    assert "REQUIRED verification command" in text
    assert "python -m pytest -q" in text


def test_compose_advisory_decomposition_text_flags_read_only_verification_task():
    decision = _stage_delegate_decision(mutation_allowed=False)
    task = build_worker_task_from_decision(decision, orchestration_id="o", project_name="p", project_root="/r")
    text = compose_advisory_decomposition_text(task)
    assert "READ-ONLY verification task" in text
