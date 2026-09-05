from __future__ import annotations

import pytest

from orch.approval_model import ApprovalRequest, ApprovalStatus
from orch.command_spec import CommandSpec
from orch.errors import InvalidRunTransitionError, RunStateCorruptionError
from orch.run_model import (
    FileApplicationStatus,
    FileChangeRecord,
    RollbackStatus,
    RunRecord,
    RunStatus,
    RunStepState,
    StepStatus,
    can_transition_run,
    can_transition_step,
    transition_run,
    transition_step,
)
from orch.snapshot_fingerprint import SnapshotFingerprint


def _fingerprint() -> SnapshotFingerprint:
    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run_record(**overrides) -> RunRecord:
    defaults: dict[str, object] = dict(
        run_id="r1",
        schema_version=1,
        plan_id="p1",
        project_name="myproject",
        project_root="/tmp/myproject",
        goal="Do the thing.",
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        completed_at=None,
        status=RunStatus.READY,
        steps=(RunStepState(step_id="s1"),),
        current_step_id=None,
        fingerprint_at_start=_fingerprint(),
    )
    defaults.update(overrides)
    return RunRecord(**defaults)


# ---------------------------------------------------------------------------
# Run transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "current,target",
    [
        (RunStatus.READY, RunStatus.RUNNING),
        (RunStatus.READY, RunStatus.CANCELLED),
        (RunStatus.RUNNING, RunStatus.WAITING_FOR_APPROVAL),
        (RunStatus.RUNNING, RunStatus.SUCCEEDED),
        (RunStatus.RUNNING, RunStatus.FAILED),
        (RunStatus.RUNNING, RunStatus.CANCELLED),
        (RunStatus.WAITING_FOR_APPROVAL, RunStatus.RUNNING),
        (RunStatus.WAITING_FOR_APPROVAL, RunStatus.CANCELLED),
        (RunStatus.WAITING_FOR_APPROVAL, RunStatus.FAILED),
    ],
)
def test_valid_run_transitions(current, target):
    assert can_transition_run(current, target) is True
    assert transition_run(current, target) == target


@pytest.mark.parametrize(
    "current,target",
    [
        (RunStatus.SUCCEEDED, RunStatus.RUNNING),
        (RunStatus.FAILED, RunStatus.RUNNING),
        (RunStatus.CANCELLED, RunStatus.SUCCEEDED),
        (RunStatus.CANCELLED, RunStatus.RUNNING),
        (RunStatus.READY, RunStatus.SUCCEEDED),
        (RunStatus.READY, RunStatus.WAITING_FOR_APPROVAL),
        (RunStatus.RUNNING, RunStatus.READY),
    ],
)
def test_invalid_run_transitions(current, target):
    assert can_transition_run(current, target) is False
    with pytest.raises(InvalidRunTransitionError):
        transition_run(current, target)


def test_cancellation_from_ready_and_running_and_waiting():
    for status in (RunStatus.READY, RunStatus.RUNNING, RunStatus.WAITING_FOR_APPROVAL):
        assert can_transition_run(status, RunStatus.CANCELLED) is True


def test_cancelled_run_is_terminal():
    assert can_transition_run(RunStatus.CANCELLED, RunStatus.RUNNING) is False
    assert can_transition_run(RunStatus.CANCELLED, RunStatus.READY) is False


# ---------------------------------------------------------------------------
# Step transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "current,target",
    [
        (StepStatus.PENDING, StepStatus.RUNNING),
        (StepStatus.PENDING, StepStatus.SKIPPED),
        (StepStatus.PENDING, StepStatus.CANCELLED),
        (StepStatus.RUNNING, StepStatus.WAITING_FOR_APPROVAL),
        (StepStatus.RUNNING, StepStatus.SUCCEEDED),
        (StepStatus.RUNNING, StepStatus.FAILED),
        (StepStatus.RUNNING, StepStatus.CANCELLED),
        (StepStatus.WAITING_FOR_APPROVAL, StepStatus.RUNNING),
        (StepStatus.WAITING_FOR_APPROVAL, StepStatus.SKIPPED),
        (StepStatus.WAITING_FOR_APPROVAL, StepStatus.CANCELLED),
    ],
)
def test_valid_step_transitions(current, target):
    assert can_transition_step(current, target) is True
    assert transition_step(current, target) == target


@pytest.mark.parametrize(
    "current,target",
    [
        (StepStatus.SUCCEEDED, StepStatus.RUNNING),
        (StepStatus.FAILED, StepStatus.RUNNING),
        (StepStatus.SKIPPED, StepStatus.RUNNING),
        (StepStatus.CANCELLED, StepStatus.RUNNING),
        (StepStatus.PENDING, StepStatus.SUCCEEDED),
        (StepStatus.PENDING, StepStatus.WAITING_FOR_APPROVAL),
    ],
)
def test_invalid_step_transitions(current, target):
    assert can_transition_step(current, target) is False
    with pytest.raises(InvalidRunTransitionError):
        transition_step(current, target)


# ---------------------------------------------------------------------------
# RunStepState strict serialize/parse
# ---------------------------------------------------------------------------


def test_run_step_state_round_trips_minimal():
    step = RunStepState(step_id="s1")
    restored = RunStepState.from_dict(step.to_dict())
    assert restored == step


def test_run_step_state_round_trips_with_command_spec():
    step = RunStepState(
        step_id="s1",
        status=StepStatus.PENDING,
        command_spec=CommandSpec(argv=("pytest",), cwd="."),
    )
    restored = RunStepState.from_dict(step.to_dict())
    assert restored == step
    assert restored.command_spec.argv == ("pytest",)


