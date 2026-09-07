from __future__ import annotations

import json
from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import EXIT_GENERAL_ERROR, EXIT_SUCCESS, main
from orch.errors import ConfigError
from orch.provider_status import ProviderConnectionStatus


@pytest.fixture(autouse=True)
def isolated_orch_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))


def _connection(
    *,
    connection_id: str,
    vendor: str,
    connection_type: str = "local_subscription_cli",
    display_name: str,
    roles: tuple[str, ...],
    runtime_supported: bool = True,
    implementation_status: str = "supported",
    status: str | None,
    billing_model: str = "included_plan",
    authenticated: bool | None = None,
    subscription_type: str | None = None,
    detail_message: str = "",
    credential_configured: bool | None = None,
    billing_authorized: bool | None = None,
    execution_ready: bool | None = None,
) -> ProviderConnectionStatus:
    # Default `execution_ready` to the same formula
    # `orch.provider_status.describe_provider_status` uses for
    # LOCAL_SUBSCRIPTION_CLI connections (`status == "available"`) unless
    # a test explicitly overrides it (e.g. for an API_KEY-style fixture
    # where `execution_ready` can be True while `status` stays None).
    resolved_execution_ready = execution_ready if execution_ready is not None else (status == "available")
    return ProviderConnectionStatus(
        connection_id=connection_id,
        vendor=vendor,
        connection_type=connection_type,
        display_name=display_name,
        roles=roles,
        runtime_supported=runtime_supported,
        implementation_status=implementation_status,
        status=status,
        billing_model=billing_model,
        authenticated=authenticated,
        subscription_type=subscription_type,
        detail_message=detail_message,
        subscription_only=True,
        paid_fallback_allowed=False,
        credential_configured=credential_configured,
        billing_authorized=billing_authorized,
        execution_ready=resolved_execution_ready,
    )


_ALL_AVAILABLE = (
    _connection(
        connection_id="claude-code-cli", vendor="anthropic", display_name="Claude Code",
        roles=("primary_worker",), status="available", authenticated=True, subscription_type="pro",
    ),
    _connection(
        connection_id="codex-cli", vendor="openai", display_name="ChatGPT / Codex",
        roles=("manager", "fallback_worker"), status="available", authenticated=True, subscription_type="plus",
    ),
)

_NEEDS_ATTENTION = (
    _connection(
        connection_id="claude-code-cli", vendor="anthropic", display_name="Claude Code",
        roles=("primary_worker",), status="unavailable", authenticated=None,
        detail_message="Claude Code CLI was not found on PATH.",
    ),
    _connection(
        connection_id="codex-cli", vendor="openai", display_name="ChatGPT / Codex",
        roles=("manager", "fallback_worker"), status="auth_required", authenticated=False,
        detail_message="Codex is not signed in with a ChatGPT subscription session.",
    ),
)

_WITH_UNSUPPORTED_CONNECTION = _ALL_AVAILABLE + (
    _connection(
        connection_id="openai-api", vendor="openai", connection_type="api_key", display_name="OpenAI (API)",
        roles=(), runtime_supported=False, implementation_status="not_implemented", status=None,
        billing_model="provider_metered",
        detail_message="'api_key' connections for openai have no runtime implementation in this Orch version yet.",
    ),
)


def test_doctor_help_works(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["doctor", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--json" in captured.out


def test_doctor_exits_zero_when_all_connections_available(monkeypatch):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ALL_AVAILABLE)

    exit_code = main(["doctor"])

    assert exit_code == EXIT_SUCCESS


def test_doctor_exits_zero_even_when_connections_need_attention(monkeypatch):
    """The core requirement of this milestone: a healthy DIAGNOSTIC (the
    check itself ran successfully) must exit 0 regardless of what it found,
    so PowerShell/CI/installers never misread "not authenticated yet" as
    process failure. Readiness is reported as DATA, not exit status.
    """
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _NEEDS_ATTENTION)

    exit_code = main(["doctor"])

    assert exit_code == EXIT_SUCCESS


def test_doctor_text_output_reports_overall_status(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _NEEDS_ATTENTION)

    main(["doctor"])

    captured = capsys.readouterr()
    assert "Overall: attention_needed" in captured.out
    assert "no model calls were made" in captured.out


def test_doctor_text_output_shows_login_command_for_auth_required(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _NEEDS_ATTENTION)

    main(["doctor"])

    captured = capsys.readouterr()
    assert "Next step: codex login" in captured.out
    # Claude's entry here is `unavailable` (CLI missing), not `auth_required`
    # -- it must NOT get a login-command suggestion (installing, not
    # logging in, is the correct next step).
    assert "Next step: claude login" not in captured.out


def test_doctor_json_schema_when_ready(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ALL_AVAILABLE)

    exit_code = main(["doctor", "--json"])

    assert exit_code == EXIT_SUCCESS
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 2
    assert payload["overall_status"] == "ready"
    assert len(payload["connections"]) == 2
    by_id = {c["connection_id"]: c for c in payload["connections"]}
    assert by_id["claude-code-cli"]["roles"] == ["primary_worker"]
    assert set(by_id["codex-cli"]["roles"]) == {"manager", "fallback_worker"}
    for entry in payload["connections"]:
        assert entry["login_command"] is None


