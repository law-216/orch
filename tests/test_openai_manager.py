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


# Canned `codex exec --help` output containing every flag/value
# `orch.providers.codex_cli_compat.check_codex_exec_capabilities` requires
# -- see `tests/test_provider_codex.py`'s identical constant.
_FAKE_EXEC_HELP_TEXT = (
    "Usage: codex exec [OPTIONS] [PROMPT]\n"
    "  --json  -s, --sandbox <SANDBOX_MODE> [possible values: read-only, workspace-write, danger-full-access]\n"
    "  --skip-git-repo-check  --ignore-user-config  --ignore-rules  --ephemeral\n"
    "  -o, --output-last-message <FILE>\n"
)


class _FakeRunner:
    """Routes a fake `subprocess.run`-shaped call based on whether the
    command is `codex doctor`, the `codex exec --help` capability check, or
    a real `codex exec` invocation, mirroring the exact call shape
    `OpenAIManagerProvider` uses -- see `orch.providers.codex`'s identical
    testing posture for `CodexAnalyzer`.
    """

    def __init__(
        self,
        *,
        doctor_report: dict,
        exec_message: str | None,
        exec_returncode: int = 0,
        help_result: subprocess.CompletedProcess[str] | None = None,
    ):
        self.doctor_report = doctor_report
        self.exec_message = exec_message
        self.exec_returncode = exec_returncode
        self.help_result = (
            help_result
            if help_result is not None
            else subprocess.CompletedProcess(args=[], returncode=0, stdout=_FAKE_EXEC_HELP_TEXT, stderr="")
        )
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if "doctor" in command:
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.doctor_report), stderr="")
        if "--help" in command:
            return self.help_result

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


def _no_app_server_popen(*args, **kwargs):
    """Default fake `popen_factory` for tests not exercising the app-server
    account/rate-limit preflight itself -- deterministically simulates
    "app-server unavailable/not mocked", which
    `orch.providers.codex_account.classify_account_rate_limits` always
    turns into `BILLING_UNCERTAIN` (never a real subprocess launch).
    """
    raise FileNotFoundError("app-server not mocked in this test")


class _FakeWritable:
    def write(self, data: str) -> int:
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeAppServerProcess:
    """Test double for `subprocess.Popen`'s interface, used as a fake
    `popen_factory` for the app-server account/rate-limit preflight --
    mirrors `tests/test_provider_codex.py`'s identical double exactly.
    """

    def __init__(self, response_lines: list[str]) -> None:
        self._lines = iter(response_lines)
        self.stdin = _FakeWritable()
        self.stderr: object = iter(())

    @property
    def stdout(self) -> "_FakeAppServerProcess":
        return self

    def __iter__(self) -> "_FakeAppServerProcess":
        return self

    def __next__(self) -> str:
        return next(self._lines)

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


def _app_server_popen(response_lines: list[str]):
    def factory(*args, **kwargs):
        return _FakeAppServerProcess(list(response_lines))

    return factory


def _app_server_lines(*, account: dict, rate_limits_result: dict) -> list[str]:
    return [
        json.dumps({"id": 1, "result": {"userAgent": "orch-test/0.0.0", "codexHome": "/fake", "platformFamily": "windows", "platformOs": "windows"}}),
        json.dumps({"id": 2, "result": {"account": account, "requiresOpenaiAuth": True}}),
        json.dumps({"id": 3, "result": rate_limits_result}),
    ]


def _healthy_rate_limit_bucket(**overrides: object) -> dict:
    bucket = {
        "limitId": "codex", "limitName": None,
        "primary": {"usedPercent": 0, "resetsAt": 4000000000, "windowDurationMins": 10080},
        "secondary": None, "rateLimitReachedType": None, "spendControlReached": False,
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}, "individualLimit": None,
        "planType": "plus",
    }
    bucket.update(overrides)
    return bucket


def _healthy_app_server_lines(*, plan_type: str = "plus") -> list[str]:
    bucket = _healthy_rate_limit_bucket(planType=plan_type)
    return _app_server_lines(
        account={"type": "chatgpt", "planType": plan_type, "email": None},
        rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}, "rateLimitResetCredits": None},
    )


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
    """This is the expected behavior for a genuine manager call in strict
    subscription-only mode when the app-server account/rate-limit
    preflight is unavailable (here, deliberately not mocked -- see
    `_no_app_server_popen`): a confirmed ChatGPT-subscription login alone
    must never be trusted as proof the next request stays within included
    usage. No `codex exec` call is ever made.
    """
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=_no_app_server_popen)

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
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=_no_app_server_popen)

    response = provider.evaluate_result(
        ManagerEvaluationRequest(
            original_goal="goal", delegated_task=task, worker_result=worker_result, execution_summary=summary, project=_profile(project_root)
        )
    )

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert len(runner.calls) == 1