def test_run_step_state_command_requires_replan_flag_round_trips():
    step = RunStepState(step_id="s1", command_requires_replan=True)
    restored = RunStepState.from_dict(step.to_dict())
    assert restored.command_requires_replan is True
    assert restored.command_spec is None


def test_run_step_state_unknown_field_rejected():
    data = RunStepState(step_id="s1").to_dict()
    data["extra"] = 1
    with pytest.raises(RunStateCorruptionError):
        RunStepState.from_dict(data)


def test_run_step_state_bad_status_rejected():
    data = RunStepState(step_id="s1").to_dict()
    data["status"] = "not-a-status"
    with pytest.raises(RunStateCorruptionError):
        RunStepState.from_dict(data)


def test_run_step_state_not_a_dict_rejected():
    with pytest.raises(RunStateCorruptionError):
        RunStepState.from_dict(None)


def test_run_step_state_malformed_command_spec_rejected():
    data = RunStepState(step_id="s1").to_dict()
    data["command_spec"] = {"argv": []}
    with pytest.raises(RunStateCorruptionError):
        RunStepState.from_dict(data)


# ---------------------------------------------------------------------------
# FileChangeRecord (future rollback foundation) strict serialize/parse
# ---------------------------------------------------------------------------


def test_file_change_record_round_trips():
    record = FileChangeRecord(relative_path="src/a.py", operation="edit")
    restored = FileChangeRecord.from_dict(record.to_dict())
    assert restored == record
    assert restored.rollback_status == RollbackStatus.NOT_APPLICABLE


def test_file_change_record_unknown_field_rejected():
    data = FileChangeRecord(relative_path="src/a.py", operation="edit").to_dict()
    data["extra"] = 1
    with pytest.raises(RunStateCorruptionError):
        FileChangeRecord.from_dict(data)


def test_file_change_record_bad_rollback_status_rejected():
    data = FileChangeRecord(relative_path="src/a.py", operation="edit").to_dict()
    data["rollback_status"] = "nonsense"
    with pytest.raises(RunStateCorruptionError):
        FileChangeRecord.from_dict(data)


def test_file_change_record_content_changed_round_trips():
    record = FileChangeRecord(relative_path="src/a.py", operation="edit", content_changed=False)
    restored = FileChangeRecord.from_dict(record.to_dict())
    assert restored.content_changed is False


def test_file_change_record_missing_content_changed_derives_from_hashes_for_edit():
    """A pre-milestone record on disk never had `content_changed` -- see
    this milestone's "NO-CONTENT-CHANGE REPRESENTATION". Loading it must
    derive a conservative default from the hashes it DOES have, never fail
    closed for this purely additive/informational field.
    """
    data = FileChangeRecord(
        relative_path="src/a.py", operation="edit", pre_change_hash="h1", after_hash="h1",
        application_status=FileApplicationStatus.APPLIED,
    ).to_dict()
    del data["content_changed"]
    restored = FileChangeRecord.from_dict(data)
    assert restored.content_changed is False

    data2 = FileChangeRecord(
        relative_path="src/a.py", operation="edit", pre_change_hash="h1", after_hash="h2",
        application_status=FileApplicationStatus.APPLIED,
    ).to_dict()
    del data2["content_changed"]
    restored2 = FileChangeRecord.from_dict(data2)
    assert restored2.content_changed is True


def test_file_change_record_missing_content_changed_defaults_true_for_create():
    data = FileChangeRecord(
        relative_path="src/a.py", operation="create", after_hash="h1", application_status=FileApplicationStatus.APPLIED
    ).to_dict()
    del data["content_changed"]
    restored = FileChangeRecord.from_dict(data)
    assert restored.content_changed is True


# ---------------------------------------------------------------------------
# RunRecord strict serialize/parse
# ---------------------------------------------------------------------------


def test_run_record_round_trips():
    run = _run_record()
    restored = RunRecord.from_dict(run.to_dict())
    assert restored == run


def test_run_record_with_approvals_round_trips():
    approval = ApprovalRequest(
        approval_id="a1",
        run_id="r1",
        plan_id="p1",
        step_id="s1",
        action_type="deploy",
        targets=("config/legacy.json",),
        command_spec=None,
        reason="needs approval",
        requested_at="2026-01-01T00:00:00+00:00",
    )
    run = _run_record(approval_requests=(approval,), status=RunStatus.WAITING_FOR_APPROVAL)
    restored = RunRecord.from_dict(run.to_dict())
    assert restored == run
    assert restored.approval_requests[0].status == ApprovalStatus.PENDING


def test_run_record_unknown_field_rejected():
    data = _run_record().to_dict()
    data["extra"] = 1
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)


def test_run_record_wrong_schema_version_rejected():
    data = _run_record().to_dict()
    data["schema_version"] = 99
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)


def test_run_record_bad_status_rejected():
    data = _run_record().to_dict()
    data["status"] = "nonsense"
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)


def test_run_record_steps_must_be_list():
    data = _run_record().to_dict()
    data["steps"] = "nope"
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)


def test_run_record_malformed_fingerprint_rejected():
    data = _run_record().to_dict()
    data["fingerprint_at_start"] = {"tree_digest": "x"}
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)


def test_run_record_not_a_dict_rejected():
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(["not", "a", "dict"])


@pytest.mark.parametrize("key", ["run_id", "plan_id", "project_name", "project_root", "goal", "created_at"])
def test_run_record_missing_required_field_rejected(key):
    data = _run_record().to_dict()
    del data[key]
    with pytest.raises(RunStateCorruptionError):
        RunRecord.from_dict(data)
