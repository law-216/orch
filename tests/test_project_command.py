from __future__ import annotations

import sys
from pathlib import Path

import pytest

from orch.command_spec import CommandSpec
from orch.project_command import validate_project_command_spec


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "taskflow").mkdir(parents=True)
    (root / "taskflow" / "__init__.py").write_text("", encoding="utf-8")
    (root / "taskflow" / "cli.py").write_text("", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "verify.py").write_text("", encoding="utf-8")
    return root


PYTHON = sys.executable


def test_python_module_invocation_is_valid(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "-m", "taskflow", "--help"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is True


def test_python_submodule_invocation_is_valid(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "-m", "taskflow.cli", "list"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is True


def test_python_script_invocation_is_valid(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "scripts/verify.py"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is True


def test_module_not_in_project_is_rejected(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "-m", "os"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is False


def test_module_pip_style_is_rejected(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "-m", "pip", "install", "requests"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False


def test_script_outside_project_is_rejected(project_root: Path, tmp_path: Path):
    outside = tmp_path / "outside.py"
    outside.write_text("", encoding="utf-8")
    # `CommandSpec.from_dict` would already reject ".." at construction in
    # real use (see `orch.command_spec`); construct the dataclass directly
    # here to exercise THIS module's own independent, defense-in-depth check.
    spec = CommandSpec(argv=(PYTHON, "../outside.py"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is True


def test_nonexistent_script_is_rejected(project_root: Path):
    spec = CommandSpec(argv=(PYTHON, "scripts/does_not_exist.py"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False


def test_non_py_script_is_rejected(project_root: Path):
    (project_root / "scripts" / "run.sh").write_text("", encoding="utf-8")
    spec = CommandSpec(argv=(PYTHON, "scripts/run.sh"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False


def test_disallowed_executable_git_is_denied(project_root: Path):
    spec = CommandSpec(argv=("git", "push"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is True


def test_disallowed_executable_shell_is_denied(project_root: Path):
    for exe in ("cmd", "powershell", "pwsh", "sh", "bash"):
        spec = CommandSpec(argv=(exe, "-c", "echo hi") if exe not in ("cmd", "powershell", "pwsh") else (exe, "/c", "echo hi"))
        result = validate_project_command_spec(spec, project_root, PYTHON)
        assert result.ok is False, exe
        assert result.dangerous is True, exe


def test_disallowed_executable_curl_is_denied(project_root: Path):
    spec = CommandSpec(argv=("curl", "https://example.com"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is True


def test_unapproved_executable_is_rejected_not_denied(project_root: Path):
    """An executable that isn't in the explicit dangerous list but also
    isn't the trusted Python interpreter is rejected (HUMAN_APPROVAL_REQUIRED
    territory, not an outright DENIED) -- see `orch.plan_permissions`'s use
    of `ProjectCommandValidation.dangerous`.
    """
    spec = CommandSpec(argv=("node", "scripts/verify.js"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is False


def test_cwd_escape_is_denied(project_root: Path):
    # `CommandSpec.from_dict` would reject ".." at construction in real
    # use; construct directly to exercise this module's own independent,
    # defense-in-depth check.
    spec = CommandSpec(argv=(PYTHON, "-m", "taskflow"), cwd="..")
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is True


def test_bare_python_name_resolving_to_same_interpreter_is_accepted(project_root: Path):
    import shutil

    which_python = shutil.which("python") or shutil.which("python3")
    if which_python is None:
        pytest.skip("no bare 'python'/'python3' on PATH to test against")
    import os

    if os.path.realpath(which_python) != os.path.realpath(PYTHON):
        pytest.skip("PATH python is not the same interpreter as sys.executable")
    argv0 = "python" if shutil.which("python") else "python3"
    spec = CommandSpec(argv=(argv0, "-m", "taskflow"))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is True


def test_python_with_no_module_or_script_is_rejected(project_root: Path):
    spec = CommandSpec(argv=(PYTHON,))
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False


def test_empty_argv_is_denied(project_root: Path):
    spec = CommandSpec(argv=())
    result = validate_project_command_spec(spec, project_root, PYTHON)
    assert result.ok is False
    assert result.dangerous is True
