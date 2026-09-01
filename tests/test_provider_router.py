from __future__ import annotations

from pathlib import Path

import pytest

from orch.project_snapshot import build_project_snapshot
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    PlanRequest,
    PlanResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
    ReconciliationRequest,
)
from orch.providers.router import AnalyzerRouter, ProviderAttempt, RetryPolicy, RoutedAnalysisResult, RoutedPlanResult


@pytest.fixture
def basic_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def _analysis(purpose: str = "Purpose."):
    from orch.project_analysis import ProjectAnalysis

    return ProjectAnalysis(purpose=purpose, project_type="library", languages=("Python",))


class _ScriptedAnalyzer(ProjectAnalyzer):
    """A test double that returns a scripted sequence of responses, one per call.

    `analyze` and `reconcile` share the same scripted queue and call
    counter: the router's retry/fallback logic (under test here) is
    identical for both request types, so tests only need to script one
    generic sequence regardless of which method the router ends up calling.
    """

    def __init__(self, name: str, responses: list[AnalysisResponse]) -> None:
        self.name = name
        self._responses = list(responses)
        self.call_count = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def _next_response(self) -> AnalysisResponse:
        self.call_count += 1
        if not self._responses:
            raise AssertionError(f"{self.name} called more times than scripted")
        return self._responses.pop(0)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        return self._next_response()

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        return self._next_response()

    def plan(self, request: PlanRequest) -> PlanResponse:
        response = self._next_response()
        return PlanResponse(status=response.status, provider_name=response.provider_name)


def _resp(status: ProviderStatus, *, provider_name: str = "", analysis=None) -> AnalysisResponse:
    return AnalysisResponse(status=status, provider_name=provider_name, analysis=analysis)


@pytest.fixture
def request_obj(basic_project: Path) -> AnalysisRequest:
    snapshot = build_project_snapshot(basic_project)
    return AnalysisRequest(snapshot=snapshot)


# ---------------------------------------------------------------------------
# 29. Claude success -> Codex not called
# ---------------------------------------------------------------------------


def test_primary_success_short_circuits_fallback(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    codex = _ScriptedAnalyzer("codex", [])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert result.success is True
    assert result.provider_name == "claude"
    assert codex.call_count == 0
    assert len(result.attempts) == 1


# ---------------------------------------------------------------------------
# 30-33. Claude failure statuses -> Codex called immediately (no retry)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.AUTH_REQUIRED,
        ProviderStatus.USAGE_LIMITED,
        ProviderStatus.FAILED,
    ],
)
def test_non_retryable_claude_failure_falls_back_to_codex_immediately(
    request_obj: AnalysisRequest, status: ProviderStatus
):
    claude = _ScriptedAnalyzer("claude", [_resp(status)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert claude.call_count == 1  # no retry for these statuses
    assert codex.call_count == 1
    assert result.success is True
    assert result.provider_name == "codex"


# ---------------------------------------------------------------------------
# 34-36. Claude INVALID_RESPONSE -> retried once
# ---------------------------------------------------------------------------


def test_invalid_response_is_retried_once_then_succeeds(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer(
        "claude",
        [_resp(ProviderStatus.INVALID_RESPONSE), _resp(ProviderStatus.SUCCESS, analysis=_analysis())],
    )
    codex = _ScriptedAnalyzer("codex", [])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert claude.call_count == 2
    assert codex.call_count == 0
    assert result.success is True
    assert result.provider_name == "claude"
    assert len(result.attempts) == 2
    assert result.attempts[0].attempt_number == 1
    assert result.attempts[1].attempt_number == 2


def test_invalid_response_twice_falls_back_to_codex(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer(
        "claude",
        [_resp(ProviderStatus.INVALID_RESPONSE), _resp(ProviderStatus.INVALID_RESPONSE)],
    )
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert claude.call_count == 2  # 1 original + 1 retry, then give up
    assert codex.call_count == 1
    assert result.success is True
    assert result.provider_name == "codex"


def test_invalid_response_then_different_failure_does_not_retry_again(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer(
        "claude",
        [_resp(ProviderStatus.INVALID_RESPONSE), _resp(ProviderStatus.AUTH_REQUIRED)],
    )
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert claude.call_count == 2
    assert codex.call_count == 1
    assert result.success is True


# ---------------------------------------------------------------------------
# 37-39. Codex success becomes the final result; attempt history complete
# ---------------------------------------------------------------------------


def test_codex_success_recorded_as_final_provider(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.UNAVAILABLE)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis("Codex found this."))])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert result.provider_name == "codex"
    assert result.analysis is not None
    assert result.analysis.purpose == "Codex found this."


def test_attempt_history_contains_both_providers_and_statuses(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.USAGE_LIMITED)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    provider_names = [a.provider_name for a in result.attempts]
    statuses = [a.status for a in result.attempts]
    assert provider_names == ["claude", "codex"]
    assert statuses == [ProviderStatus.USAGE_LIMITED, ProviderStatus.SUCCESS]


# ---------------------------------------------------------------------------
# 40-42. Both fail -> pending state, serializable, no infinite retries
# ---------------------------------------------------------------------------


def test_both_providers_failing_returns_pending_state(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.USAGE_LIMITED)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.AUTH_REQUIRED)])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert result.success is False
    assert result.analysis is None
    assert result.provider_name is None
    assert result.pending is not None
    assert result.pending.project_name == "myproject"


