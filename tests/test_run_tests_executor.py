"""End-to-end `run_tests` execution through the real executor -- see
`orch.executor._execute_command_step`'s `RUN_TESTS` branch, and this
milestone's "RUN_TESTS COMMAND FIDELITY": Orch can safely execute the
CURRENT trusted Python interpreter's own `pytest` module, without
depending on a standalone `pytest` executable on PATH.
"""

from __future__ import annotations

from pathlib import Path

from orch.executor import start_run
from orch.project_registry import ProjectRegistry
from orch.run_model import RunStatus

from tests.test_executor import PYTHON, _persist_plan, project_root, registry  # noqa: F401


def _run_tests_plan_dict(argv: tuple[str, ...], *, cwd: str = ".") -> dict:
    return {
        "summary": "Run the test suite.",
        "steps": [
            {
                "step_id": "s1", "title": "Run tests", "description": "d",
                "proposed_action_type": "run_tests", "target_paths": [],
                "command_spec": {"argv": list(argv), "cwd": cwd, "purpose": "Run the complete pytest suite."},
                "rationale": "", "depends_on": [],
            }
        ],
    }


def test_trusted_interpreter_pytest_invocation_actually_runs_and_succeeds(project_root: Path, registry: ProjectRegistry):
    """The exact real-world case this milestone fixes: `python -m pytest`
    (not a bare `pytest` executable) executes successfully and reports a
    real, observed zero exit code.
    """
    persisted = _persist_plan(project_root, registry, _run_tests_plan_dict((PYTHON, "-m", "pytest", "--version")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True
    assert outcome.run.status == RunStatus.SUCCEEDED
    command_result = outcome.run.steps[0].command_result
    assert command_result is not None
    assert command_result.return_code == 0
    assert list(command_result.argv) == [PYTHON, "-m", "pytest", "--version"]


def test_bare_pytest_executable_cannot_start_automatically(project_root: Path, registry: ProjectRegistry):
    """A bare `pytest` (relying on a standalone executable on PATH rather
    than the trusted interpreter) is HUMAN_APPROVAL_REQUIRED, not
    AUTOMATIC -- `start_run` pauses rather than executing it outright.
    """
    persisted = _persist_plan(project_root, registry, _run_tests_plan_dict(("pytest", "-q")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True  # a RunRecord IS created, paused for approval
    assert outcome.run.status == RunStatus.WAITING_FOR_APPROVAL


def test_python_dash_c_cannot_start_automatically(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _run_tests_plan_dict((PYTHON, "-c", "pass")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True
    assert outcome.run.status == RunStatus.WAITING_FOR_APPROVAL


def test_disallowed_executable_cannot_start(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _run_tests_plan_dict(("git", "push")))

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert outcome.run is None
