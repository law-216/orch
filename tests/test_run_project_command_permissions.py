"""Permission classification for `run_project_command` -- see
`orch.plan_permissions._classify_run_project_command_step` and this
milestone's "RUN_PROJECT_COMMAND PERMISSION POLICY".
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from orch.command_spec import CommandSpec
from orch.permissions import ActionType, PermissionEngine, PermissionOutcome
from orch.plan_model import PlanStep
from orch.plan_permissions import classify_plan_step

PYTHON = sys.executable


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "taskflow").mkdir(parents=True)
    (root / "taskflow" / "__init__.py").write_text("", encoding="utf-8")
    return root


def _step(command_spec: CommandSpec) -> PlanStep:
    return PlanStep(
        step_id="s1", title="Run project command", description="d",
        proposed_action_type=ActionType.RUN_PROJECT_COMMAND, target_paths=(), command_spec=command_spec,
    )


def test_valid_module_invocation_is_automatic(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "-m", "taskflow", "--help")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_disallowed_executable_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=("git", "push")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_shell_wrapper_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=("powershell", "-Command", "Write-Output hi")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_cmd_exe_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=("cmd", "/c", "echo hi")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_bash_c_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=("bash", "-c", "echo hi")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_outside_project_script_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "../outside.py")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_module_not_in_project_is_human_approval_required(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "-m", "os")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_unapproved_executable_is_human_approval_required(project_root: Path):
    step = _step(CommandSpec(argv=("node", "server.js")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_valid_command_still_subject_to_generic_escalation(project_root: Path, monkeypatch):
    """A validated, safe run_project_command is still subject to
    `PermissionEngine`'s generic bulk/remote/cost/production checks -- this
    milestone's validation only replaces the DEFAULT-POLICY fallthrough,
    never the engine's other escalation logic. Verified here by denying
    the action type outright via `always_deny`, proving the pre-check
    doesn't bypass it.
    """
    step = _step(CommandSpec(argv=(PYTHON, "-m", "taskflow")))
    engine = PermissionEngine(project_root, always_deny=frozenset({ActionType.RUN_PROJECT_COMMAND}))
    decision = classify_plan_step(step, engine)
    assert decision.outcome == PermissionOutcome.DENIED
