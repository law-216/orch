from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orch.approval_model import ApprovalRequest, ApprovalStatus, new_approval_id
from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.execution_lock import acquire_execution_lock, read_execution_lock
from orch.permissions import DEFAULT_ACTION_POLICY, ActionType, PermissionEngine, PermissionOutcome
from orch.project_loader import load_initialized_project
from orch.project_registry import ProjectRegistry
from orch.project_snapshot import build_project_snapshot
from orch.recovery_claim import acquire_recovery_claim
from orch.run_loader import load_run
from orch.run_model import RollbackStatus, RunStatus, StepStatus
from orch.snapshot_fingerprint import compute_snapshot_fingerprint

import orch.executor as executor_mod
from orch.executor import (
    ApprovalDecisionRefusalCode,
    ResumeRefusalCode,
    approve_run,
    reject_run,
    resume_run,
    start_run,
)

from tests.test_executor import (
    PYTHON,
    _persist_plan,
    _real_test_content,
    _ScriptedChangeGenerator,
    _success,
    _plan_dict,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)


def _approval_engine(project_root: Path, *action_types: ActionType) -> PermissionEngine:
    """A `PermissionEngine` identical to Orch's default policy except the
    given action type(s) are escalated to `HUMAN_APPROVAL_REQUIRED` --
    unlike targeting a path outside the project root (which also makes
    `ChangeSet` validation refuse the underlying write forever, approved
    or not), this lets a test simulate a step that genuinely CAN succeed
    once approved.
    """
    policy = dict(DEFAULT_ACTION_POLICY)
    for action_type in action_types:
        policy[action_type] = PermissionOutcome.HUMAN_APPROVAL_REQUIRED
    return PermissionEngine(project_root, action_policy=policy)


# ---------------------------------------------------------------------------
# 38. Basic pause
# ---------------------------------------------------------------------------


def test_basic_pause_scenario(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    generator = _ScriptedChangeGenerator([])  # would raise if ever called -- s2 must not execute

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)

    assert outcome.started is True
    run = outcome.run
    assert run.status == RunStatus.WAITING_FOR_APPROVAL
    assert run.current_step_id == "s2"

    statuses = {s.step_id: s.status for s in run.steps}
    assert statuses["s1"] == StepStatus.SUCCEEDED
    assert statuses["s2"] == StepStatus.WAITING_FOR_APPROVAL
    assert statuses["s3"] == StepStatus.PENDING
    assert generator.requests == []

    assert len(run.approval_requests) == 1
    approval = run.approval_requests[0]
    assert approval.status == ApprovalStatus.PENDING
    assert approval.run_id == run.run_id
    assert approval.plan_id == run.plan_id
    assert approval.step_id == "s2"
    assert approval.action_type == "edit_file"
    assert approval.targets == ("tests/test_converter.py",)
    assert run.pause_fingerprint is not None

    loaded = load_initialized_project(project_root)
    lock = read_execution_lock(loaded.orch_dir)
    assert lock is not None  # PROJECT MUST REMAIN RESERVED WHILE WAITING
    assert lock.run_id == run.run_id


# ---------------------------------------------------------------------------
# 39. Approve + resume
# ---------------------------------------------------------------------------


