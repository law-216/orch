from __future__ import annotations

from pathlib import Path

import pytest

from orch.convergence import ConvergenceRecord
from orch.errors import OrchestrationNotFoundError, OrchestrationStateCorruptionError
from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import (
    ExecutionSummary,
    OrchestrationEvent,
    OrchestrationEventType,
    OrchestrationSession,
    OrchestrationStatus,
    PersistedPlanQuestion,
    ProviderUsageRecord,
    new_event,
    new_orchestration_session,
)
from orch.orchestration_state import load_orchestration, orchestrations_dir, save_orchestration
from orch.question_classification import QuestionClassification
from orch.worker_result import WorkerResult, WorkerResultKind
from orch.worker_task import WorkerTask


def _sample_session() -> OrchestrationSession:
    session = new_orchestration_session(project_name="myproject", project_root="/tmp/myproject", original_goal="Add tests")
    decision = ManagerDecision(
        decision_type=ManagerDecisionType.DELEGATE_TASK, summary="need tests", task_id="t1",
        objective="Add tests", instructions="Replace placeholder",
    )
    task = WorkerTask(
        task_id="t1", orchestration_id=session.orchestration_id, project_name="myproject", project_root="/tmp/myproject",
        objective="Add tests", instructions="Replace placeholder", expected_outcome="", verification_expectations=(),
        relevant_constraints=(), expected_result_type="project_plan", created_at="2026-01-01T00:00:00+00:00",
    )
    result = WorkerResult(task_id="t1", kind=WorkerResultKind.PROPOSED_PLAN, provider_name="claude", plan_id="plan-1")
    usage = ProviderUsageRecord(provider="openai", role="manager", invocation_type="analyze_goal", at="2026-01-01T00:00:00+00:00", outcome="success")
    event = new_event(OrchestrationEventType.MANAGER_DECISION_RECEIVED, "Manager decided.", decision_type="delegate_task")

    return _replace_session(session, decision, task, result, usage, event)


def _replace_session(session, decision, task, result, usage, event) -> OrchestrationSession:
    import dataclasses

    return dataclasses.replace(
        session,
        status=OrchestrationStatus.CYCLE_COMPLETE,
        manager_decisions=(decision,),
        worker_tasks=(task,),
        worker_results=(result,),
        plan_ids=("plan-1",),
        run_ids=("run-1",),
        events=(event,),
        provider_usage=(usage,),
    )


def test_new_orchestration_session_starts_running():
    session = new_orchestration_session(project_name="p", project_root="/r", original_goal="g")
    assert session.status == OrchestrationStatus.RUNNING
    assert session.current_iteration == 0
    assert session.max_iterations == 5
    assert session.orchestration_id


def test_session_round_trip_to_dict_and_back():
    session = _sample_session()
    round_tripped = OrchestrationSession.from_dict(session.to_dict())
    assert round_tripped == session


def test_session_from_dict_rejects_unexpected_field():
    data = _sample_session().to_dict()
    data["approved"] = True
    with pytest.raises(OrchestrationStateCorruptionError):
        OrchestrationSession.from_dict(data)


def test_session_from_dict_rejects_wrong_schema_version():
    data = _sample_session().to_dict()
    data["schema_version"] = 999
    with pytest.raises(OrchestrationStateCorruptionError):
        OrchestrationSession.from_dict(data)


def test_session_from_dict_rejects_bad_status():
    data = _sample_session().to_dict()
    data["status"] = "not_a_real_status"
    with pytest.raises(OrchestrationStateCorruptionError):
        OrchestrationSession.from_dict(data)


def test_event_round_trip():
    event = new_event(OrchestrationEventType.RUN_STARTED, "started", run_id="r1")
    assert OrchestrationEvent.from_dict(event.to_dict()) == event


# ---------------------------------------------------------------------------
# plan_questions / convergence_log -- this milestone's schema additions.
# ---------------------------------------------------------------------------


def test_session_with_plan_questions_and_convergence_log_round_trips():
    import dataclasses

    session = _sample_session()
    question = PersistedPlanQuestion(
        question_id="q1", text="Should this use snake_case?", classification=QuestionClassification.ROUTINE_IMPLEMENTATION,
        task_id="t1", plan_id="plan-1", iteration=1, created_at="2026-01-01T00:00:00+00:00",
        resolved=True, resolution_source="orch_conservative_default", resolution_text="Proceeded as proposed.",
    )
    record = ConvergenceRecord(
        iteration=1, objective_fingerprint="fp1", evidence_fingerprint_before="e0", evidence_fingerprint_after="e1",
        material_delta=True, manager_decision_kind="delegate_task",
    )
    session = dataclasses.replace(session, plan_questions=(question,), convergence_log=(record,))

    round_tripped = OrchestrationSession.from_dict(session.to_dict())

    assert round_tripped == session
    assert round_tripped.plan_questions == (question,)
    assert round_tripped.convergence_log == (record,)


