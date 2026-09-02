from __future__ import annotations

from orch.diagnostic_text import DEFAULT_MAX_DIAGNOSTIC_CHARS, bounded_diagnostic


def test_empty_input_returns_empty_string():
    assert bounded_diagnostic("") == ""


def test_useful_cli_parser_error_is_preserved():
    text = "error: unexpected argument '--ask-for-approval' found\n\nUsage: codex exec [OPTIONS] [PROMPT]"
    out = bounded_diagnostic(text)
    assert "unexpected argument" in out
    assert "--ask-for-approval" in out


def test_openai_style_secret_key_is_redacted():
    out = bounded_diagnostic("OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz123456 was rejected")
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in out
    assert "[redacted]" in out


def test_bearer_token_is_redacted():
    out = bounded_diagnostic("Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789")
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in out
    assert "[redacted]" in out


def test_generic_credential_shaped_key_value_is_redacted():
    out = bounded_diagnostic("auth_token: sekritsekritsekritsekritsekrit123 in config")
    assert "sekritsekritsekritsekritsekrit123" not in out


def test_output_is_bounded_to_max_chars():
    text = "error: unexpected argument " + ("word " * 500)
    out = bounded_diagnostic(text)
    assert len(out) <= DEFAULT_MAX_DIAGNOSTIC_CHARS


def test_output_is_bounded_to_custom_max_chars():
    out = bounded_diagnostic("x " * 500, max_chars=50)
    assert len(out) <= 50


def test_whitespace_is_collapsed_before_bounding():
    out = bounded_diagnostic("error:\n\n\n   unexpected    argument")
    assert out == "error: unexpected argument"