def test_claude_failure_with_billing_uncertain_codex_returns_pending(request_obj: AnalysisRequest):
    """Task's core scenario: Claude fails, Codex cannot be automatically
    invoked because Orch cannot confirm billing safety -- the router must
    end up in a pending/blocked state, not silently execute Codex anyway,
    and never retries BILLING_UNCERTAIN (it isn't a transient failure).
    """
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.UNAVAILABLE)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.BILLING_UNCERTAIN)])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)

    assert codex.call_count == 1  # no retry attempted
    assert result.success is False
    assert result.provider_name is None
    assert result.pending is not None
    assert result.pending.has_billing_uncertain_attempt is True


def test_billing_uncertain_reason_is_distinguishable_from_other_blockers(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.FAILED)])
    codex_billing_uncertain = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.BILLING_UNCERTAIN)])
    router = AnalyzerRouter([claude, codex_billing_uncertain])
    result = router.run(request_obj)
    assert "billing_uncertain" in result.pending.reason

    claude2 = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.FAILED)])
    codex_auth = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.AUTH_REQUIRED)])
    router2 = AnalyzerRouter([claude2, codex_auth])
    result2 = router2.run(request_obj)
    assert "auth_required" in result2.pending.reason
    assert result2.pending.has_billing_uncertain_attempt is False


def test_pending_state_is_serializable(request_obj: AnalysisRequest):
    import json

    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.FAILED)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.FAILED)])
    router = AnalyzerRouter([claude, codex])

    result = router.run(request_obj)
    payload = json.dumps(result.pending.to_dict())
    assert "claude" in payload
    assert "codex" in payload


def test_no_infinite_retries_bounded_by_policy(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer(
        "claude",
        [
            _resp(ProviderStatus.INVALID_RESPONSE),
            _resp(ProviderStatus.INVALID_RESPONSE),
            _resp(ProviderStatus.INVALID_RESPONSE),
        ],
    )
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.FAILED)])
    router = AnalyzerRouter([claude, codex], retry_policy=RetryPolicy(max_retries_per_provider=1))

    router.run(request_obj)

    assert claude.call_count == 2  # exactly 1 retry, never the 3rd scripted response


def test_custom_retry_policy_allows_more_retries(request_obj: AnalysisRequest):
    claude = _ScriptedAnalyzer(
        "claude",
        [
            _resp(ProviderStatus.INVALID_RESPONSE),
            _resp(ProviderStatus.INVALID_RESPONSE),
            _resp(ProviderStatus.SUCCESS, analysis=_analysis()),
        ],
    )
    router = AnalyzerRouter([claude], retry_policy=RetryPolicy(max_retries_per_provider=2))

    result = router.run(request_obj)

    assert claude.call_count == 3
    assert result.success is True


