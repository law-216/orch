from __future__ import annotations

from pathlib import Path

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.executor import start_run
from orch.providers.base import PlanResponse, ProviderStatus
from orch.run_model import FileApplicationStatus, RollbackStatus, RunStatus, StepStatus
from orch.state import save_plan

from tests.test_executor import (
    PYTHON,
    _initialize,
    _ScriptedChangeGenerator,
    _ScriptedPlanAnalyzer,
    _success,
    project_root,  # noqa: F401 -- reused pytest fixture
    registry,  # noqa: F401 -- reused pytest fixture
)


def _create_directory_step(step_id: str, target: str, *, depends_on: list[str] | None = None) -> dict:
    return {
        "step_id": step_id, "title": "Create directory", "description": "d",
        "proposed_action_type": "create_directory", "target_paths": [target],
        "command_spec": None, "rationale": "", "depends_on": depends_on or [],
    }


def _create_file_step(step_id: str, target: str, *, depends_on: list[str] | None = None) -> dict:
    return {
        "step_id": step_id, "title": "Create file", "description": "d",
        "proposed_action_type": "create_file", "target_paths": [target],
        "command_spec": None, "rationale": "", "depends_on": depends_on or [],
    }


def _run_tests_step(step_id: str, argv: tuple[str, ...], *, depends_on: list[str] | None = None) -> dict:
    return {
        "step_id": step_id, "title": "Run tests", "description": "d",
        "proposed_action_type": "run_tests", "target_paths": [],
        "command_spec": {"argv": list(argv), "cwd": ".", "purpose": "verify"},
        "rationale": "", "depends_on": depends_on or [],
    }


def _persist_plan(project_root: Path, registry, plan_dict: dict):
    from orch.plan_model import parse_project_plan
    from orch.project_planning import finalize_plan, prepare_planning_session, run_planning_with_fallback

    _initialize(project_root, registry)
    session = prepare_planning_session(project_root, "Create the project's directory structure")
    plan = parse_project_plan(plan_dict, goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer([PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")])
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    save_plan(session.loaded_project.orch_dir, persisted)
    return persisted


# ---------------------------------------------------------------------------
# create_directory: basic success, no AI call needed.
# ---------------------------------------------------------------------------


def test_create_directory_step_succeeds_deterministically(project_root: Path, registry):
    plan_dict = {
        "summary": "Create nested directories.",
        "steps": [_create_directory_step("s1", "src/taskflow/core")],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is True
    assert outcome.run.status == RunStatus.SUCCEEDED
    assert outcome.run.steps[0].status == StepStatus.SUCCEEDED
    assert (project_root / "src" / "taskflow" / "core").is_dir()

    # Exact per-component record list is covered by
    # test_directory_application.py; here just assert everything applied.
    records = outcome.run.steps[0].directory_changes
    assert "src/taskflow/core" in [r.relative_path for r in records]
    assert all(r.application_status == FileApplicationStatus.APPLIED for r in records)


def test_create_directory_is_idempotent_for_an_existing_directory(project_root: Path, registry):
    plan_dict = {"summary": "s", "steps": [_create_directory_step("s1", "src")]}  # "src" already exists in the fixture
    persisted = _persist_plan(project_root, registry, plan_dict)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.run.status == RunStatus.SUCCEEDED
    record = outcome.run.steps[0].directory_changes[0]
    assert record.existed_before is True


# ---------------------------------------------------------------------------
# Whole-run rollback ordering: a file created inside a new directory is
# rolled back BEFORE the directory itself, so the directory ends up empty
# and can be removed too -- mirrors the crash-recovery ordering tests, but
# for a NORMAL (in-process) failure/rollback.
# ---------------------------------------------------------------------------


def test_failure_after_file_created_in_new_directory_rolls_back_both(project_root: Path, registry):
    plan_dict = {
        "summary": "Create a directory, a file inside it, then fail.",
        "steps": [
            _create_directory_step("s1", "src/taskflow"),
            _create_file_step("s2", "src/taskflow/model.py", depends_on=["s1"]),
            _run_tests_step("s3", (PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"), depends_on=["s2"]),
        ],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.CREATE, relative_path="src/taskflow/model.py", new_content="class Model: pass\n"),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.run.status == RunStatus.FAILED
    # The file created inside the directory is gone...
    assert not (project_root / "src" / "taskflow" / "model.py").exists()
    # ...and the now-empty directory this run created is ALSO gone.
    assert not (project_root / "src" / "taskflow").exists()
    # "src" itself (pre-existing, never Orch's own) is untouched.
    assert (project_root / "src").is_dir()

    dir_record = outcome.run.steps[0].directory_changes[0]
    assert dir_record.rollback_status == RollbackStatus.COMPLETED
    file_record = outcome.run.steps[1].file_changes[0]
    assert file_record.rollback_status == RollbackStatus.COMPLETED
