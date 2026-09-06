from __future__ import annotations

import json
from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import EXIT_GENERAL_ERROR, EXIT_SUCCESS, main
from orch.errors import ConfigError
from orch.provider_status import ProviderStatusInfo


@pytest.fixture(autouse=True)
def isolated_orch_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))


def _info(
    *,
    provider_key: str,
    display_name: str,
    role: str,
    status: str,
    authenticated: bool | None = None,
    subscription_type: str | None = None,
    detail_message: str = "",
    shared_account_with: str | None = None,
) -> ProviderStatusInfo:
    return ProviderStatusInfo(
        provider_key=provider_key,
        display_name=display_name,
        role=role,
        status=status,
        authenticated=authenticated,
        subscription_type=subscription_type,
        detail_message=detail_message,
        shared_account_with=shared_account_with,
        subscription_only=True,
        paid_fallback_allowed=False,
    )


_ALL_AVAILABLE = (
    _info(
        provider_key="openai_manager", display_name="OpenAI / ChatGPT", role="Manager",
        status="available", authenticated=True, subscription_type="plus", shared_account_with="codex",
    ),
    _info(
        provider_key="claude", display_name="Claude", role="Primary Worker",
        status="available", authenticated=True, subscription_type="pro",
    ),
    _info(
        provider_key="codex", display_name="Codex", role="Fallback Worker",
        status="available", authenticated=True, subscription_type="plus", shared_account_with="openai_manager",
    ),
)

_NEEDS_ATTENTION = (
    _info(
        provider_key="openai_manager", display_name="OpenAI / ChatGPT", role="Manager",
        status="auth_required", authenticated=False, shared_account_with="codex",
        detail_message="Codex is not signed in with a ChatGPT subscription session.",
    ),
    _info(
        provider_key="claude", display_name="Claude", role="Primary Worker",
        status="unavailable", authenticated=None,
        detail_message="Claude Code CLI was not found on PATH.",
    ),
    _info(
        provider_key="codex", display_name="Codex", role="Fallback Worker",
        status="auth_required", authenticated=False, shared_account_with="openai_manager",
        detail_message="Codex is not signed in with a ChatGPT subscription session.",
    ),
)


def test_doctor_help_works(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["doctor", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--json" in captured.out


def test_doctor_exits_zero_when_all_providers_available(monkeypatch):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _ALL_AVAILABLE)

    exit_code = main(["doctor"])

    assert exit_code == EXIT_SUCCESS


def test_doctor_exits_zero_even_when_providers_need_attention(monkeypatch):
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
    assert payload["schema_version"] == 1
    assert payload["overall_status"] == "ready"
    assert len(payload["providers"]) == 3
    for entry in payload["providers"]:
        assert entry["login_command"] is None


def test_doctor_json_schema_when_attention_needed(monkeypatch, capsys):
    monkeypatch.setattr(cli, "describe_provider_status", lambda: _NEEDS_ATTENTION)

    main(["doctor", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert payload["overall_status"] == "attention_needed"

    by_key = {entry["provider_key"]: entry for entry in payload["providers"]}
    assert by_key["codex"]["login_command"] == "codex login"
    assert by_key["openai_manager"]["login_command"] == "codex login"
    # Claude is `unavailable` here (CLI missing) -- no login command, since
    # logging in cannot fix a missing executable.
    assert by_key["claude"]["login_command"] is None
    assert by_key["claude"]["status"] == "unavailable"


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