# ---------------------------------------------------------------------------
# Additional billing-classification coverage -- see `orch.providers.codex_account`'s
# module docstring: this adapter shares the EXACT SAME classification
# `orch.providers.codex.CodexAnalyzer` uses (proven exhaustively in
# `tests/test_provider_codex.py`), so these tests confirm the manager
# adapter's OWN transport/gating code correctly honors that shared result
# in every direction, not just the "cannot confirm" default case already
# covered above.
# ---------------------------------------------------------------------------


def test_app_server_positively_confirms_included_usage_permits_manager_call_without_paid_fallback(
    project_root: Path,
):
    """The REAL, WORKING authoritative signal is the app-server account/
    rate-limit preflight (`orch.providers.codex_account.query_account_rate_limits`
    / `classify_account_rate_limits`) -- see that module's "APP-SERVER
    ACCOUNT/RATE-LIMIT PREFLIGHT". Proves a manager call proceeds WITHOUT
    `allow_paid_fallback` when the app-server positively confirms a
    healthy ChatGPT plan with no exhausted rate-limit bucket -- mirrors
    `tests/test_provider_codex.py`'s identical proof for the worker role,
    since both share the exact same classification.
    """
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    popen_factory = _app_server_popen(_healthy_app_server_lines())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=popen_factory)  # allow_paid_fallback NOT set

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.SUCCESS
    assert response.decision is not None
    # The doctor + capability-check + exec calls went through `runner`;
    # the app-server account/rate-limit check went through the SEPARATE
    # `popen_factory`.
    assert len(runner.calls) == 3


def _ambiguous_multi_bucket_app_server_lines() -> list[str]:
    """Mirrors the REAL installed Codex CLI's actual observed shape: a
    fully healthy canonical `codex` bucket, PLUS an additional
    `base_model_inference` bucket with `spendControlReached: null` --
    blocks the STRICT classifier (`classify_account_rate_limits`) but not
    the narrower NO_PAID_FALLBACK policy (`classify_no_paid_fallback`,
    which only inspects the canonical bucket for exhaustion).
    """
    codex_bucket = _healthy_rate_limit_bucket()
    ambiguous_bucket = _healthy_rate_limit_bucket(limitId="base_model_inference", limitName="gpt-reserve", spendControlReached=None, credits=None)
    return _app_server_lines(
        account={"type": "chatgpt", "planType": "plus", "email": None},
        rate_limits_result={
            "rateLimits": codex_bucket,
            "rateLimitsByLimitId": {"codex": codex_bucket, "base_model_inference": ambiguous_bucket},
        },
    )


def test_no_paid_fallback_preflight_permits_manager_call_when_confirmed(project_root: Path):
    """Item 12 ("No-Paid-Fallback Guard + Live Orchestration Readiness"):
    when the human has supplied `human_auto_reload_confirmed_off=True` for
    this session AND the account shows zero spendable credits, a real
    manager call proceeds -- WITHOUT needing every rate-limit bucket to be
    unambiguous (the STRICT classifier's separate, stricter question; see
    `orch.providers.codex_account`'s "NO_PAID_FALLBACK POLICY"). Uses the
    REAL account's exact observed shape (one ambiguous additional bucket)
    to prove this genuinely differs from the strict classifier's result,
    not just a trivially-healthy fixture. The invocation itself stays
    fully fake -- no real model call.
    """
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    popen_factory = _app_server_popen(_ambiguous_multi_bucket_app_server_lines())
    provider = OpenAIManagerProvider(
        which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=popen_factory,
        human_auto_reload_confirmed_off=True,
    )

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.SUCCESS
    assert response.decision is not None
    assert len(runner.calls) == 3


def test_no_paid_fallback_preflight_blocks_manager_call_without_confirmation(project_root: Path):
    """The complementary case: `human_auto_reload_confirmed_off` defaults
    to False, so this adapter's default behavior is UNCHANGED -- a real
    manager call still refuses, even with the SAME account shape that
    `test_no_paid_fallback_preflight_permits_manager_call_when_confirmed`
    proves DOES succeed once confirmed.
    """
    runner = _FakeRunner(doctor_report=_SAFE_DOCTOR_REPORT, exec_message=_decision_json())
    popen_factory = _app_server_popen(_ambiguous_multi_bucket_app_server_lines())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=popen_factory)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert response.decision is None