def test_doctor_json_schema_when_attention_needed(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _NEEDS_ATTENTION)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "attention_needed"

    by_id = {c["connection_id"]: c for c in payload["connections"]}
    assert by_id["codex-cli"]["login_command"] == "codex login"
    # Claude is `unavailable` here (CLI missing) -- no login command, since
    # logging in cannot fix a missing executable.
    assert by_id["claude-code-cli"]["login_command"] is None
    assert by_id["claude-code-cli"]["status"] == "unavailable"


def test_doctor_json_output_is_the_only_thing_printed(monkeypatch, capsys):
    """`--json` output must be parseable as-is (e.g. by PowerShell's
    `ConvertFrom-Json`) -- no banner/prose lines mixed into stdout.
    """
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ALL_AVAILABLE)

    main(["doctor", "--json"])

    captured = capsys.readouterr()
    json.loads(captured.out)  # must not raise


def test_doctor_reports_internal_failure_without_crashing(monkeypatch, capsys):
    def _raise():
        raise ConfigError("Configuration file 'config/global.yaml' is not valid YAML.")

    monkeypatch.setattr(cli, "describe_provider_status", _raise)

    exit_code = main(["doctor"])

    assert exit_code == EXIT_GENERAL_ERROR
    captured = capsys.readouterr()
    assert "could not complete the provider diagnostic" in captured.err


def test_doctor_never_touches_real_subprocess_or_network(monkeypatch):
    """Sanity check that this test module never exercises the real
    `describe_provider_status` (which would shell out to `claude`/`codex`)
    -- every test above monkeypatches it explicitly.
    """
    calls: list[str] = []
    monkeypatch.setattr(cli, "describe_provider_status", lambda: calls.append("called") or _ALL_AVAILABLE)

    main(["doctor"])

    assert calls == ["called"]


# ---------------------------------------------------------------------------
# Declared-but-unsupported connections: implementation state must never be
# reported as an authentication/readiness failure.
# ---------------------------------------------------------------------------


def test_doctor_json_reports_unsupported_connection_truthfully(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _WITH_UNSUPPORTED_CONNECTION)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    by_id = {c["connection_id"]: c for c in payload["connections"]}
    unsupported = by_id["openai-api"]

    assert unsupported["runtime_supported"] is False
    assert unsupported["implementation_status"] == "not_implemented"
    assert unsupported["status"] is None
    assert unsupported["login_command"] is None
    assert unsupported["roles"] == []


def test_doctor_unsupported_connection_does_not_block_overall_ready(monkeypatch, capsys):
    """A declared-but-unassigned, not-yet-implemented connection has no
    active role, so it must never flip `overall_status` away from "ready".
    """
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _WITH_UNSUPPORTED_CONNECTION)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "ready"


# ---------------------------------------------------------------------------
# Phase 4A M5 -- execution_ready vs. operational status for Anthropic API.
# ---------------------------------------------------------------------------

_ANTHROPIC_API_EXECUTION_READY = (
    _connection(
        connection_id="anthropic-api-work", vendor="anthropic", connection_type="api_key",
        display_name="Anthropic API", roles=("primary_worker",), status=None,
        billing_model="provider_metered", credential_configured=True, billing_authorized=True,
        execution_ready=True, detail_message="Credential configured and paid API usage authorized; remote validity has not been checked.",
    ),
)


# 11. Doctor overall_status can be ready for an execution-ready Anthropic
# API connection while still reporting remote validity as unverified.
def test_doctor_overall_ready_for_execution_ready_anthropic_connection_with_unverified_status(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ANTHROPIC_API_EXECUTION_READY)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "ready"
    entry = payload["connections"][0]
    assert entry["execution_ready"] is True
    assert entry["status"] is None  # never fabricated as "available"


def test_doctor_text_shows_execution_ready_and_unverified_remote_validity(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ANTHROPIC_API_EXECUTION_READY)

    main(["doctor"])

    captured = capsys.readouterr()
    assert "Execution ready: yes" in captured.out
    assert "Remote validity: not verified" in captured.out
    assert "Overall: ready" in captured.out
    # Never rendered as a fabricated operational "Status: available".
    assert "Status: available" not in captured.out


def test_doctor_overall_attention_needed_when_execution_not_ready(monkeypatch, capsys):
    not_ready = (
        _connection(
            connection_id="anthropic-api-work", vendor="anthropic", connection_type="api_key",
            display_name="Anthropic API", roles=("primary_worker",), status=None,
            billing_model="provider_metered", credential_configured=False, billing_authorized=True,
            execution_ready=False, detail_message="Paid API usage is authorized, but no credential is configured for this connection.",
        ),
    )
    monkeypatch.setattr(cli, "describe_provider_status", lambda: not_ready)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "attention_needed"


def test_doctor_text_shows_implementation_state_not_auth_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _WITH_UNSUPPORTED_CONNECTION)

    main(["doctor"])

    captured = capsys.readouterr()
    assert "Not supported by this Orch version yet." in captured.out
    # Must never render as an operational status line for an
    # unsupported connection.
    assert "Status: unavailable" not in captured.out
    assert "Status: auth_required" not in captured.out
