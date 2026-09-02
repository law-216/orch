"""Tests for `orch.providers.codex_account`'s app-server account/rate-limit
preflight (`query_account_rate_limits` / `classify_account_rate_limits`) --
see that module's "APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT". Everything
here uses a fake `popen_factory`/scripted JSON-RPC transcript; NEVER a real
`codex` subprocess and NEVER a model call.
"""

from __future__ import annotations

import json

import pytest

from orch.providers.base import ProviderStatus
from orch.providers.codex_account import (
    AccountRateLimitResult,
    classify_account_rate_limits,
    query_account_rate_limits,
)


# ---------------------------------------------------------------------------
# Fakes -- mirrors `tests/test_provider_codex.py`'s / `tests/test_openai_manager.py`'s
# identical `_FakeAppServerProcess` doubles.
# ---------------------------------------------------------------------------


class _FakeWritable:
    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, data: str) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeAppServerProcess:
    """Test double for `subprocess.Popen`'s interface. `response_lines` is
    the exact sequence of JSON-RPC response/notification lines the fake
    server "sends" back, in order. `hang` makes `stdout` yield nothing at
    all (simulating an unresponsive process, for timeout tests).
    """

    def __init__(self, response_lines: list[str] | None = None, *, hang: bool = False) -> None:
        self._lines = iter(response_lines or [])
        self._hang = hang
        self.stdin = _FakeWritable()
        self.stderr: object = iter(())
        self.terminated = False
        self.killed = False

    @property
    def stdout(self) -> "_FakeAppServerProcess":
        return self

    def __iter__(self) -> "_FakeAppServerProcess":
        return self

    def __next__(self) -> str:
        if self._hang:
            raise StopIteration  # yields nothing -- reader thread ends immediately, recv() then times out
        return next(self._lines)

    @property
    def sent_methods(self) -> list[str]:
        """Every JSON-RPC `method` this fake process was asked to send --
        used to assert item L: no `thread/start`/`turn/start`/`codex exec`/
        any model-invoking call is EVER made by this preflight.
        """
        methods = []
        for raw in self.stdin.written:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and "method" in parsed:
                methods.append(parsed["method"])
        return methods

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        self.killed = True


def _app_server_popen(process: _FakeAppServerProcess):
    def factory(*args, **kwargs):
        return process

    return factory


def _response_lines(*, account: dict | None, rate_limits_result: dict | None) -> list[str]:
    lines = [
        json.dumps({"id": 1, "result": {"userAgent": "orch-test/0.0.0", "codexHome": "/fake", "platformFamily": "windows", "platformOs": "windows"}}),
    ]
    if account is not None:
        lines.append(json.dumps({"id": 2, "result": {"account": account, "requiresOpenaiAuth": True}}))
    if rate_limits_result is not None:
        lines.append(json.dumps({"id": 3, "result": rate_limits_result}))
    return lines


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


def _chatgpt_account(*, plan_type: str = "plus") -> dict:
    return {"type": "chatgpt", "planType": plan_type, "email": None}


def _query(process: _FakeAppServerProcess, *, timeout_seconds: float = 5.0) -> AccountRateLimitResult:
    return query_account_rate_limits(
        executable="codex", cwd=".", env={}, timeout_seconds=timeout_seconds, popen_factory=_app_server_popen(process)
    )


# ---------------------------------------------------------------------------
# A. Healthy ChatGPT Plus/Pro account, included windows clearly below limit.
# ---------------------------------------------------------------------------


def test_a_healthy_chatgpt_plan_permits_proceeding():
    bucket = _healthy_bucket()
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(plan_type="plus"),
        rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    result = _query(process)
    outcome = classify_account_rate_limits(result)

    assert outcome.proceed is True
    assert process.sent_methods == ["initialize", "initialized", "account/read", "account/rateLimits/read"]


def test_a_healthy_chatgpt_pro_plan_permits_proceeding():
    bucket = _healthy_bucket(planType="pro")
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(plan_type="pro"),
        rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))
    assert outcome.proceed is True


# ---------------------------------------------------------------------------
# B. Primary window exhausted.
# ---------------------------------------------------------------------------


def test_b_primary_exhausted_yields_usage_limited():
    bucket = _healthy_bucket(primary={"usedPercent": 100, "resetsAt": 4000000000, "windowDurationMins": 10080})
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.USAGE_LIMITED
    # No exec/model-invoking call was ever made by the preflight itself.
    assert "codex exec" not in " ".join(process.sent_methods)


# ---------------------------------------------------------------------------
# C. Secondary window exhausted.
# ---------------------------------------------------------------------------


def test_c_secondary_exhausted_yields_usage_limited():
    bucket = _healthy_bucket(secondary={"usedPercent": 100, "resetsAt": 4000000000, "windowDurationMins": 43200})
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.USAGE_LIMITED


