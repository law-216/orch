from __future__ import annotations

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.permissions import ActionType
from orch.plan_model import PlanStep, ProjectPlan
from orch.providers.base import ProviderStatus
from orch.providers.change_generation import ChangeGenerationRequest, ChangeGenerationResponse
from orch.providers.router import AnalyzerRouter, RetryPolicy


class _ScriptedChangeGenerator:
    """Duck-typed change generator -- never a `ProjectAnalyzer` -- matching
    exactly what `orch.executor` actually passes to `AnalyzerRouter.run_change_generation`
    (see `orch.providers.change_generation`'s module docstring for why this
    is a separate, smaller contract).
    """

    def __init__(self, name: str, responses: list[ChangeGenerationResponse]) -> None:
        self.name = name
        self._responses = list(responses)
        self.call_count = 0

    def generate_change_set(self, request: ChangeGenerationRequest) -> ChangeGenerationResponse:
        self.call_count += 1
        if not self._responses:
            raise AssertionError(f"{self.name} called more times than scripted")
        return self._responses.pop(0)


def _request() -> ChangeGenerationRequest:
    step = PlanStep(
        step_id="s1",
        title="Edit",
        description="Edit a file.",
        proposed_action_type=ActionType.EDIT_FILE,
        target_paths=("a.py",),
    )
    plan = ProjectPlan(schema_version=2, goal="Goal.", summary="Summary.", steps=(step,))
    return ChangeGenerationRequest(goal="Goal.", plan=plan, step=step)


def _change_set() -> ChangeSet:
    return ChangeSet(step_id="s1", changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="a.py", new_content="x"),))


def _resp(status: ProviderStatus, *, provider_name: str = "", change_set: ChangeSet | None = None) -> ChangeGenerationResponse:
    return ChangeGenerationResponse(status=status, provider_name=provider_name, change_set=change_set, message=status.value)


def test_primary_success_short_circuits_fallback():
    claude = _ScriptedChangeGenerator("claude", [_resp(ProviderStatus.SUCCESS, provider_name="claude", change_set=_change_set())])
    codex = _ScriptedChangeGenerator("codex", [])
    router = AnalyzerRouter([claude, codex])

    result = router.run_change_generation(_request())

    assert result.success is True
    assert result.provider_name == "claude"
    assert result.change_set is not None
    assert codex.call_count == 0


def test_failure_falls_back_to_next_generator():
    claude = _ScriptedChangeGenerator("claude", [_resp(ProviderStatus.FAILED, provider_name="claude")])
    codex = _ScriptedChangeGenerator("codex", [_resp(ProviderStatus.SUCCESS, provider_name="codex", change_set=_change_set())])
    router = AnalyzerRouter([claude, codex])

    result = router.run_change_generation(_request())

    assert result.success is True
    assert result.provider_name == "codex"


def test_invalid_response_retried_once_then_falls_back():
    claude = _ScriptedChangeGenerator(
        "claude",
        [_resp(ProviderStatus.INVALID_RESPONSE, provider_name="claude"), _resp(ProviderStatus.INVALID_RESPONSE, provider_name="claude")],
    )
    codex = _ScriptedChangeGenerator("codex", [_resp(ProviderStatus.SUCCESS, provider_name="codex", change_set=_change_set())])
    router = AnalyzerRouter([claude, codex], retry_policy=RetryPolicy(max_retries_per_provider=1))

    result = router.run_change_generation(_request())

    assert claude.call_count == 2
    assert result.success is True
    assert result.provider_name == "codex"


def test_all_generators_failing_returns_no_change_set():
    claude = _ScriptedChangeGenerator("claude", [_resp(ProviderStatus.UNAVAILABLE, provider_name="claude")])
    codex = _ScriptedChangeGenerator("codex", [_resp(ProviderStatus.BILLING_UNCERTAIN, provider_name="codex")])
    router = AnalyzerRouter([claude, codex])

    result = router.run_change_generation(_request())

    assert result.success is False
    assert result.change_set is None
    assert result.status == ProviderStatus.BILLING_UNCERTAIN