# ---------------------------------------------------------------------------
# 43. No paid provider invoked -- router itself never constructs providers
# ---------------------------------------------------------------------------


def test_router_never_constructs_providers_itself(request_obj: AnalysisRequest):
    # The router only ever calls .analyze() on the objects it was given; it
    # has no knowledge of "claude"/"codex" as names, and constructs nothing.
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.SUCCESS, analysis=_analysis())])
    router = AnalyzerRouter([claude])
    router.run(request_obj)
    assert claude.call_count == 1


def test_router_requires_at_least_one_analyzer():
    with pytest.raises(ValueError):
        AnalyzerRouter([])


# ---------------------------------------------------------------------------
# run_reconciliation(): the same selection/failover policy, reused rather
# than duplicated, for the second-pass reconciliation request.
# ---------------------------------------------------------------------------


@pytest.fixture
def reconciliation_request_obj(basic_project: Path) -> ReconciliationRequest:
    from orch.project_profile import HumanAnswer

    snapshot = build_project_snapshot(basic_project)
    return ReconciliationRequest(
        original_analysis=_analysis(),
        human_answers=(HumanAnswer(question="Q?", answer="A", skipped=False, answered_at="t"),),
        snapshot=snapshot,
    )


def test_reconciliation_primary_success_short_circuits_fallback(
    reconciliation_request_obj: ReconciliationRequest,
):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.SUCCESS, analysis=_analysis("Revised."))])
    codex = _ScriptedAnalyzer("codex", [])
    router = AnalyzerRouter([claude, codex])

    result = router.run_reconciliation(reconciliation_request_obj)

    assert result.success is True
    assert result.provider_name == "claude"
    assert result.analysis.purpose == "Revised."
    assert codex.call_count == 0


def test_reconciliation_falls_back_to_codex_on_claude_failure(
    reconciliation_request_obj: ReconciliationRequest,
):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.UNAVAILABLE)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.SUCCESS, analysis=_analysis("Codex revised."))])
    router = AnalyzerRouter([claude, codex])

    result = router.run_reconciliation(reconciliation_request_obj)

    assert result.success is True
    assert result.provider_name == "codex"
    assert result.analysis.purpose == "Codex revised."


def test_reconciliation_billing_uncertain_never_retried_and_returns_pending(
    reconciliation_request_obj: ReconciliationRequest,
):
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.UNAVAILABLE)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.BILLING_UNCERTAIN)])
    router = AnalyzerRouter([claude, codex])

    result = router.run_reconciliation(reconciliation_request_obj)

    assert codex.call_count == 1  # no retry attempted
    assert result.success is False
    assert result.analysis is None
    assert result.provider_name is None
    assert result.pending is not None


def test_reconciliation_invalid_response_is_retried_once_then_succeeds(
    reconciliation_request_obj: ReconciliationRequest,
):
    claude = _ScriptedAnalyzer(
        "claude",
        [_resp(ProviderStatus.INVALID_RESPONSE), _resp(ProviderStatus.SUCCESS, analysis=_analysis())],
    )
    router = AnalyzerRouter([claude])

    result = router.run_reconciliation(reconciliation_request_obj)

    assert claude.call_count == 2
    assert result.success is True


def test_reconciliation_all_providers_failing_returns_no_stale_fallback(
    reconciliation_request_obj: ReconciliationRequest,
):
    """Task requirement: a failed reconciliation must never fall back to the
    stale, unreconciled original analysis. The router itself has no concept
    of "original_analysis" to fall back to -- `result.analysis` is simply
    `None` on failure, exactly like a failed first-pass `run()`.
    """
    claude = _ScriptedAnalyzer("claude", [_resp(ProviderStatus.FAILED)])
    codex = _ScriptedAnalyzer("codex", [_resp(ProviderStatus.FAILED)])
    router = AnalyzerRouter([claude, codex])

    result = router.run_reconciliation(reconciliation_request_obj)

    assert result.success is False
    assert result.analysis is None
    assert "reconcile" in result.message.lower()


# ---------------------------------------------------------------------------
# run_planning(): the same selection/failover policy, reused rather than
# duplicated, for read-only task planning.
# ---------------------------------------------------------------------------


