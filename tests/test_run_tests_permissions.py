"""Permission classification for `run_tests` -- see
`orch.plan_permissions._classify_run_tests_step` and this milestone's
"RUN_TESTS COMMAND FIDELITY".

Before this milestone, `run_tests` had NO argv validation at all and fell
straight through to `DEFAULT_ACTION_POLICY`'s blanket `AUTOMATIC` --
regardless of what command a worker proposed. This is the regression
coverage for the fix: a `run_tests` step is now validated exactly like
`run_project_command` (see `test_run_project_command_permissions.py`),
narrowed to the trusted interpreter's own `pytest`/`unittest` module.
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
    root.mkdir()
    return root


def _step(command_spec: CommandSpec | None) -> PlanStep:
    return PlanStep(
        step_id="s1", title="Run tests", description="d",
        proposed_action_type=ActionType.RUN_TESTS, target_paths=(), command_spec=command_spec,
    )


def test_trusted_interpreter_pytest_invocation_is_automatic(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "-m", "pytest", "-q")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_trusted_interpreter_unittest_invocation_is_automatic(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "-m", "unittest")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_bare_pytest_executable_is_human_approval_required(project_root: Path):
    """Never depends on a standalone `pytest` executable on PATH -- this
    is the exact regression that let a live Final Verification stage down:
    an unvalidated `run_tests` argv previously sailed through as AUTOMATIC.
    """
    step = _step(CommandSpec(argv=("pytest", "-q")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_python_dash_c_is_human_approval_required(project_root: Path):
    """`python -c` remains outside automatic execution under `run_tests`
    too -- see this milestone's "PYTHON -C REJECTION IS CORRECT".
    """
    step = _step(CommandSpec(argv=(PYTHON, "-c", "pass")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_disallowed_executable_git_is_denied(project_root: Path):
    step = _step(CommandSpec(argv=("git", "push")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_disallowed_module_is_human_approval_required(project_root: Path):
    step = _step(CommandSpec(argv=(PYTHON, "-m", "http.server")))
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_missing_command_spec_is_denied(project_root: Path):
    """No current schema version can actually produce this (v2/v3 both
    require a `command_spec` for a `run_tests` step), but the classifier
    fails closed rather than assume -- mirrors
    `_classify_run_project_command_step`'s identical defensive branch.
    """
    step = _step(None)
    decision = classify_plan_step(step, PermissionEngine(project_root))
    assert decision.outcome == PermissionOutcome.DENIED


def test_valid_command_still_subject_to_generic_escalation(project_root: Path):
    """A validated, safe run_tests command is still subject to
    `PermissionEngine`'s generic escalation logic -- the validation
    pre-check only replaces the DEFAULT-POLICY fallthrough, never bypasses
    the engine entirely.
    """
    step = _step(CommandSpec(argv=(PYTHON, "-m", "pytest")))
    engine = PermissionEngine(project_root, always_deny=frozenset({ActionType.RUN_TESTS}))
    decision = classify_plan_step(step, engine)
    assert decision.outcome == PermissionOutcome.DENIED
