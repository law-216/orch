from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orch.manager_decision import ManagerDecisionType
from orch.project_profile import build_project_profile
from orch.project_snapshot import build_project_snapshot
from orch.providers.base import ProviderStatus
from orch.providers.manager_base import ManagerEvaluationRequest, ManagerGoalRequest
from orch.providers.openai_manager import OpenAIManagerProvider


def _profile(root: Path):
    return build_project_profile(
        project_name="myproject", project_root=str(root), purpose="x", project_type="library",
        languages=("Python",), frameworks=(), source_directories=("src",), test_directories=("tests",),
        entry_points=(), test_commands=("pytest",), build_commands=(), run_commands=(),
        important_files=(), architectural_notes=(), existing_instructions=(), human_answers=(),
        analysis_uncertainties=(), analysis_warnings=(), snapshot_warnings=(), analyzer_name="claude",
    )


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "src" / "converter.py").write_text("def f(v):\n    return v\n", encoding="utf-8")
    return root


def _goal_request(root: Path) -> ManagerGoalRequest:
    return ManagerGoalRequest(goal="Add authentication tests", project=_profile(root), snapshot=build_project_snapshot(root))


_SAFE_DOCTOR_REPORT = {
    "checks": {
        "auth.credentials": {"details": {"stored auth mode": "chatgpt", "stored API key": False}},
        "config.load": {"details": {"model provider": "openai"}},
    }
}

_UNSAFE_DOCTOR_REPORT_API_KEY = {
    "checks": {
        "auth.credentials": {"details": {"stored auth mode": "apikey", "stored API key": True}},
    }
}


class _FakeRunner:
    """Routes a fake `subprocess.run`-shaped call based on whether the
    command is `codex doctor` or `codex exec`, mirroring the exact
    call shape `OpenAIManagerProvider` uses -- see `orch.providers.codex`'s
    identical testing posture for `CodexAnalyzer` (no dedicated transport
    test file exists yet for that adapter; this is the first one for the
    Codex-CLI-backed transport in this codebase).
    """

    def __init__(self, *, doctor_report: dict, exec_message: str | None, exec_returncode: int = 0):
        self.doctor_report = doctor_report
        self.exec_message = exec_message
        self.exec_returncode = exec_returncode
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if "doctor" in command:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.doctor_report), stderr="")

        # `codex exec ... --output-last-message <path>`: the path is the
        # last argv entry -- see `_build_exec_command`.
        output_path = Path(command[-1])
        if self.exec_message is not None:
            output_path.write_text(self.exec_message, encoding="utf-8")
        return subprocess.CompletedProcess(command, self.exec_returncode, stdout="", stderr="")


def _decision_json(**overrides) -> str:
    data = {
        "decision_type": "delegate_task", "summary": "s", "task_id": "t1", "objective": "obj",
        "instructions": "do it", "expected_outcome": "", "verification_expectations": [],
        "relevant_constraints": [], "questions": [], "reason": "",
    }
    data.update(overrides)
    return json.dumps(data)


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_unavailable_when_codex_not_on_path(project_root: Path):
    provider = OpenAIManagerProvider(which=lambda name: None)
    assert provider.check_availability().available is False

    response = provider.analyze_goal(_goal_request(project_root))
    assert response.status == ProviderStatus.UNAVAILABLE
    assert response.decision is None


# ---------------------------------------------------------------------------
# Billing safety -- the most important behavior this adapter must get right.
# ---------------------------------------------------------------------------


def test_billing_uncertain_when_no_verified_included_usage_signal(project_root: Path):
    """This is TODAY's real, expected behavior for a genuine manager call
    in strict subscription-only mode: `_classify_billing_source`'s
    verified-signal list is empty (see `orch.providers.codex`'s "BILLING-
    SOURCE SAFETY"), so even a confirmed ChatGPT-subscription login must
    never be trusted as proof the next request stays within included
    usage. No `codex exec` call is ever made.
    """
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert response.decision is None
    # Only the doctor check ran -- `codex exec` (which would consume real
    # usage) was never invoked.
    assert len(runner.calls) == 1
    assert "doctor" in runner.calls[0]


def test_billing_uncertain_gate_is_skipped_with_explicit_allow_paid_fallback(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.SUCCESS
    assert response.decision is not None
    assert response.decision.decision_type == ManagerDecisionType.DELEGATE_TASK


def test_auth_required_when_stored_api_key_present(project_root: Path):
    runner = _FakeRunner(doctor_report=_UNSAFE_DOCTOR_REPORT_API_KEY, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.AUTH_REQUIRED
    assert len(runner.calls) == 1  # never reached `codex exec`


def test_subscription_only_false_skips_all_billing_preflight(project_root: Path):
    runner = _FakeRunner(doctor_report=_UNSAFE_DOCTOR_REPORT_API_KEY, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, subscription_only=False)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.SUCCESS
    assert not any("doctor" in call for call in runner.calls)


# ---------------------------------------------------------------------------
# Real transport/parsing pipeline (proves this is not a dead stub).
# ---------------------------------------------------------------------------


def test_successful_manager_decision_parsed_end_to_end(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json(objective="Add auth tests"))
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.SUCCESS
    assert response.provider_name == "openai"
    assert response.decision.objective == "Add auth tests"


def test_invalid_json_output_is_invalid_response(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message="not json at all")
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.INVALID_RESPONSE


def test_schema_violating_decision_is_invalid_response(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json(task_id=""))
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.INVALID_RESPONSE


def test_missing_output_file_is_invalid_response(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=None)
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.INVALID_RESPONSE


def test_nonzero_exit_is_failed(project_root: Path):
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=None, exec_returncode=1)
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.FAILED


# ---------------------------------------------------------------------------
# evaluate_result shares the exact same billing-safe transport.
# ---------------------------------------------------------------------------


def test_evaluate_result_also_fails_closed_on_billing(project_root: Path):
    from orch.orchestration_session import ExecutionSummary
    from orch.worker_result import WorkerResult, WorkerResultKind
    from orch.worker_task import WorkerTask

    task = WorkerTask(
        task_id="t1", orchestration_id="o1", project_name="myproject", project_root=str(project_root),
        objective="obj", instructions="do it", expected_outcome="", verification_expectations=(),
        relevant_constraints=(), expected_result_type="project_plan", created_at="2026-01-01T00:00:00+00:00",
    )
    worker_result = WorkerResult(task_id="t1", kind=WorkerResultKind.PROPOSED_PLAN, provider_name="claude", plan_id="p1")
    summary = ExecutionSummary(run_id="r1", status="succeeded")

    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json(decision_type="goal_complete", task_id="", objective="", instructions=""))
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner)

    response = provider.evaluate_result(
        ManagerEvaluationRequest(
            original_goal="goal", delegated_task=task, worker_result=worker_result, execution_summary=summary, project=_profile(project_root)
        )
    )

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert len(runner.calls) == 1