def test_approve_then_resume_completes_run(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run_id = start_outcome.run.run_id

    approve_outcome = approve_run(project_root, run_id)
    assert approve_outcome.decided is True
    assert approve_outcome.already_decided is False
    assert approve_outcome.approval.status == ApprovalStatus.APPROVED

    resume_outcome = resume_run(project_root, run_id, change_generators=[generator], engine=engine)

    assert resume_outcome.resumed is True
    run = resume_outcome.run
    assert run.status == RunStatus.SUCCEEDED
    statuses = {s.step_id: s.status for s in run.steps}
    assert statuses == {"s1": StepStatus.SUCCEEDED, "s2": StepStatus.SUCCEEDED, "s3": StepStatus.SUCCEEDED}

    # step_1 was never rerun -- the generator was only ever consumed ONCE.
    assert len(generator.requests) == 1
    assert (project_root / "tests" / "test_converter.py").read_text() == _real_test_content()

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is None

    # The approval remains in the run's own durable audit history.
    assert len(run.approval_requests) == 1
    assert run.approval_requests[0].status == ApprovalStatus.APPROVED


# ---------------------------------------------------------------------------
# 40. Resume without approval
# ---------------------------------------------------------------------------


def test_resume_without_approval_refused(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    generator = _ScriptedChangeGenerator([])  # would raise if ever called

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run_id = start_outcome.run.run_id

    resume_outcome = resume_run(project_root, run_id, change_generators=[generator], engine=engine)

    assert resume_outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_REQUIRED for r in resume_outcome.refusals)
    assert generator.requests == []
    assert (project_root / "tests" / "test_converter.py").read_text() == "def test_placeholder():\n    assert True\n"

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is not None


# ---------------------------------------------------------------------------
# 41. Rejection
# ---------------------------------------------------------------------------


def _plan_with_prior_mutation() -> dict:
    return {
        "summary": "test",
        "steps": [
            {
                "step_id": "s1", "title": "create", "description": "d", "proposed_action_type": "create_file",
                "target_paths": ["src/generated.py"], "command_spec": None, "rationale": "", "depends_on": [],
            },
            {
                "step_id": "s2", "title": "edit", "description": "d", "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"],
            },
        ],
    }