def test_session_schema_v1_upgrades_on_load_with_empty_defaults():
    """A session persisted before this milestone (schema v1) has no
    `plan_questions`/`convergence_log` keys at all -- loading it must
    upgrade to v2 with empty defaults, never fail closed on a purely
    additive field. See `orch.orchestration_session`'s "SCHEMA VERSIONING
    STRATEGY".
    """
    session = _sample_session()
    data = session.to_dict()
    data["schema_version"] = 1
    del data["plan_questions"]
    del data["convergence_log"]

    loaded = OrchestrationSession.from_dict(data)

    assert loaded.schema_version == 2
    assert loaded.plan_questions == ()
    assert loaded.convergence_log == ()
    assert loaded.status == session.status  # everything else still loads correctly


def test_session_unrecognized_schema_version_still_fails_closed():
    data = _sample_session().to_dict()
    data["schema_version"] = 999
    with pytest.raises(OrchestrationStateCorruptionError):
        OrchestrationSession.from_dict(data)


def test_event_from_dict_rejects_unexpected_field():
    data = new_event(OrchestrationEventType.RUN_STARTED, "started").to_dict()
    data["extra"] = "x"
    with pytest.raises(OrchestrationStateCorruptionError):
        OrchestrationEvent.from_dict(data)


def test_execution_summary_round_trip():
    summary = ExecutionSummary(
        run_id="r1", status="succeeded", changed_paths=("a.py",), command_outcomes=("pytest -- passed",),
        rollback_status="not_applicable", approvals_encountered=(), unresolved_issues=(),
    )
    assert ExecutionSummary.from_dict(summary.to_dict()) == summary


def test_execution_summary_requires_status():
    data = ExecutionSummary(run_id=None, status="refused").to_dict()
    data["status"] = ""
    with pytest.raises(OrchestrationStateCorruptionError):
        ExecutionSummary.from_dict(data)


# ---------------------------------------------------------------------------
# Durable persistence (orch.orchestration_state)
# ---------------------------------------------------------------------------


def test_save_and_load_orchestration_round_trips(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    session = _sample_session()
    path = save_orchestration(orch_dir, session)
    assert path == orchestrations_dir(orch_dir) / f"{session.orchestration_id}.json"

    loaded = load_orchestration(orch_dir, session.orchestration_id)
    assert loaded == session


def test_load_missing_orchestration_raises_not_found(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    with pytest.raises(OrchestrationNotFoundError):
        load_orchestration(orch_dir, "does-not-exist")


@pytest.mark.parametrize(
    "malicious_id",
    [
        "../escape",
        "../../outside",
        "..\\..\\outside",
        "..",
        ".",
        "",
        "/tmp/evil",
        "C:\\temp\\evil",
        "sub/dir",
        "sub\\dir",
        "orch-1/../../../etc/passwd",
    ],
)
def test_load_rejects_path_traversal_and_unsafe_ids(tmp_path: Path, malicious_id: str):
    orch_dir = tmp_path / ".orch"
    with pytest.raises(OrchestrationNotFoundError):
        load_orchestration(orch_dir, malicious_id)


def test_load_rejects_id_never_escapes_orchestrations_dir(tmp_path: Path):
    """Plant a real file OUTSIDE `.orch/state/orchestrations/` and confirm
    a traversal ID can never reach it -- not just that some exception is
    raised, but that the escape path genuinely fails closed.
    """
    orch_dir = tmp_path / ".orch"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    (outside_dir / "secret.json").write_text("{}", encoding="utf-8")

    with pytest.raises(OrchestrationNotFoundError):
        load_orchestration(orch_dir, "../../outside/secret")


def test_save_overwrites_atomically_no_tmp_left_behind(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    session = _sample_session()
    save_orchestration(orch_dir, session)
    save_orchestration(orch_dir, session)
    directory = orchestrations_dir(orch_dir)
    tmp_files = list(directory.glob("*.tmp"))
    assert tmp_files == []
