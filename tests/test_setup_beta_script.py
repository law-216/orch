"""Static, non-executing checks on setup-beta.ps1.

These tests never RUN the script (that would install real software and
build the real frontend) -- they only read its text and, where a
PowerShell interpreter is available, ask PowerShell's own parser to
validate its syntax without executing it. See BETA_SETUP.md for how a beta
user actually runs it.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "setup-beta.ps1"

# Development-machine-specific strings that must never appear in a script
# meant to run unmodified on an external beta user's machine.
_FORBIDDEN_SUBSTRINGS = (
    "lawma",
    r"C:\Users\lawma",
    "C:/Users/lawma",
)

# Crude, deliberately broad heuristics for an accidentally-embedded secret.
# This script never handles credentials at all, so none of these should
# ever legitimately appear.
_SECRET_LOOKING_SUBSTRINGS = (
    "ANTHROPIC_API_KEY=",
    "OPENAI_API_KEY=",
    "sk-ant-",
    "sk-proj-",
    "ghp_",
)


def _find_powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def test_setup_beta_script_exists() -> None:
    assert _SCRIPT_PATH.is_file(), f"Expected {_SCRIPT_PATH} to exist."


def test_setup_beta_script_has_no_hardcoded_dev_username_or_path() -> None:
    text = _SCRIPT_PATH.read_text(encoding="utf-8")
    for forbidden in _FORBIDDEN_SUBSTRINGS:
        assert forbidden not in text, f"Found development-machine-specific string {forbidden!r} in setup-beta.ps1"


def test_setup_beta_script_has_no_secret_looking_strings() -> None:
    text = _SCRIPT_PATH.read_text(encoding="utf-8")
    for pattern in _SECRET_LOOKING_SUBSTRINGS:
        assert pattern not in text, f"Found secret-looking string {pattern!r} in setup-beta.ps1"


def test_setup_beta_script_resolves_repo_root_dynamically() -> None:
    text = _SCRIPT_PATH.read_text(encoding="utf-8")
    assert "$PSScriptRoot" in text


def test_setup_beta_script_never_hardcodes_a_drive_absolute_repo_path() -> None:
    """No `C:\\...\\orch`-shaped absolute path standing in for the repo
    root -- it must always be derived from `$PSScriptRoot`.
    """
    text = _SCRIPT_PATH.read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith(".NOTES") or ".SYNOPSIS" in stripped:
            continue
        assert "C:\\" not in line, f"Found a hardcoded absolute Windows path in setup-beta.ps1: {line!r}"


def test_setup_beta_script_installs_api_anthropic_extra() -> None:
    """Phase 4A M6: the Providers GUI is now a normal, user-facing way to
    add/use an Anthropic API connection, so the standard beta install must
    include the `api-anthropic` extra (`keyring` + the `anthropic` SDK) --
    not leave a beta user to discover it manually after clicking
    "Configure credential". See `pyproject.toml`'s `api-anthropic` extra
    and `CREDENTIALS.md`.
    """
    text = _SCRIPT_PATH.read_text(encoding="utf-8")
    assert ".[dev,ui,api-anthropic]" in text, (
        "setup-beta.ps1 must install the '.[dev,ui,api-anthropic]' extras bundle so the Providers "
        "GUI's Anthropic API connection feature works out of the box."
    )
    assert ".[dev,ui]'" not in text, "setup-beta.ps1 still installs the old '.[dev,ui]' bundle somewhere."


def test_setup_beta_script_never_requests_credentials() -> None:
    text = _SCRIPT_PATH.read_text(encoding="utf-8").lower()
    for term in ("read-host", "get-credential", "password", "api key", "api_key", "token"):
        assert term not in text, f"setup-beta.ps1 appears to reference {term!r} -- it must never request credentials."


@pytest.mark.skipif(_find_powershell() is None, reason="No PowerShell interpreter available on this machine.")
def test_setup_beta_script_parses_as_valid_powershell() -> None:
    """Asks PowerShell's own parser to validate the script's syntax WITHOUT
    executing any of it (`Parser.ParseFile` only builds an AST; it never
    runs a single line) -- so this never installs anything, calls any
    network/provider CLI, or touches the real filesystem beyond reading
    the script file itself.
    """
    shell = _find_powershell()
    assert shell is not None

    probe = (
        "$errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{_SCRIPT_PATH.as_posix()}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_ }; exit 1 } else { exit 0 }"
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-Command", probe],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"setup-beta.ps1 failed to parse:\n{result.stdout}\n{result.stderr}"