# ---------------------------------------------------------------------------
# D. rateLimitReachedType indicates a limit was reached.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reached_type",
    ["rate_limit_reached", "workspace_owner_usage_limit_reached", "workspace_member_credits_depleted"],
)
def test_d_reached_type_set_yields_usage_limited(reached_type: str):
    bucket = _healthy_bucket(rateLimitReachedType=reached_type)
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.USAGE_LIMITED


# ---------------------------------------------------------------------------
# E. Purchased credits exist, but included usage is still available -- may
#    proceed, because included usage is consumed before credits.
# ---------------------------------------------------------------------------


def test_e_credits_present_but_included_usage_healthy_still_proceeds():
    bucket = _healthy_bucket(credits={"hasCredits": True, "unlimited": False, "balance": "500"})
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is True  # credits are never themselves a blocking signal when included usage is healthy


# ---------------------------------------------------------------------------
# F. Included usage exhausted AND paid credit balance available -- MUST NOT
#    proceed under subscription-only, regardless of credits.
# ---------------------------------------------------------------------------


def test_f_included_exhausted_with_credits_available_still_blocks():
    bucket = _healthy_bucket(
        primary={"usedPercent": 100, "resetsAt": 4000000000, "windowDurationMins": 10080},
        credits={"hasCredits": True, "unlimited": False, "balance": "500"},
    )
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.USAGE_LIMITED  # never SUCCESS via credit fallback


# ---------------------------------------------------------------------------
# G. Multiple rate-limit buckets, one exhausted -- fail closed under the
#    conservative "every reported bucket must be healthy" mapping rule.
# ---------------------------------------------------------------------------


def test_g_one_of_multiple_buckets_exhausted_blocks_the_whole_request():
    healthy = _healthy_bucket(limitId="base_model_inference", limitName="gpt-reserve")
    exhausted = _healthy_bucket(limitId="codex", primary={"usedPercent": 100, "resetsAt": 4000000000, "windowDurationMins": 10080})
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(),
        rate_limits_result={
            "rateLimits": exhausted,
            "rateLimitsByLimitId": {"base_model_inference": healthy, "codex": exhausted},
        },
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.USAGE_LIMITED


def test_g_all_of_multiple_buckets_healthy_proceeds():
    bucket_a = _healthy_bucket(limitId="base_model_inference", limitName="gpt-reserve")
    bucket_b = _healthy_bucket(limitId="codex")
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(),
        rate_limits_result={"rateLimits": bucket_b, "rateLimitsByLimitId": {"base_model_inference": bucket_a, "codex": bucket_b}},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is True


# ---------------------------------------------------------------------------
# H. planType/auth missing -> BILLING_UNCERTAIN.
# ---------------------------------------------------------------------------


def test_h_missing_plan_type_is_billing_uncertain():
    process = _FakeAppServerProcess(_response_lines(
        account={"type": "chatgpt", "planType": None, "email": None},
        rate_limits_result={"rateLimits": _healthy_bucket()},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_h_unknown_plan_type_is_billing_uncertain():
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(plan_type="unknown"),
        rate_limits_result={"rateLimits": _healthy_bucket()},
    ))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_h_missing_account_is_billing_uncertain():
    process = _FakeAppServerProcess(_response_lines(account=None, rate_limits_result={"rateLimits": _healthy_bucket()}))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_h_api_key_account_blocks_as_auth_required():
    process = _FakeAppServerProcess(_response_lines(account={"type": "apiKey"}, rate_limits_result={"rateLimits": _healthy_bucket()}))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.AUTH_REQUIRED


def test_h_amazon_bedrock_account_blocks():
    process = _FakeAppServerProcess(_response_lines(account={"type": "amazonBedrock"}, rate_limits_result={"rateLimits": _healthy_bucket()}))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.AUTH_REQUIRED


def test_h_ambiguous_spend_control_reached_is_billing_uncertain():
    bucket = _healthy_bucket(spendControlReached=None)
    process = _FakeAppServerProcess(_response_lines(account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket}))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_h_missing_used_percent_is_billing_uncertain():
    bucket = _healthy_bucket(primary={"resetsAt": 4000000000, "windowDurationMins": 10080})  # no usedPercent
    process = _FakeAppServerProcess(_response_lines(account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket}))
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


# ---------------------------------------------------------------------------
# I. Malformed JSON-RPC -> BILLING_UNCERTAIN.
# ---------------------------------------------------------------------------


