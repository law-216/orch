"""Tests for `orch.providers.codex_cli_compat` and its wiring into
`CodexAnalyzer`/`OpenAIManagerProvider`.

Context: codex-cli 0.151.0 -> 0.152.1 silently dropped `-a/
--ask-for-approval` from `codex exec --help` -- Orch's manager and worker
adapters kept passing it, so the first real live-orchestration session
(`060c1af6b84e4c5eafe65a39ce2a13dd`) failed before iteration 1 with `codex
exec` exiting on an unrecognized-argument parser error, before any model
invocation. These tests cover: (6) neither adapter's command line contains
a forbidden/stale flag and both still contain every required flag; (7) the
capability preflight fails closed on a missing required flag/capability
(no model invocation), proceeds on a supported capability set, never
emits `--ask-for-approval`, and applies identically to the manager and the
worker/fallback adapter. No network/model calls anywhere in this file.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orch.project_profile import build_project_profile
from orch.project_snapshot import build_project_snapshot
from orch.providers.base import AnalysisRequest, ProviderStatus
from orch.providers.codex import CodexAnalyzer
from orch.providers.codex_cli_compat import (
    REQUIRED_EXEC_FLAGS,
    REQUIRED_SANDBOX_VALUE,
    CliCapabilityResult,
    check_codex_exec_capabilities,
)
from orch.providers.manager_base import ManagerGoalRequest
from orch.providers.openai_manager import OpenAIManagerProvider

# ---------------------------------------------------------------------------
# Shared fixtures / fakes
# ---------------------------------------------------------------------------

FULL_HELP_TEXT = (
    "Run Codex non-interactively\n\n"
    "Usage: codex exec [OPTIONS] [PROMPT]\n\n"
    "Options:\n"
    "  --json                    Print events to stdout as JSONL\n"
    "  -s, --sandbox <SANDBOX_MODE>  [possible values: read-only, workspace-write, danger-full-access]\n"
    "      --approve-for-me      Route approval requests through automatic review\n"
    "      --dangerously-bypass-approvals-and-sandbox  EXTREMELY DANGEROUS\n"
    "  --skip-git-repo-check     Allow running Codex outside a Git repository\n"
    "  --ephemeral               Run without persisting session files to disk\n"
    "  --ignore-user-config      Do not load $CODEX_HOME/config.toml\n"
    "  --ignore-rules            Do not load user or project execpolicy .rules files\n"
    "  -o, --output-last-message <FILE>  Specifies file where the last message is written\n"
)


def _help_completed(stdout: str = FULL_HELP_TEXT, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


_SAFE_DOCTOR_REPORT = {
    "checks": {
        "auth.credentials": {"details": {"stored auth mode": "chatgpt", "stored API key": False}},
        "config.load": {"details": {"model provider": "openai"}},
    }
}


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "src" / "converter.py").write_text("def f(v):\n    return v\n", encoding="utf-8")
    return root


def _profile(root: Path):
    return build_project_profile(
        project_name="myproject", project_root=str(root), purpose="x", project_type="library",
        languages=("Python",), frameworks=(), source_directories=("src",), test_directories=("tests",),
        entry_points=(), test_commands=("pytest",), build_commands=(), run_commands=(),
        important_files=(), architectural_notes=(), existing_instructions=(), human_answers=(),
        analysis_uncertainties=(), analysis_warnings=(), snapshot_warnings=(), analyzer_name="claude",
    )


def _no_app_server_popen(*args, **kwargs):
    raise FileNotFoundError("app-server not mocked in this test")


class _FakeRunner:
    """Routes `codex doctor`, `codex exec --help` (capability check), and
    real `codex exec` calls to independently-controllable canned
    responses. Shared by both the `CodexAnalyzer` and
    `OpenAIManagerProvider` tests below since both adapters must apply the
    IDENTICAL capability preflight (see item D: "manager and fallback
    worker use the SAME safe transport assumptions").
    """

    def __init__(
        self,
        *,
        doctor_result: subprocess.CompletedProcess[str] | None = None,
        help_result: subprocess.CompletedProcess[str] | None = None,
        exec_result: subprocess.CompletedProcess[str] | None = None,
        final_message: str | None = None,
    ) -> None:
        self.doctor_result = doctor_result if doctor_result is not None else subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps(_SAFE_DOCTOR_REPORT), stderr=""
        )
        self.help_result = help_result if help_result is not None else _help_completed()
        self.exec_result = exec_result if exec_result is not None else subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        self.final_message = final_message
        self.calls: list[list[str]] = []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if command[1] == "doctor":
            return self.doctor_result
        if command[1] == "exec" and "--help" in command:
            return self.help_result
        if command[1] == "exec":
            if self.final_message is not None:
                idx = command.index("--output-last-message")
                Path(command[idx + 1]).write_text(self.final_message, encoding="utf-8")
            return self.exec_result
        raise AssertionError(f"Unexpected command: {command}")

    @property
    def real_exec_calls(self) -> list[list[str]]:
        return [c for c in self.calls if c[1] == "exec" and "--help" not in c]


def _codex_analyzer(runner: _FakeRunner, **overrides) -> CodexAnalyzer:
    kwargs = dict(which=lambda name: "C:/fake/codex.exe", runner=runner, allow_paid_fallback=True, popen_factory=_no_app_server_popen)
    kwargs.update(overrides)
    return CodexAnalyzer(**kwargs)


def _manager_provider(runner: _FakeRunner, **overrides) -> OpenAIManagerProvider:
    kwargs = dict(which=lambda name: "C:/fake/codex.exe", runner=runner, allow_paid_fallback=True, popen_factory=_no_app_server_popen)
    kwargs.update(overrides)
    return OpenAIManagerProvider(**kwargs)


# ---------------------------------------------------------------------------
# Unit tests: check_codex_exec_capabilities itself
# ---------------------------------------------------------------------------


def test_proceeds_when_every_required_flag_and_sandbox_value_present():
    result = check_codex_exec_capabilities(executable="codex", runner=lambda *a, **k: _help_completed())
    assert result.proceed is True


def test_all_required_flags_are_present_in_the_canned_help_text_used_by_tests():
    """Sanity check on the fixture itself, not just the function under
    test: every flag this module requires really is present in
    `FULL_HELP_TEXT`, so `test_proceeds_when_every_required_flag_and_sandbox_value_present`
    is not accidentally vacuous.
    """
    for flag in REQUIRED_EXEC_FLAGS:
        assert flag in FULL_HELP_TEXT
    assert REQUIRED_SANDBOX_VALUE in FULL_HELP_TEXT


@pytest.mark.parametrize("missing_flag", list(REQUIRED_EXEC_FLAGS))
def test_fails_closed_when_a_required_flag_is_missing(missing_flag: str):
    help_text = FULL_HELP_TEXT.replace(missing_flag, "")
    result = check_codex_exec_capabilities(executable="codex", runner=lambda *a, **k: _help_completed(help_text))
    assert result.proceed is False
    assert result.status == ProviderStatus.UNAVAILABLE
    assert missing_flag in result.message


def test_fails_closed_when_read_only_sandbox_value_is_missing():
    help_text = FULL_HELP_TEXT.replace("read-only", "")
    result = check_codex_exec_capabilities(executable="codex", runner=lambda *a, **k: _help_completed(help_text))
    assert result.proceed is False
    assert "read-only" in result.message


def test_fails_closed_on_nonzero_help_exit():
    result = check_codex_exec_capabilities(
        executable="codex", runner=lambda *a, **k: _help_completed("error", returncode=2)
    )
    assert result.proceed is False
    assert result.status == ProviderStatus.UNAVAILABLE


def test_fails_closed_when_executable_cannot_be_launched():
    def _raise(*a, **k):
        raise FileNotFoundError("no such file")

    result = check_codex_exec_capabilities(executable="codex", runner=_raise)
    assert result.proceed is False
    assert result.status == ProviderStatus.UNAVAILABLE


def test_fails_closed_on_timeout():
    def _raise(*a, **k):
        raise subprocess.TimeoutExpired(cmd="codex", timeout=15.0)

    result = check_codex_exec_capabilities(executable="codex", runner=_raise)
    assert result.proceed is False


def test_missing_ask_for_approval_alone_does_not_block():
    """The exact real-world 0.152.1 shape: `--ask-for-approval` is simply
    absent from `codex exec --help`. Since it is not in
    `REQUIRED_EXEC_FLAGS`, this alone must never fail the check.
    """
    assert "--ask-for-approval" not in FULL_HELP_TEXT
    result = check_codex_exec_capabilities(executable="codex", runner=lambda *a, **k: _help_completed())
    assert result.proceed is True


# ---------------------------------------------------------------------------
# 6. Command-builder tests: neither adapter emits a forbidden/stale flag,
# both still emit every required flag.
# ---------------------------------------------------------------------------

_FORBIDDEN_FLAGS = ("--ask-for-approval", "--dangerously-bypass-approvals-and-sandbox", "--approve-for-me")


def test_codex_analyzer_command_never_contains_forbidden_flags(project_root: Path):
    runner = _FakeRunner(final_message=json.dumps({
        "purpose": "x", "project_type": "library", "languages": [], "frameworks": [],
        "source_directories": [], "test_directories": [], "entry_points": [], "test_commands": [],
        "build_commands": [], "run_commands": [], "important_files": [], "architectural_notes": [],
        "existing_instructions": [], "uncertainties": [], "questions": [], "confidence": "medium", "warnings": [],
    }))
    analyzer = _codex_analyzer(runner)
    snapshot = build_project_snapshot(project_root)
    analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    exec_command = runner.real_exec_calls[0]
    for forbidden in _FORBIDDEN_FLAGS:
        assert forbidden not in exec_command
    for required in ("--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--ephemeral", "--output-last-message"):
        assert required in exec_command
    assert "--sandbox" in exec_command
    assert exec_command[exec_command.index("--sandbox") + 1] == "read-only"


def test_openai_manager_command_never_contains_forbidden_flags(project_root: Path):
    runner = _FakeRunner(final_message=json.dumps({
        "decision_type": "delegate_task", "summary": "s", "task_id": "t1", "objective": "obj",
        "instructions": "do it", "expected_outcome": "", "verification_expectations": [],
        "relevant_constraints": [], "questions": [], "reason": "",
    }))
    provider = _manager_provider(runner)
    request = ManagerGoalRequest(goal="Add tests", project=_profile(project_root), snapshot=build_project_snapshot(project_root))
    provider.analyze_goal(request)

    exec_command = runner.real_exec_calls[0]
    for forbidden in _FORBIDDEN_FLAGS:
        assert forbidden not in exec_command
    for required in ("--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--ephemeral", "--output-last-message"):
        assert required in exec_command
    assert "--sandbox" in exec_command
    assert exec_command[exec_command.index("--sandbox") + 1] == "read-only"


# ---------------------------------------------------------------------------
# 7. Compatibility-failure tests (fakes only) -- A, B, C, D
# ---------------------------------------------------------------------------


def test_a_codex_analyzer_missing_capability_blocks_before_any_model_invocation(project_root: Path):
    broken_help = FULL_HELP_TEXT.replace("--ephemeral", "")
    runner = _FakeRunner(help_result=_help_completed(broken_help))
    analyzer = _codex_analyzer(runner)
    snapshot = build_project_snapshot(project_root)

    response = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert response.status == ProviderStatus.UNAVAILABLE
    assert runner.real_exec_calls == []  # no model invocation ever attempted
    assert "--ephemeral" in response.message


def test_a_openai_manager_missing_capability_blocks_before_any_model_invocation(project_root: Path):
    broken_help = FULL_HELP_TEXT.replace("--ephemeral", "")
    runner = _FakeRunner(help_result=_help_completed(broken_help))
    provider = _manager_provider(runner)
    request = ManagerGoalRequest(goal="Add tests", project=_profile(project_root), snapshot=build_project_snapshot(project_root))

    response = provider.analyze_goal(request)

    assert response.status == ProviderStatus.UNAVAILABLE
    assert runner.real_exec_calls == []
    assert "--ephemeral" in response.message


def test_b_supported_capability_set_lets_codex_analyzer_invocation_proceed(project_root: Path):
    runner = _FakeRunner(final_message=json.dumps({
        "purpose": "x", "project_type": "library", "languages": [], "frameworks": [],
        "source_directories": [], "test_directories": [], "entry_points": [], "test_commands": [],
        "build_commands": [], "run_commands": [], "important_files": [], "architectural_notes": [],
        "existing_instructions": [], "uncertainties": [], "questions": [], "confidence": "medium", "warnings": [],
    }))
    analyzer = _codex_analyzer(runner)
    snapshot = build_project_snapshot(project_root)

    response = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert response.status == ProviderStatus.SUCCESS
    assert len(runner.real_exec_calls) == 1


def test_c_ask_for_approval_is_never_emitted_by_either_adapter_even_on_failure(project_root: Path):
    """Even in the FAILURE path (capability check fails, or exec itself
    fails), neither adapter should ever have emitted `--ask-for-approval`
    -- there is no code path left that adds it.
    """
    broken_help = FULL_HELP_TEXT.replace("--ephemeral", "")
    runner = _FakeRunner(help_result=_help_completed(broken_help))
    analyzer = _codex_analyzer(runner)
    provider = _manager_provider(runner)
    snapshot = build_project_snapshot(project_root)

    analyzer.analyze(AnalysisRequest(snapshot=snapshot))
    provider.analyze_goal(ManagerGoalRequest(goal="g", project=_profile(project_root), snapshot=snapshot))

    for call in runner.calls:
        assert "--ask-for-approval" not in call


# ---------------------------------------------------------------------------
# 9. Billing-safety non-regression: the NEW capability preflight must never
# run BEFORE the existing billing/auth safety gate -- it only narrows an
# ALREADY-permitted call further, never widens one that billing safety
# would otherwise refuse.
# ---------------------------------------------------------------------------


def test_billing_gate_still_blocks_before_capability_check_runs_for_codex_analyzer(project_root: Path):
    runner = _FakeRunner()
    analyzer = CodexAnalyzer(which=lambda name: "C:/fake/codex.exe", runner=runner, popen_factory=_no_app_server_popen)
    snapshot = build_project_snapshot(project_root)

    response = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert len(runner.calls) == 1
    assert runner.calls[0][1] == "doctor"


def test_billing_gate_still_blocks_before_capability_check_runs_for_openai_manager(project_root: Path):
    runner = _FakeRunner()
    provider = OpenAIManagerProvider(which=lambda name: "C:/fake/codex.exe", runner=runner, popen_factory=_no_app_server_popen)
    request = ManagerGoalRequest(goal="g", project=_profile(project_root), snapshot=build_project_snapshot(project_root))

    response = provider.analyze_goal(request)

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert len(runner.calls) == 1
    assert runner.calls[0][1] == "doctor"


def test_d_manager_and_worker_apply_the_identical_capability_gate(project_root: Path):
    """The manager (`OpenAIManagerProvider`) and the worker/fallback
    (`CodexAnalyzer`) adapters must reach the SAME conclusion from the
    SAME broken `codex exec --help` output -- proving there is exactly one
    shared safety assumption, not two adapters that could silently drift
    apart.
    """
    broken_help = FULL_HELP_TEXT.replace("--sandbox", "").replace("read-only", "")
    codex_runner = _FakeRunner(help_result=_help_completed(broken_help))
    manager_runner = _FakeRunner(help_result=_help_completed(broken_help))
    analyzer = _codex_analyzer(codex_runner)
    provider = _manager_provider(manager_runner)
    snapshot = build_project_snapshot(project_root)

    worker_response = analyzer.analyze(AnalysisRequest(snapshot=snapshot))
    manager_response = provider.analyze_goal(
        ManagerGoalRequest(goal="g", project=_profile(project_root), snapshot=snapshot)
    )

    assert worker_response.status == manager_response.status == ProviderStatus.UNAVAILABLE
    assert codex_runner.real_exec_calls == []
    assert manager_runner.real_exec_calls == []
