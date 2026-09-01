from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from orch.command_execution import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    MAX_CAPTURED_OUTPUT_CHARS,
    execute_command_spec,
    sanitize_subprocess_environment,
)
from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / "sub").mkdir(parents=True)
    return root


def _py(*args: str) -> tuple[str, ...]:
    """Build an argv that always resolves to the current interpreter -- makes
    these tests hermetic (no dependency on `python`/`python3` on PATH).
    """
    return (sys.executable, *args)


# ---------------------------------------------------------------------------
# shell=False / argv-as-list safety
# ---------------------------------------------------------------------------


def test_argv_passed_as_list_not_shell_string(project_root: Path):
    captured: dict[str, object] = {}

    class _Recorder:
        def __call__(self, argv, **kwargs):
            captured["argv"] = argv
            captured["shell"] = kwargs.get("shell")
            return _FakeProcess(returncode=0, stdout="", stderr="")

    spec = CommandSpec(argv=("echo", "hello world", "&&", "rm -rf /"))
    execute_command_spec(spec, project_root, popen=_Recorder())

    assert captured["argv"] == ["echo", "hello world", "&&", "rm -rf /"]
    assert isinstance(captured["argv"], list)
    assert captured["shell"] is False


class _FakeProcess:
    """Minimal stand-in for `subprocess.Popen` used by the recorder tests above."""

    def __init__(self, *, returncode: int, stdout: str, stderr: str, raise_timeout: bool = False):
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._raise_timeout = raise_timeout
        self.killed = False

    def communicate(self, timeout: float | None = None):
        if self._raise_timeout and not self.killed:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0)
        return self._stdout, self._stderr

    def kill(self):
        self.killed = True


def test_shell_metacharacters_never_interpreted(project_root: Path):
    """A literal `argv` entry containing shell metacharacters must be passed
    through completely unchanged -- there is no code path here that could
    ever interpret it.
    """
    marker_file = project_root / "should-not-exist.txt"
    spec = CommandSpec(argv=_py("-c", "print('$(touch should-not-exist.txt); rm -rf .')"))
    result = execute_command_spec(spec, project_root, timeout_seconds=10)

    assert result.return_code == 0
    assert "$(touch" in result.stdout  # printed literally, never executed
    assert not marker_file.exists()


# ---------------------------------------------------------------------------
# cwd validation
# ---------------------------------------------------------------------------


def test_cwd_inside_project_is_allowed(project_root: Path):
    spec = CommandSpec(argv=_py("-c", "print('ok')"), cwd="sub")
    result = execute_command_spec(spec, project_root, timeout_seconds=10)
    assert result.return_code == 0
    assert "ok" in result.stdout


