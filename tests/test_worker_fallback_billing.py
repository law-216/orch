"""Claude-primary / Codex-fallback worker routing + NO_PAID_FALLBACK billing
gate -- see the "No-Paid-Fallback Guard + Live Orchestration Readiness"
milestone. All fake providers; no real model calls, no real subprocess
launches.

Covers item 11's scenarios A-I (Claude success never calls Codex; Claude
provider-level failure permits Codex fallback but ONLY after its
no-paid-fallback preflight passes; a valid Claude plan whose EXECUTION
later fails must never retroactively trigger a Codex fallback, since
`orch.providers.router.AnalyzerRouter` has already finished and returned
success by the time execution runs).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orch.manager_decision import ManagerDecision, ManagerDecisionType
from orch.orchestration_session import OrchestrationStatus
from orch.plan_model import parse_project_plan
from orch.providers.base import PlanRequest, PlanResponse, ProviderAvailability, ProviderStatus
from orch.providers.codex import CodexAnalyzer
from orch.providers.codex_account import classify_no_paid_fallback, NoPaidFallbackContext, AccountRateLimitResult

from orch.orchestrator import run_orchestration_cycle

from tests.test_executor import (
    PYTHON,
    _initialize,
    _plan_dict,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)
from tests.test_orchestrator import _delegate, _edit_change_set, _ScriptedManager, _success_response


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _CountingClaudeAnalyzer(_ScriptedPlanAnalyzer):
    """Named "claude" -- always the FIRST entry in `worker_plan_analyzers`,
    matching Orch's real default ordering (Claude primary, Codex fallback).
    """

    name = "claude"

    def __init__(self, responses: list[PlanResponse]) -> None:
        super().__init__(responses)
        self.calls = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.calls += 1
        return super().plan(request)


class _CountingCodexAnalyzer(_ScriptedPlanAnalyzer):
    """A fake "codex"-named analyzer for tests that only care about ROUTING
    (whether Codex is called at all), not the real billing transport --
    see `_RealCodexFallback` below for tests that DO exercise the real
    `CodexAnalyzer`'s no-paid-fallback preflight.
    """

    name = "codex"

    def __init__(self, responses: list[PlanResponse]) -> None:
        super().__init__(responses)
        self.calls = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def plan(self, request: PlanRequest) -> PlanResponse:
        self.calls += 1
        return super().plan(request)


def _plan_response(status: ProviderStatus = ProviderStatus.SUCCESS, **overrides) -> PlanResponse:
    if status == ProviderStatus.SUCCESS:
        plan = parse_project_plan(_plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")), goal="goal")
        return PlanResponse(status=status, provider_name="claude", plan=plan, message="ok")
    return PlanResponse(status=status, provider_name="claude", message="simulated failure", **overrides)


class _CodexRunner:
    """Fake `subprocess.run` stand-in for a real `CodexAnalyzer`'s `doctor`/
    `exec` calls -- mirrors `tests/test_provider_codex.py`'s identical
    double.
    """

    def __init__(self, *, doctor_report: dict, exec_result: subprocess.CompletedProcess | None = None, final_message: str | None = None):
        self.doctor_report = doctor_report
        self.exec_result = exec_result
        self.final_message = final_message
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if command[1] == "doctor":
            return subprocess.CompletedProcess(command, 0, stdout=json.dumps(self.doctor_report), stderr="")
        if command[1] == "exec" and "--help" in command:
            # Canned, always-passing `codex exec --help` output -- see
            # `orch.providers.codex_cli_compat.check_codex_exec_capabilities`
            # and `tests/test_provider_codex.py`'s identical fake.
            help_text = (
                "Usage: codex exec [OPTIONS] [PROMPT]\n"
                "  --json  -s, --sandbox <SANDBOX_MODE> [possible values: read-only, workspace-write, danger-full-access]\n"
                "  --skip-git-repo-check  --ignore-user-config  --ignore-rules  --ephemeral\n"
                "  -o, --output-last-message <FILE>\n"
            )
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=help_text, stderr="")
        if command[1] == "exec":
            if self.final_message is not None:
                idx = command.index("--output-last-message")
                Path(command[idx + 1]).write_text(self.final_message, encoding="utf-8")
            assert self.exec_result is not None
            return self.exec_result
        raise AssertionError(f"Unexpected command: {command}")


class _AppServerProcess:
    """Fake `subprocess.Popen`-shaped process for the app-server
    account/rate-limit preflight -- mirrors `tests/test_codex_account.py`'s
    identical double.
    """

    def __init__(self, response_lines: list[str]):
        self._lines = iter(response_lines)
        self.stdin = _Writable()
        self.stderr: object = iter(())

    @property
    def stdout(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._lines)

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


class _Writable:
    def write(self, data):
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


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


def _healthy_bucket(**overrides: object) -> dict:
    bucket = {
        "limitId": "codex", "limitName": None,
        "primary": {"usedPercent": 0, "resetsAt": 4000000000, "windowDurationMins": 10080},
        "secondary": None, "rateLimitReachedType": None, "spendControlReached": False,
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}, "individualLimit": None,
        "planType": "plus",
    }
    bucket.update(overrides)
    return bucket


def _app_server_lines(*, account: dict, rate_limits_result: dict) -> list[str]:
    return [
        json.dumps({"id": 1, "result": {"userAgent": "x", "codexHome": "/x", "platformFamily": "windows", "platformOs": "windows"}}),
        json.dumps({"id": 2, "result": {"account": account, "requiresOpenaiAuth": True}}),
        json.dumps({"id": 3, "result": rate_limits_result}),
    ]


def _app_server_popen(response_lines: list[str]):
    def factory(*args, **kwargs):
        return _AppServerProcess(list(response_lines))

    return factory


def _real_codex_worker(
    *, doctor_report: dict, app_server_lines: list[str] | None, human_auto_reload_confirmed_off: bool,
    exec_success: bool = True,
) -> tuple[CodexAnalyzer, _CodexRunner]:
    """A REAL `CodexAnalyzer` (not a fake `ProjectAnalyzer`) with a fake
    `runner`/`popen_factory` -- exercises the actual no-paid-fallback
    billing gate, not just router-level fallback.
    """
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    exec_result = subprocess.CompletedProcess([], 0, stdout="", stderr="") if exec_success else subprocess.CompletedProcess([], 1, stdout="", stderr="boom")
    runner = _CodexRunner(doctor_report=doctor_report, exec_result=exec_result, final_message=json.dumps(plan_dict) if exec_success else None)
    popen_factory = _app_server_popen(app_server_lines) if app_server_lines is not None else (lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("no app-server mocked")))
    analyzer = CodexAnalyzer(
        which=lambda name: "/usr/bin/codex", runner=runner, popen_factory=popen_factory,
        allow_paid_fallback=False, human_auto_reload_confirmed_off=human_auto_reload_confirmed_off,
    )
    return analyzer, runner


# ---------------------------------------------------------------------------
# A. Claude succeeds -> Codex never called.
# ---------------------------------------------------------------------------


def test_a_claude_success_never_calls_codex(project_root: Path, registry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done"))])
    claude = _CountingClaudeAnalyzer([_plan_response()])
    codex = _CountingCodexAnalyzer([])  # would raise if popped -- proves it's never called

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert claude.calls == 1
    assert codex.calls == 0
    assert session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert session.worker_results[-1].provider_attempts == ("claude",)
    assert session.worker_results[-1].fallback_reason == ""


# ---------------------------------------------------------------------------
# B. Claude usage-limited -> Codex no-paid-fallback preflight passes -> Codex used.
# ---------------------------------------------------------------------------


def test_b_claude_usage_limited_codex_preflight_passes_fallback_used(project_root: Path, registry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done"))])
    claude = _CountingClaudeAnalyzer([_plan_response(ProviderStatus.USAGE_LIMITED)])
    codex, codex_runner = _real_codex_worker(
        doctor_report=_SAFE_DOCTOR_REPORT,
        app_server_lines=_app_server_lines(account={"type": "chatgpt", "planType": "plus"}, rate_limits_result={"rateLimits": _healthy_bucket()}),
        human_auto_reload_confirmed_off=True,
    )

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert claude.calls == 1
    assert any("exec" in call for call in codex_runner.calls)  # Codex WAS actually invoked
    assert session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert session.worker_results[-1].provider_attempts == ("claude", "codex")
    assert "usage_limited" in session.worker_results[-1].fallback_reason


# ---------------------------------------------------------------------------
# C. Claude usage-limited -> Codex paid-safety preflight fails -> no Codex
#    exec call -> WAITING_FOR_PROVIDER.
# ---------------------------------------------------------------------------


def test_c_claude_usage_limited_codex_billing_blocked_waits_for_provider(project_root: Path, registry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])
    claude = _CountingClaudeAnalyzer([_plan_response(ProviderStatus.USAGE_LIMITED)])
    # No auto-reload confirmation supplied -- the no-paid-fallback gate must refuse before ever calling exec.
    codex, codex_runner = _real_codex_worker(
        doctor_report=_SAFE_DOCTOR_REPORT, app_server_lines=None, human_auto_reload_confirmed_off=False,
    )

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([])],
    )

    assert claude.calls == 1
    assert not any("exec" in call for call in codex_runner.calls)  # codex exec NEVER invoked
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
    assert session.pending_provider_wait.role == "worker"


# ---------------------------------------------------------------------------
# D. Claude auth failure -> same fallback rules as B/C.
# ---------------------------------------------------------------------------


def test_d_claude_auth_failure_permits_the_same_fallback_rules(project_root: Path, registry):
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="done"))])
    claude = _CountingClaudeAnalyzer([_plan_response(ProviderStatus.AUTH_REQUIRED)])
    codex, codex_runner = _real_codex_worker(
        doctor_report=_SAFE_DOCTOR_REPORT,
        app_server_lines=_app_server_lines(account={"type": "chatgpt", "planType": "plus"}, rate_limits_result={"rateLimits": _healthy_bucket()}),
        human_auto_reload_confirmed_off=True,
    )

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert claude.calls == 1
    assert any("exec" in call for call in codex_runner.calls)
    assert session.status == OrchestrationStatus.CYCLE_COMPLETE
    assert session.worker_results[-1].provider_attempts == ("claude", "codex")


# ---------------------------------------------------------------------------
# E. Claude implementation valid but EXECUTION/tests fail -> do NOT
#    provider-fallback merely because tests failed.
# ---------------------------------------------------------------------------


def test_e_claude_valid_plan_execution_failure_never_triggers_codex_fallback(project_root: Path, registry):
    _initialize(project_root, registry)
    # ORCH'S OBSERVED STATE IS AUTHORITATIVE: a GOAL_COMPLETE decision after
    # a real FAILED execution still yields EXECUTION_FAILED, never
    # CYCLE_COMPLETE -- see `orch.orchestrator`'s identically-named section.
    complete = ManagerDecision(decision_type=ManagerDecisionType.GOAL_COMPLETE, summary="looks done")
    manager = _ScriptedManager([_success_response(_delegate()), _success_response(complete)])
    claude = _CountingClaudeAnalyzer([_plan_response()])  # SUCCESS -- a real, valid plan
    codex = _CountingCodexAnalyzer([])  # would raise if ever called

    # A change generator whose command step will FAIL at execution time --
    # the router already finished (Claude succeeded) long before this.
    failing_plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"))

    class _FailingClaudeAnalyzer(_CountingClaudeAnalyzer):
        def plan(self, request: PlanRequest) -> PlanResponse:
            self.calls += 1
            plan = parse_project_plan(failing_plan_dict, goal=request.goal)
            return PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")

    claude = _FailingClaudeAnalyzer([])

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([_success(_edit_change_set())])],
    )

    assert claude.calls == 1
    assert codex.calls == 0  # NEVER called -- a failed execution is not a provider-transport failure
    assert session.status == OrchestrationStatus.EXECUTION_FAILED
    assert session.worker_results[-1].provider_attempts == ("claude",)


# ---------------------------------------------------------------------------
# F. Codex credits > 0 -> blocked for the first-live-test policy.
# ---------------------------------------------------------------------------


def test_f_codex_credits_present_blocks_no_paid_fallback():
    bucket = _healthy_bucket(credits={"hasCredits": True, "unlimited": False, "balance": "500"})
    result = AccountRateLimitResult(available=True, account={"type": "chatgpt", "planType": "plus"}, rate_limits_payload={"rateLimits": bucket})
    outcome = classify_no_paid_fallback(result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=True))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


# ---------------------------------------------------------------------------
# G. Auto-reload confirmation missing -> blocked.
# ---------------------------------------------------------------------------


def test_g_missing_confirmation_blocks_no_paid_fallback():
    bucket = _healthy_bucket()
    result = AccountRateLimitResult(available=True, account={"type": "chatgpt", "planType": "plus"}, rate_limits_payload={"rateLimits": bucket})
    outcome = classify_no_paid_fallback(result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=False))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN
    assert "confirm" in outcome.message.lower()


# ---------------------------------------------------------------------------
# H. Confirmation True + zero credits + ChatGPT auth + included plan ->
#    manager transport may proceed. (Manager-level test lives in
#    tests/test_openai_manager.py; this proves the same for the worker.)
# ---------------------------------------------------------------------------


def test_h_all_conditions_met_permits_proceeding():
    bucket = _healthy_bucket()
    result = AccountRateLimitResult(available=True, account={"type": "chatgpt", "planType": "plus"}, rate_limits_payload={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}})
    outcome = classify_no_paid_fallback(result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=True))

    assert outcome.proceed is True


# ---------------------------------------------------------------------------
# I. API-key auth detected -> blocked.
# ---------------------------------------------------------------------------


def test_i_api_key_auth_blocks_no_paid_fallback():
    result = AccountRateLimitResult(available=True, account={"type": "apiKey"}, rate_limits_payload={"rateLimits": _healthy_bucket()})
    outcome = classify_no_paid_fallback(result, context=NoPaidFallbackContext(human_auto_reload_confirmed_off=True))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.AUTH_REQUIRED


def test_i_api_key_auth_blocks_even_before_app_server_via_real_codex_analyzer(project_root: Path, registry):
    """Same as above, but through the REAL `CodexAnalyzer`'s doctor-based
    auth check (which runs FIRST, before either billing policy) -- proves
    the API-key block is not bypassable by supplying
    `human_auto_reload_confirmed_off=True`.
    """
    _initialize(project_root, registry)
    manager = _ScriptedManager([_success_response(_delegate())])
    claude = _CountingClaudeAnalyzer([_plan_response(ProviderStatus.USAGE_LIMITED)])
    codex, codex_runner = _real_codex_worker(
        doctor_report=_UNSAFE_DOCTOR_REPORT_API_KEY, app_server_lines=None, human_auto_reload_confirmed_off=True,
    )

    session = run_orchestration_cycle(
        project_root, "goal", manager=manager, worker_plan_analyzers=[claude, codex],
        worker_change_generators=[_ScriptedChangeGenerator([])],
    )

    assert not any("exec" in call for call in codex_runner.calls)
    assert session.status == OrchestrationStatus.WAITING_FOR_PROVIDER