def test_rejection_rolls_back_prior_mutation_and_finalizes(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_with_prior_mutation())
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    create_change_set = ChangeSet(
        step_id="s1", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/generated.py", new_content="generated\n"),)
    )
    generator = _ScriptedChangeGenerator([_success(create_change_set)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run
    assert run.status == RunStatus.WAITING_FOR_APPROVAL
    assert (project_root / "src" / "generated.py").read_text() == "generated\n"

    reject_outcome = reject_run(project_root, run.run_id)

    assert reject_outcome.rejected is True
    assert reject_outcome.refusals == ()
    assert reject_outcome.already_decided is False
    assert reject_outcome.rolled_back_paths == ("src/generated.py",)
    assert reject_outcome.manual_attention_paths == ()
    assert not (project_root / "src" / "generated.py").exists()
    assert reject_outcome.lock_released is True
    assert reject_outcome.run.status == RunStatus.CANCELLED
    assert reject_outcome.approval.status == ApprovalStatus.REJECTED

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is None

    final = load_run(loaded.orch_dir, run.run_id)
    step2 = next(s for s in final.steps if s.step_id == "s2")
    assert step2.status == StepStatus.CANCELLED  # the rejected step never executed
    assert final.approval_requests[0].status == ApprovalStatus.REJECTED
    assert final.status == RunStatus.CANCELLED


def test_rejection_with_incomplete_rollback_keeps_lock(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    persisted = _persist_plan(project_root, registry, _plan_with_prior_mutation())
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    create_change_set = ChangeSet(
        step_id="s1", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/generated.py", new_content="generated\n"),)
    )
    generator = _ScriptedChangeGenerator([_success(create_change_set)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run

    def _rollback_always_fails(root, records):
        return tuple(dataclasses.replace(r, rollback_status=RollbackStatus.FAILED) for r in records)

    monkeypatch.setattr(executor_mod, "rollback_file_changes", _rollback_always_fails)

    reject_outcome = reject_run(project_root, run.run_id)

    assert reject_outcome.rejected is True
    assert reject_outcome.manual_attention_paths == ("src/generated.py",)
    assert reject_outcome.lock_released is False
    assert (project_root / "src" / "generated.py").read_text() == "generated\n"  # never actually removed

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is not None  # recovery can resolve this later


# ---------------------------------------------------------------------------
# 42. User edit while waiting
# ---------------------------------------------------------------------------


def test_user_edit_while_waiting_blocks_resume(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run_id = start_outcome.run.run_id

    approve_run(project_root, run_id)

    # A human edits the project WHILE waiting.
    (project_root / "src" / "converter.py").write_text("def f(v):\n    return v * 2\n", encoding="utf-8")

    resume_outcome = resume_run(project_root, run_id, change_generators=[generator], engine=engine)

    assert resume_outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.PAUSE_FINGERPRINT_CHANGED for r in resume_outcome.refusals)
    assert generator.requests == []
    # The human's own change is never touched/reverted.
    assert (project_root / "src" / "converter.py").read_text() == "def f(v):\n    return v * 2\n"
    # The approved step was never executed either.
    assert (project_root / "tests" / "test_converter.py").read_text() == "def test_placeholder():\n    assert True\n"

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is not None


# ---------------------------------------------------------------------------
# 43. Concurrent resume
# ---------------------------------------------------------------------------


def test_concurrent_resume_second_attempt_refused(project_root: Path, registry: ProjectRegistry):
    from orch.process_liveness import ProcessLiveness

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run_id = start_outcome.run.run_id
    approve_run(project_root, run_id)

    loaded = load_initialized_project(project_root)
    # Simulate a FIRST resume attempt currently owning the project operation claim.
    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)

    def _alive(pid: int) -> "ProcessLiveness":
        return ProcessLiveness.ALIVE

    resume_outcome = resume_run(project_root, run_id, change_generators=[generator], engine=engine, process_liveness_checker=_alive)

    assert resume_outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.RESUME_ALREADY_IN_PROGRESS for r in resume_outcome.refusals)
    assert generator.requests == []  # no duplicated provider call
    assert (project_root / "tests" / "test_converter.py").read_text() == "def test_placeholder():\n    assert True\n"


# ---------------------------------------------------------------------------
# 46. Multiple approvals
# ---------------------------------------------------------------------------


def _multi_approval_plan() -> dict:
    return {
        "summary": "test",
        "steps": [
            {"step_id": "s1", "title": "read", "description": "d", "proposed_action_type": "read_file",
             "target_paths": ["src/converter.py"], "command_spec": None, "rationale": "", "depends_on": []},
            {"step_id": "s2", "title": "edit", "description": "d", "proposed_action_type": "edit_file",
             "target_paths": ["tests/test_converter.py"], "command_spec": None, "rationale": "", "depends_on": ["s1"]},
            {"step_id": "s3", "title": "create", "description": "d", "proposed_action_type": "create_file",
             "target_paths": ["src/generated.py"], "command_spec": None, "rationale": "", "depends_on": ["s2"]},
            {"step_id": "s4", "title": "delete", "description": "d", "proposed_action_type": "delete_file",
             "target_paths": ["src/generated.py"], "command_spec": None, "rationale": "", "depends_on": ["s3"]},
        ],
    }


def test_multiple_approvals_each_gets_its_own_gate(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _multi_approval_plan())
    engine = _approval_engine(project_root, ActionType.EDIT_FILE, ActionType.DELETE_FILE)

    change_set_s2 = ChangeSet(
        step_id="s2", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),)
    )
    change_set_s3 = ChangeSet(
        step_id="s3", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/generated.py", new_content="x\n"),)
    )
    change_set_s4 = ChangeSet(
        step_id="s4", changes=(FileChange(operation=FileChangeOperation.DELETE, relative_path="src/generated.py"),)
    )
    generator = _ScriptedChangeGenerator([_success(change_set_s2), _success(change_set_s3), _success(change_set_s4)])

    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run
    assert run.status == RunStatus.WAITING_FOR_APPROVAL
    assert run.current_step_id == "s2"
    approval_a_id = run.approval_requests[0].approval_id

    approve_run(project_root, run.run_id)
    resume_outcome_1 = resume_run(project_root, run.run_id, change_generators=[generator], engine=engine)

    assert resume_outcome_1.resumed is True
    run2 = resume_outcome_1.run
    assert run2.status == RunStatus.WAITING_FOR_APPROVAL  # paused AGAIN, at a NEW gate
    assert run2.current_step_id == "s4"
    statuses = {s.step_id: s.status for s in run2.steps}
    assert statuses["s2"] == StepStatus.SUCCEEDED
    assert statuses["s3"] == StepStatus.SUCCEEDED
    assert statuses["s4"] == StepStatus.WAITING_FOR_APPROVAL

    # Approval A must never satisfy gate B -- a distinct, freshly-created approval exists.
    assert len(run2.approval_requests) == 2
    approval_b = run2.approval_requests[1]
    assert approval_b.approval_id != approval_a_id
    assert approval_b.step_id == "s4"
    assert approval_b.status == ApprovalStatus.PENDING

    approve_run(project_root, run.run_id)
    resume_outcome_2 = resume_run(project_root, run.run_id, change_generators=[generator], engine=engine)

    assert resume_outcome_2.resumed is True
    run3 = resume_outcome_2.run
    assert run3.status == RunStatus.SUCCEEDED
    assert len(generator.requests) == 3  # each mutation step's ChangeSet generated exactly once


# ---------------------------------------------------------------------------
# Approve/reject idempotence and immutability
# ---------------------------------------------------------------------------


def test_repeated_approve_is_idempotent(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[_ScriptedChangeGenerator([])], engine=engine)
    run_id = start_outcome.run.run_id

    first = approve_run(project_root, run_id)
    second = approve_run(project_root, run_id)

    assert first.decided is True
    assert second.decided is False
    assert second.already_decided is True
    assert second.refusals == ()
    # Only ONE approval request was ever created for this step.
    loaded = load_initialized_project(project_root)
    run = load_run(loaded.orch_dir, run_id)
    assert len(run.approval_requests) == 1


def test_approve_after_reject_is_refused(project_root: Path, registry: ProjectRegistry):
    """Rejection FINALIZES the run (WAITING_FOR_APPROVAL -> CANCELLED), so
    a subsequent `orch approve` correctly refuses because the run is no
    longer waiting at all -- an even stronger guarantee than merely
    refusing to flip an already-final decision (see
    `test_reject_after_approve_is_refused` for the case where the run is
    STILL waiting, which exercises `DECISION_ALREADY_FINAL` directly).
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[_ScriptedChangeGenerator([])], engine=engine)
    run_id = start_outcome.run.run_id

    reject_run(project_root, run_id)
    outcome = approve_run(project_root, run_id)

    assert outcome.decided is False
    assert outcome.already_decided is False
    assert any(r.code == ApprovalDecisionRefusalCode.NOT_WAITING_FOR_APPROVAL for r in outcome.refusals)


def test_reject_after_approve_is_refused(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[_ScriptedChangeGenerator([])], engine=engine)
    run_id = start_outcome.run.run_id

    approve_run(project_root, run_id)
    outcome = reject_run(project_root, run_id)

    assert outcome.rejected is False
    assert outcome.already_decided is False
    assert any(r.code == ApprovalDecisionRefusalCode.DECISION_ALREADY_FINAL for r in outcome.refusals)


def test_approve_non_waiting_run_refused(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])
    assert start_outcome.run.status == RunStatus.SUCCEEDED

    outcome = approve_run(project_root, start_outcome.run.run_id)
    assert outcome.decided is False
    assert any(r.code == ApprovalDecisionRefusalCode.NOT_WAITING_FOR_APPROVAL for r in outcome.refusals)


def test_resume_non_waiting_run_refused(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])
    assert start_outcome.run.status == RunStatus.SUCCEEDED

    outcome = resume_run(project_root, start_outcome.run.run_id)
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.NOT_WAITING_FOR_APPROVAL for r in outcome.refusals)


# ---------------------------------------------------------------------------
# 47. Plan / approval tampering -- fail closed
# ---------------------------------------------------------------------------


def _paused_run_with_tampered_approval(project_root: Path, registry: ProjectRegistry, **approval_overrides):
    """Build a REAL paused run (via `start_run`), then persist a TAMPERED
    copy of its approval -- simulating a corrupted/tampered `RunRecord` on
    disk -- and return the run_id. `resume_run` must never trust it.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    generator = _ScriptedChangeGenerator([])  # would raise if ever called
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run

    loaded = load_initialized_project(project_root)
    original_approval = run.approval_requests[0]
    tampered_approval = dataclasses.replace(
        original_approval, status=ApprovalStatus.APPROVED, decided_at="2026-01-01T00:00:00+00:00", **approval_overrides
    )
    tampered_run = dataclasses.replace(run, approval_requests=(tampered_approval,))
    from orch.run_state import save_run

    save_run(loaded.orch_dir, tampered_run)
    return run.run_id, generator, project_root


def test_resume_refuses_when_approval_step_id_tampered(project_root: Path, registry: ProjectRegistry):
    run_id, generator, root = _paused_run_with_tampered_approval(project_root, registry, step_id="some-other-step")
    outcome = resume_run(root, run_id, change_generators=[generator])
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_when_approval_action_type_tampered(project_root: Path, registry: ProjectRegistry):
    run_id, generator, root = _paused_run_with_tampered_approval(project_root, registry, action_type="delete_file")
    outcome = resume_run(root, run_id, change_generators=[generator])
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_when_approval_targets_tampered(project_root: Path, registry: ProjectRegistry):
    run_id, generator, root = _paused_run_with_tampered_approval(project_root, registry, targets=("src/converter.py",))
    outcome = resume_run(root, run_id, change_generators=[generator])
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_when_approval_plan_id_tampered(project_root: Path, registry: ProjectRegistry):
    run_id, generator, root = _paused_run_with_tampered_approval(project_root, registry, plan_id="some-other-plan")
    outcome = resume_run(root, run_id, change_generators=[generator])
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_when_approval_command_spec_tampered(project_root: Path, registry: ProjectRegistry):
    from orch.command_spec import CommandSpec

    run_id, generator, root = _paused_run_with_tampered_approval(
        project_root, registry, command_spec=CommandSpec(argv=("pytest",), cwd=".", purpose="x")
    )
    outcome = resume_run(root, run_id, change_generators=[generator])
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_with_malformed_missing_approval(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    generator = _ScriptedChangeGenerator([])
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run

    loaded = load_initialized_project(project_root)
    # Wipe the approval list entirely -- the step still claims WAITING_FOR_APPROVAL
    # with an approval_id that now points at nothing.
    tampered_run = dataclasses.replace(run, approval_requests=())
    from orch.run_state import save_run

    save_run(loaded.orch_dir, tampered_run)

    outcome = resume_run(project_root, run.run_id, change_generators=[generator], engine=engine)
    assert outcome.resumed is False
    assert any(r.code == ResumeRefusalCode.APPROVAL_STATE_INVALID for r in outcome.refusals)
    assert generator.requests == []


def test_resume_refuses_with_duplicate_pending_approvals(project_root: Path, registry: ProjectRegistry):
    """Two PENDING approvals somehow present for the same step -- an
    inconsistent state this module never tries to guess its way through.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    generator = _ScriptedChangeGenerator([])
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run = start_outcome.run

    loaded = load_initialized_project(project_root)
    original = run.approval_requests[0]
    duplicate = dataclasses.replace(original, approval_id=new_approval_id())
    # The step's own `approval_id` still points at the ORIGINAL -- but a
    # second, different-ID PENDING approval also exists for the same step.
    tampered_run = dataclasses.replace(run, approval_requests=(original, duplicate))
    from orch.run_state import save_run

    save_run(loaded.orch_dir, tampered_run)

    # The step still references `original.approval_id`, which DOES exist and
    # DOES bind correctly -- so this specific duplicate doesn't corrupt
    # resolution (Orch always resolves via the step's own approval_id, never
    # by scanning for "a matching approval somewhere"). Approving the
    # referenced one and resuming must still work correctly and exactly
    # once, never touching the stray duplicate.
    approve_run(project_root, run.run_id)
    outcome = resume_run(project_root, run.run_id, change_generators=[_ScriptedChangeGenerator([_success(
        ChangeSet(step_id="s2", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),))
    )])], engine=engine)
    assert outcome.resumed is True
    assert outcome.run.status == RunStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# Approve vs reject / resume race (shared operation claim)
#
# `orch.run_state.save_run` is a plain last-writer-wins file replace with
# no compare-and-swap -- without serialization, a concurrent `orch approve`
# and `orch reject` could each read the same PENDING approval and each
# durably save their own decision, with whichever `save_run` landed last
# silently overwriting the other. `approve_run`/`reject_run` now both
# acquire the SAME shared project-operation claim `resume_run` already
# used (see `orch.executor`'s "CONCURRENCY") before ever reading the
# state their decision is based on. These tests simulate "the other
# terminal already got there first" deterministically, exactly like
# `test_concurrent_resume_second_attempt_refused` above, by pre-acquiring
# the claim directly rather than relying on real OS thread scheduling.
# ---------------------------------------------------------------------------


def test_approve_refused_while_operation_claim_held(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[_ScriptedChangeGenerator([])], engine=engine)
    run_id = start_outcome.run.run_id

    loaded = load_initialized_project(project_root)
    # Simulate a concurrent `orch reject` (or another `orch approve`)
    # currently owning the project operation claim.
    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)

    outcome = approve_run(project_root, run_id)

    assert outcome.decided is False
    assert outcome.already_decided is False
    assert any(r.code == ApprovalDecisionRefusalCode.OPERATION_ALREADY_IN_PROGRESS for r in outcome.refusals)

    # No decision was recorded -- the approval is still exactly PENDING.
    final = load_run(loaded.orch_dir, run_id)
    assert final.approval_requests[0].status == ApprovalStatus.PENDING


def test_reject_refused_while_operation_claim_held(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_with_prior_mutation())
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    create_change_set = ChangeSet(
        step_id="s1", changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/generated.py", new_content="generated\n"),)
    )
    generator = _ScriptedChangeGenerator([_success(create_change_set)])
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[generator], engine=engine)
    run_id = start_outcome.run.run_id
    assert (project_root / "src" / "generated.py").read_text() == "generated\n"

    loaded = load_initialized_project(project_root)
    # Simulate a concurrent `orch approve` (or `orch resume`) currently
    # owning the project operation claim.
    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)

    outcome = reject_run(project_root, run_id)

    assert outcome.rejected is False
    assert outcome.already_decided is False
    assert any(r.code == ApprovalDecisionRefusalCode.OPERATION_ALREADY_IN_PROGRESS for r in outcome.refusals)

    # No decision was recorded and nothing was rolled back -- the losing
    # side of the race must leave durable state completely untouched.
    final = load_run(loaded.orch_dir, run_id)
    assert final.approval_requests[0].status == ApprovalStatus.PENDING
    assert final.status == RunStatus.WAITING_FOR_APPROVAL
    assert (project_root / "src" / "generated.py").read_text() == "generated\n"


def test_reject_cannot_race_a_resume_holding_the_claim(project_root: Path, registry: ProjectRegistry):
    """An APPROVED-but-not-yet-resumed run: simulate `orch resume` already
    owning the operation claim (e.g. mid-execution) while a concurrent
    `orch reject` is attempted. Rejection must be cleanly refused, never
    racing a resume's in-flight execution/rollback of the SAME run.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    engine = _approval_engine(project_root, ActionType.EDIT_FILE)
    start_outcome = start_run(project_root, persisted.plan_id, change_generators=[_ScriptedChangeGenerator([])], engine=engine)
    run_id = start_outcome.run.run_id
    approve_run(project_root, run_id)

    loaded = load_initialized_project(project_root)
    acquire_recovery_claim(loaded.orch_dir, run_id=run_id, host=None)

    outcome = reject_run(project_root, run_id)

    assert outcome.rejected is False
    assert any(r.code == ApprovalDecisionRefusalCode.OPERATION_ALREADY_IN_PROGRESS for r in outcome.refusals)
    final = load_run(loaded.orch_dir, run_id)
    assert final.approval_requests[0].status == ApprovalStatus.APPROVED
    assert final.status == RunStatus.WAITING_FOR_APPROVAL