def test_cwd_escaping_project_root_is_blocked(project_root: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    spec = object.__new__(CommandSpec)
    object.__setattr__(spec, "argv", _py("-c", "print('should not run')"))
    object.__setattr__(spec, "cwd", "../outside")
    object.__setattr__(spec, "purpose", "")

    with pytest.raises(InvalidCommandSpecError):
        execute_command_spec(spec, project_root, timeout_seconds=10)


@pytest.mark.skipif(os.name != "nt", reason="exercises a Windows directory junction specifically")
def test_cwd_through_parent_junction_escape_is_blocked(project_root: Path, tmp_path: Path):
    """A `cwd` like `redirected` must be rejected if `redirected` itself is a
    junction pointing outside the project -- mirrors
    `orch.change_set_validator`'s identical real-junction regression test.
    """
    outside = tmp_path / "outside"
    outside.mkdir()

    junction = project_root / "redirected"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr

    spec = CommandSpec(argv=_py("-c", "print('should not run')"), cwd="redirected")
    with pytest.raises(InvalidCommandSpecError):
        execute_command_spec(spec, project_root, timeout_seconds=10)


def test_cwd_revalidated_even_if_it_no_longer_exists(project_root: Path):
    spec = CommandSpec(argv=_py("-c", "print('x')"), cwd="does-not-exist")
    with pytest.raises(InvalidCommandSpecError):
        execute_command_spec(spec, project_root, timeout_seconds=10)


# ---------------------------------------------------------------------------
# timeout / return code / output capture
# ---------------------------------------------------------------------------


def test_timeout_marks_timed_out_and_kills_process(project_root: Path):
    fake = _FakeProcess(returncode=-9, stdout="partial", stderr="", raise_timeout=True)
    spec = CommandSpec(argv=_py("-c", "pass"))

    result = execute_command_spec(spec, project_root, timeout_seconds=0.01, popen=lambda *a, **k: fake)

    assert result.timed_out is True
    assert result.return_code is None
    assert fake.killed is True


def test_non_zero_return_code_is_captured(project_root: Path):
    spec = CommandSpec(argv=_py("-c", "import sys; sys.exit(3)"))
    result = execute_command_spec(spec, project_root, timeout_seconds=10)
    assert result.return_code == 3
    assert result.timed_out is False


def test_stdout_and_stderr_are_captured_separately(project_root: Path):
    spec = CommandSpec(
        argv=_py("-c", "import sys; print('out-line'); print('err-line', file=sys.stderr)")
    )
    result = execute_command_spec(spec, project_root, timeout_seconds=10)
    assert "out-line" in result.stdout
    assert "err-line" in result.stderr
    assert "err-line" not in result.stdout


def test_output_truncation_is_recorded(project_root: Path):
    fake = _FakeProcess(returncode=0, stdout="x" * (MAX_CAPTURED_OUTPUT_CHARS + 500), stderr="")
    spec = CommandSpec(argv=_py("-c", "pass"))

    result = execute_command_spec(spec, project_root, popen=lambda *a, **k: fake)

    assert result.stdout_truncated is True
    assert len(result.stdout) == MAX_CAPTURED_OUTPUT_CHARS
    assert result.stderr_truncated is False


def test_default_timeout_is_finite():
    assert DEFAULT_COMMAND_TIMEOUT_SECONDS > 0
    assert DEFAULT_COMMAND_TIMEOUT_SECONDS < 24 * 60 * 60


# ---------------------------------------------------------------------------
# environment sanitization
# ---------------------------------------------------------------------------


def test_sanitize_strips_known_secret_shaped_variables():
    env = {
        "PATH": "/usr/bin",
        "ANTHROPIC_API_KEY": "sk-secret",
        "OPENAI_API_KEY": "sk-secret2",
        "AWS_SECRET_ACCESS_KEY": "secret3",
        "MY_APP_AUTH_TOKEN": "tok",
        "SOME_PASSWORD": "pw",
        "HOME": "/home/user",
        "LANG": "en_US.UTF-8",
    }
    sanitized = sanitize_subprocess_environment(env)
    assert "ANTHROPIC_API_KEY" not in sanitized
    assert "OPENAI_API_KEY" not in sanitized
    assert "AWS_SECRET_ACCESS_KEY" not in sanitized
    assert "MY_APP_AUTH_TOKEN" not in sanitized
    assert "SOME_PASSWORD" not in sanitized
    assert sanitized["PATH"] == "/usr/bin"
    assert sanitized["HOME"] == "/home/user"
    assert sanitized["LANG"] == "en_US.UTF-8"


def test_sanitize_never_mutates_input_mapping():
    original = {"PATH": "/usr/bin", "ANTHROPIC_API_KEY": "secret"}
    frozen_copy = dict(original)
    sanitize_subprocess_environment(original)
    assert original == frozen_copy


def test_child_environment_actually_used_by_process(project_root: Path):
    spec = CommandSpec(argv=_py("-c", "import os; print(os.environ.get('ANTHROPIC_API_KEY', 'MISSING'))"))
    env = dict(os.environ)
    env["ANTHROPIC_API_KEY"] = "sk-should-not-reach-child"
    result = execute_command_spec(spec, project_root, timeout_seconds=10, env=env)
    assert "MISSING" in result.stdout
    assert "sk-should-not-reach-child" not in result.stdout


# ---------------------------------------------------------------------------
# interruption
# ---------------------------------------------------------------------------


def test_keyboard_interrupt_kills_child_and_reraises(project_root: Path):
    class _InterruptingProcess:
        def __init__(self):
            self.killed = False
            self._calls = 0
            self.returncode = -9

        def communicate(self, timeout=None):
            self._calls += 1
            if self._calls == 1:
                raise KeyboardInterrupt
            return "", ""

        def kill(self):
            self.killed = True

    fake = _InterruptingProcess()
    spec = CommandSpec(argv=_py("-c", "pass"))

    with pytest.raises(KeyboardInterrupt):
        execute_command_spec(spec, project_root, popen=lambda *a, **k: fake)

    assert fake.killed is True
