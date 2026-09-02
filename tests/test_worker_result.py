from __future__ import annotations

import pytest

from orch.errors import OrchestrationStateCorruptionError
from orch.plan_model import parse_project_plan
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt, RoutedPlanResult
from orch.worker_result import WorkerResult, WorkerResultKind, worker_result_from_plan_response


def _plan():
    return parse_project_plan(
        {
            "summary": "s",
            "steps": [
                {
                    "step_id": "s1", "title": "t", "description": "d", "proposed_action_type": "read_file",
                    "target_paths": ["a.py"], "command_spec": None, "rationale": "", "depends_on": [],
                }
            ],
        },
        goal="goal",
    )


def test_worker_result_from_successful_plan_response():
    plan = _plan()
    routed = RoutedPlanResult(success=True, provider_name="claude", plan=plan, attempts=(), pending=None, message="ok")
    result = worker_result_from_plan_response("t1", routed, plan_id="plan-1")
    assert result.kind == WorkerResultKind.PROPOSED_PLAN
    assert result.plan_id == "plan-1"
    assert result.provider_name == "claude"


def test_worker_result_from_failed_plan_response_is_provider_failure():
    attempts = (ProviderAttempt(provider_name="claude", attempt_number=1, status=ProviderStatus.UNAVAILABLE, message="no cli"),)
    routed = RoutedPlanResult(success=False, provider_name=None, plan=None, attempts=attempts, pending=None, message="all failed")
    result = worker_result_from_plan_response("t1", routed, plan_id=None)
    assert result.kind == WorkerResultKind.PROVIDER_FAILURE
    assert result.plan_id is None
    assert "all failed" in result.message


def test_worker_result_round_trip_to_dict_and_back():
    plan = _plan()
    routed = RoutedPlanResult(success=True, provider_name="claude", plan=plan, attempts=(), pending=None, message="ok")
    result = worker_result_from_plan_response("t1", routed, plan_id="plan-1")
    round_tripped = WorkerResult.from_dict(result.to_dict())
    assert round_tripped == result


def test_worker_result_from_dict_rejects_unrecognized_kind():
    data = {"task_id": "t1", "kind": "something_else", "provider_name": "", "plan_id": None, "message": "", "diagnostic": ""}
    with pytest.raises(OrchestrationStateCorruptionError):
        WorkerResult.from_dict(data)


def test_worker_result_from_dict_rejects_unexpected_field():
    data = {"task_id": "t1", "kind": "provider_failure", "provider_name": "", "plan_id": None, "message": "", "diagnostic": "", "extra": 1}
    with pytest.raises(OrchestrationStateCorruptionError):
        WorkerResult.from_dict(data)