def test_i_non_json_line_is_billing_uncertain():
    process = _FakeAppServerProcess(["not json at all {{{"])
    outcome = classify_account_rate_limits(_query(process, timeout_seconds=0.2))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_i_initialize_response_missing_result_is_billing_uncertain():
    process = _FakeAppServerProcess([json.dumps({"id": 1, "error": {"code": -1, "message": "boom"}})])
    outcome = classify_account_rate_limits(_query(process, timeout_seconds=0.2))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_i_account_read_result_not_an_object_is_billing_uncertain():
    lines = [
        json.dumps({"id": 1, "result": {"userAgent": "x", "codexHome": "/x", "platformFamily": "windows", "platformOs": "windows"}}),
        json.dumps({"id": 2, "result": "not an object"}),
    ]
    process = _FakeAppServerProcess(lines)
    outcome = classify_account_rate_limits(_query(process, timeout_seconds=0.2))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_i_interleaved_notifications_are_skipped_not_mistaken_for_a_response():
    """The real installed app-server interleaves unsolicited notifications
    (e.g. `remoteControl/status/changed`) with responses on the same
    stream (confirmed against the real binary) -- these must be skipped,
    never mistaken for the expected response.
    """
    bucket = _healthy_bucket()
    lines = [
        json.dumps({"id": 1, "result": {"userAgent": "x", "codexHome": "/x", "platformFamily": "windows", "platformOs": "windows"}}),
        json.dumps({"method": "remoteControl/status/changed", "params": {"status": "disabled"}, "emittedAtMs": 1}),
        json.dumps({"id": 2, "result": {"account": _chatgpt_account(), "requiresOpenaiAuth": True}}),
        json.dumps({"method": "account/updated", "params": {}}),
        json.dumps({"id": 3, "result": {"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}}}),
    ]
    process = _FakeAppServerProcess(lines)
    outcome = classify_account_rate_limits(_query(process))

    assert outcome.proceed is True


# ---------------------------------------------------------------------------
# J. Timeout -> fail closed.
# ---------------------------------------------------------------------------


def test_j_hung_process_times_out_and_fails_closed():
    process = _FakeAppServerProcess(hang=True)
    outcome = classify_account_rate_limits(_query(process, timeout_seconds=0.1))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_j_response_arrives_after_account_read_but_rate_limits_hangs():
    lines = [
        json.dumps({"id": 1, "result": {"userAgent": "x", "codexHome": "/x", "platformFamily": "windows", "platformOs": "windows"}}),
        json.dumps({"id": 2, "result": {"account": _chatgpt_account(), "requiresOpenaiAuth": True}}),
        # no id=3 response ever arrives
    ]
    process = _FakeAppServerProcess(lines)
    outcome = classify_account_rate_limits(_query(process, timeout_seconds=0.1))

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


# ---------------------------------------------------------------------------
# K. App-server unsupported/unavailable -> BILLING_UNCERTAIN (the existing
#    fallback behavior is retained, never a different/weaker status).
# ---------------------------------------------------------------------------


def test_k_app_server_subcommand_not_found_is_billing_uncertain():
    def _raise(*args, **kwargs):
        raise FileNotFoundError("codex: no such subcommand: app-server")

    result = query_account_rate_limits(executable="codex", cwd=".", env={}, timeout_seconds=1.0, popen_factory=_raise)
    outcome = classify_account_rate_limits(result)

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


def test_k_launch_error_is_billing_uncertain():
    def _raise(*args, **kwargs):
        raise OSError("permission denied")

    result = query_account_rate_limits(executable="codex", cwd=".", env={}, timeout_seconds=1.0, popen_factory=_raise)
    outcome = classify_account_rate_limits(result)

    assert outcome.proceed is False
    assert outcome.status == ProviderStatus.BILLING_UNCERTAIN


# ---------------------------------------------------------------------------
# L. Absolutely no thread/start, turn/start, codex exec, or any
#    model-invoking method is ever sent by this preflight.
# ---------------------------------------------------------------------------


_FORBIDDEN_METHOD_SUBSTRINGS = ("thread/start", "turn/start", "exec", "codex exec")


def test_l_preflight_never_sends_a_model_invoking_method():
    bucket = _healthy_bucket()
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    _query(process)

    assert process.sent_methods == ["initialize", "initialized", "account/read", "account/rateLimits/read"]
    for method in process.sent_methods:
        for forbidden in _FORBIDDEN_METHOD_SUBSTRINGS:
            assert forbidden not in method, f"preflight sent forbidden method: {method}"


def test_l_process_is_always_terminated_after_the_query():
    bucket = _healthy_bucket()
    process = _FakeAppServerProcess(_response_lines(
        account=_chatgpt_account(), rate_limits_result={"rateLimits": bucket, "rateLimitsByLimitId": {"codex": bucket}},
    ))
    _query(process)

    assert process.terminated is True


def test_l_process_is_terminated_even_on_timeout():
    process = _FakeAppServerProcess(hang=True)
    _query(process, timeout_seconds=0.1)

    assert process.terminated is True