@pytest.mark.parametrize(
    "field_name,field_value",
    [
        ("usage_source", "included"),
        ("billing_source", "subscription"),
        ("credits_remaining", "unlimited"),
        ("plan_allowance", "included"),
    ],
)
def test_unverified_plausible_billing_field_never_permits_manager_call(
    project_root: Path, field_name: str, field_value: str
):
    """A field that merely LOOKS like a usage/credit signal (by name or
    value) in the DOCTOR report must never be treated as proof of
    included-only usage -- the doctor report is no longer even consulted
    for the billing-source decision (see `orch.providers.codex_account`'s
    "APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT"), only for auth/install
    safety; the app-server preflight (here, deliberately not mocked) is
    the sole authority. Mirrors `tests/test_provider_codex.py`'s identical
    proof for the worker role.
    """
    report = json.loads(json.dumps(_SAFE_DOCTOR_REPORT))
    report["checks"]["config.load"]["details"][field_name] = field_value
    runner = _FakeRunner(doctor_report=report, exec_message=_decision_json())
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=_no_app_server_popen)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert len(runner.calls) == 1  # codex exec never invoked


def test_malformed_doctor_report_fails_closed(project_root: Path):
    """An unparseable `codex doctor --json` response must never be treated
    as "safe" -- fails closed to `AUTH_REQUIRED`; `codex exec` is never
    invoked.
    """

    class _MalformedDoctorRunner:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def __call__(self, command, **kwargs):
            self.calls.append(command)
            if "doctor" in command:
                return subprocess.CompletedProcess(command, 0, stdout="not valid json {{{", stderr="")
            raise AssertionError("codex exec must never be called when the doctor report is malformed")

    runner = _MalformedDoctorRunner()
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.AUTH_REQUIRED
    assert len(runner.calls) == 1


def test_usage_limit_during_exec_maps_to_usage_limited(project_root: Path):
    """Once a real `codex exec` call IS attempted (billing preflight
    passed) and Codex itself reports a usage-limit condition, Orch must
    report `USAGE_LIMITED` -- never a hard failure -- so
    `orch.orchestrator` durably pauses at `WAITING_FOR_PROVIDER` instead of
    stopping the orchestration outright (see that module's "PROVIDER USAGE
    LIMIT / UNAVAILABILITY", unchanged by this milestone). This is the
    concrete "included ChatGPT allowance exhausted" signal Codex CLI
    0.151.0 DOES reliably expose -- via ordinary process output, detected
    AFTER attempting the call, not via a doctor-time preflight field (none
    exists -- see module docstring).
    """

    class _UsageLimitedRunner:
        def __init__(self, *, doctor_report: dict) -> None:
            self.doctor_report = doctor_report
            self.calls: list[list[str]] = []

        def __call__(self, command, **kwargs):
            self.calls.append(command)
            if "doctor" in command:
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.doctor_report), stderr="")
            if "--help" in command:
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=_FAKE_EXEC_HELP_TEXT, stderr="")
            return subprocess.CompletedProcess(
                command, 1, stdout="", stderr="Error: usage limit reached. Resets at 2026-09-05T00:00:00Z."
            )

    runner = _UsageLimitedRunner(doctor_report=_SAFE_DOCTOR_REPORT)
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.USAGE_LIMITED
    assert response.decision is None


def test_exec_time_auth_required_is_reported_correctly(project_root: Path):
    """Distinct from the doctor-check-time `AUTH_REQUIRED` cases above --
    Codex itself may report an auth failure DURING `codex exec` (e.g. a
    session token expired between the doctor check and the real call).
    Must still be reported as `AUTH_REQUIRED`, not a hard failure.
    """

    class _AuthFailsAtExecRunner:
        def __init__(self, *, doctor_report: dict) -> None:
            self.doctor_report = doctor_report
            self.calls: list[list[str]] = []

        def __call__(self, command, **kwargs):
            self.calls.append(command)
            if "doctor" in command:
                return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.doctor_report), stderr="")
            if "--help" in command:
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=_FAKE_EXEC_HELP_TEXT, stderr="")
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="Error: not logged in. Run `codex login`.")

    runner = _AuthFailsAtExecRunner(doctor_report=_SAFE_DOCTOR_REPORT)
    provider = OpenAIManagerProvider(which=lambda name: "/usr/bin/codex", runner=runner, allow_paid_fallback=True)

    response = provider.analyze_goal(_goal_request(project_root))

    assert response.status == ProviderStatus.AUTH_REQUIRED
    assert len(runner.calls) == 3


def test_allow_paid_fallback_defaults_to_false():
    """No paid fallback by default -- mirrors Orch's documented
    `config/global.yaml` billing defaults (`subscription_only=True`,
    `allow_paid_fallback=False`); this adapter must never silently weaken
    them on its own.
    """
    provider = OpenAIManagerProvider()
    assert provider.allow_paid_fallback is False
    assert provider.subscription_only is True