class _ScriptedPlanAnalyzer(ProjectAnalyzer):
    """Like `_ScriptedAnalyzer`, but scripted with `PlanResponse`s for `plan()`."""

    def __init__(self, name: str, responses: list[PlanResponse]) -> None:
        self.name = name
        self._responses = list(responses)
        self.call_count = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called during planning")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError("reconcile() should never be called during planning")

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.call_count += 1
        if not self._responses:
            raise AssertionError(f"{self.name} called more times than scripted")
        return self._responses.pop(0)


def _plan(goal: str = "Do the thing."):
    from orch.plan_model import parse_project_plan

    data = {
        "summary": "Summary.",
        "steps": [
            {
                "step_id": "s1",
                "title": "A step",
                "description": "Do something.",
                "proposed_action_type": "read_file",
                "target_paths": [],
                "proposed_command": None,
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    return parse_project_plan(data, goal=goal)


@pytest.fixture
def plan_request_obj(basic_project: Path) -> PlanRequest:
    from orch.project_profile import build_project_profile

    snapshot = build_project_snapshot(basic_project)
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(basic_project),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=(),
        test_directories=(),
        entry_points=(),
        test_commands=(),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    return PlanRequest(goal="Do the thing.", project=profile, snapshot=snapshot)


def test_planning_primary_success_short_circuits_fallback(plan_request_obj: PlanRequest):
    claude = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=_plan())]
    )
    codex = _ScriptedPlanAnalyzer("codex", [])
    router = AnalyzerRouter([claude, codex])

    result: RoutedPlanResult = router.run_planning(plan_request_obj)

    assert result.success is True
    assert result.provider_name == "claude"
    assert result.plan is not None
    assert codex.call_count == 0


def test_planning_falls_back_to_codex_on_claude_failure(plan_request_obj: PlanRequest):
    claude = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.UNAVAILABLE, provider_name="claude")]
    )
    codex = _ScriptedPlanAnalyzer(
        "codex", [PlanResponse(status=ProviderStatus.SUCCESS, provider_name="codex", plan=_plan())]
    )
    router = AnalyzerRouter([claude, codex])

    result = router.run_planning(plan_request_obj)

    assert result.success is True
    assert result.provider_name == "codex"
    assert result.plan is not None


def test_planning_billing_uncertain_never_retried_and_returns_pending(plan_request_obj: PlanRequest):
    claude = _ScriptedPlanAnalyzer(
        "claude", [PlanResponse(status=ProviderStatus.UNAVAILABLE, provider_name="claude")]
    )
    codex = _ScriptedPlanAnalyzer(
        "codex", [PlanResponse(status=ProviderStatus.BILLING_UNCERTAIN, provider_name="codex")]
    )
    router = AnalyzerRouter([claude, codex])

    result = router.run_planning(plan_request_obj)

    assert codex.call_count == 1  # no retry attempted
    assert result.success is False
    assert result.plan is None
    assert result.pending is not None
    assert result.pending.has_billing_uncertain_attempt is True


def test_planning_invalid_response_is_retried_once_then_succeeds(plan_request_obj: PlanRequest):
    claude = _ScriptedPlanAnalyzer(
        "claude",
        [
            PlanResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name="claude"),
            PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=_plan()),
        ],
    )
    router = AnalyzerRouter([claude])

    result = router.run_planning(plan_request_obj)

    assert claude.call_count == 2
    assert result.success is True


def test_planning_all_providers_failing_produces_no_plan(plan_request_obj: PlanRequest):
    claude = _ScriptedPlanAnalyzer("claude", [PlanResponse(status=ProviderStatus.FAILED, provider_name="claude")])
    codex = _ScriptedPlanAnalyzer("codex", [PlanResponse(status=ProviderStatus.FAILED, provider_name="codex")])
    router = AnalyzerRouter([claude, codex])

    result = router.run_planning(plan_request_obj)

    assert result.success is False
    assert result.plan is None
    assert result.provider_name is None
    assert result.pending is not None
    assert result.pending.work_type == "task_planning"
    assert "plan" in result.message.lower()
