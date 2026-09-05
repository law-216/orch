"""End-to-end `run_project_command` execution through the real executor --
see `orch.executor._execute_command_step`'s `RUN_PROJECT_COMMAND` branch.
No shell is ever involved; the underlying launcher
(`orch.command_execution.execute_command_spec`) is the SAME one every other
command-bearing action type already uses and is already exhaustively
tested in `tests/test_command_execution.py` -- these tests cover only what
is NEW: validation-gated start eligibility, real successful execution, and
re-validation-triggered refusal.
"""

from __future__ import annotations

from pathlib import Path

from orch.executor import start_run
from orch.project_registry import ProjectRegistry
from orch.run_model import RunStatus

from tests.test_executor import PYTHON, _persist_plan, project_root, registry  # noqa: F401


def _project_command_plan_dict(argv: tuple[str, ...], *, cwd: str = ".") -> dict:
    return {
        "summary": "Verify the project runs.",
        "steps": [
            {
                "step_id": "s1", "title": "Run project command", "description": "d",
                "proposed_action_type": "run_project_command", "target_paths": [],
                "command_spec": {"argv": list(argv), "cwd": cwd, "purpose": "Smoke-check the module."},
                "rationale": "", "depends_on": [],
            }
        ],
    }


def test_valid_module_invocation_succeeds(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _project_command_plan_dict((PYTHON, "-m", "converter"), cwd="src"))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True
    assert outcome.run.status == RunStatus.SUCCEEDED
    command_result = outcome.run.steps[0].command_result
    assert command_result is not None
    assert command_result.return_code == 0
    assert list(command_result.argv) == [PYTHON, "-m", "converter"]


def test_disallowed_executable_cannot_start(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _project_command_plan_dict(("git", "push")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert outcome.run is None


def test_outside_project_script_cannot_start(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _project_command_plan_dict((PYTHON, "../../outside.py")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert outcome.run is None


def test_nonexistent_module_requires_approval_and_cannot_start_automatically(project_root: Path, registry: ProjectRegistry):
    """A module that doesn't resolve in the project is HUMAN_APPROVAL_REQUIRED,
    not DENIED -- `orch start` never runs a step pending human approval
    without the separate approve step, so `start_run` pauses rather than
    starting outright.
    """
    persisted = _persist_plan(project_root, registry, _project_command_plan_dict((PYTHON, "-m", "os")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True  # a RunRecord IS created, paused for approval
    assert outcome.run.status == RunStatus.WAITING_FOR_APPROVAL
