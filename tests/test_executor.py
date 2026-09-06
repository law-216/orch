from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

import pytest

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.errors import RunNotEligibleError
from orch.permissions import ActionType, PermissionEngine
from orch.plan_model import parse_project_plan, parse_project_plan_v1
from orch.project_finalize import finalize_project_initialization
from orch.project_planning import finalize_plan, prepare_planning_session, run_planning_with_fallback
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    PlanRequest,
    PlanResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
    ReconciliationRequest,
)
from orch.providers.change_generation import ChangeGenerationRequest, ChangeGenerationResponse
from orch.run_loader import load_run
from orch.run_model import RollbackStatus, RunStatus, StepStatus

import orch.executor as executor_mod
from orch.executor import StartRefusalCode, start_run

PYTHON = sys.executable


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "converter.py").write_text(
        "def fahrenheit_to_celsius(v):\n    return (v - 32) * 5 / 9\n", encoding="utf-8"
    )
    (root / "tests" / "test_converter.py").write_text(
        "def test_placeholder():\n    assert True\n", encoding="utf-8"
    )
    return root


def _initialize(project_root: Path, registry: ProjectRegistry) -> None:
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A temperature converter library.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=("tests",),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    finalize_project_initialization(project_root, profile, registry=registry)


class _ScriptedPlanAnalyzer(ProjectAnalyzer):
    name = "claude"

    def __init__(self, responses: list[PlanResponse]) -> None:
        self._responses = list(responses)

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError

    def plan(self, request: PlanRequest) -> PlanResponse:
        return self._responses.pop(0)


class _ScriptedChangeGenerator:
    """Duck-typed change generator (see `orch.providers.change_generation`) --
    never invokes a real Claude/Codex process.
    """

    name = "fake"

    def __init__(self, responses: list[ChangeGenerationResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[ChangeGenerationRequest] = []

    def generate_change_set(self, request: ChangeGenerationRequest) -> ChangeGenerationResponse:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("change generator called more times than scripted")
        return self._responses.pop(0)


def _success(change_set: ChangeSet) -> ChangeGenerationResponse:
    return ChangeGenerationResponse(status=ProviderStatus.SUCCESS, provider_name="fake", change_set=change_set)


def _real_test_content() -> str:
    return "def test_real():\n    assert fahrenheit_to_celsius(32) == 0\n"


def _plan_dict(
    *,
    command_argv: tuple[str, ...],
    cwd: str = ".",
    extra_steps: list | None = None,
    questions: list[str] | None = None,
    question_classification: str = "human_decision_required",
) -> dict:
    steps = [
        {
            "step_id": "s1",
            "title": "Read converter source",
            "description": "Read src/converter.py.",
            "proposed_action_type": "read_file",
            "target_paths": ["src/converter.py"],
            "command_spec": None,
            "rationale": "",
            "depends_on": [],
        },
        {
            "step_id": "s2",
            "title": "Update tests",
            "description": "Replace the placeholder test.",
            "proposed_action_type": "edit_file",
            "target_paths": ["tests/test_converter.py"],
            "command_spec": None,
            "rationale": "",
            "depends_on": ["s1"],
        },
        {
            "step_id": "s3",
            "title": "Run pytest",
            "description": "Run the test suite.",
            "proposed_action_type": "run_tests",
            "target_paths": [],
            "command_spec": {"argv": list(command_argv), "cwd": cwd, "purpose": "Verify."},
            "rationale": "",
            "depends_on": ["s2"],
        },
    ]
    if extra_steps:
        steps.extend(extra_steps)
    plan: dict = {"summary": "Replace placeholder tests.", "steps": steps}
    if questions:
        plan["structured_questions"] = [
            {"question_id": f"q{i}", "text": text, "classification": question_classification}
            for i, text in enumerate(questions)
        ]
    return plan


def _persist_plan(project_root: Path, registry: ProjectRegistry, plan_dict: dict, *, use_v1: bool = False):
    _initialize(project_root, registry)
    return _persist_additional_plan(project_root, plan_dict, use_v1=use_v1)


def _persist_additional_plan(project_root: Path, plan_dict: dict, *, use_v1: bool = False):
    """Plan and persist another plan against an ALREADY-initialized project
    (no `_initialize` call) -- e.g. planning a second time after a first
    `start_run` has already completed and changed project files.
    """
    session = prepare_planning_session(project_root, "Replace the placeholder tests with real converter tests")
    parser = parse_project_plan_v1 if use_v1 else parse_project_plan
    plan = parser(plan_dict, goal=session.goal)
    analyzer = _ScriptedPlanAnalyzer([PlanResponse(status=ProviderStatus.SUCCESS, provider_name="claude", plan=plan, message="ok")])
    routed = run_planning_with_fallback(session, analyzers=[analyzer])
    _, persisted = finalize_plan(session, routed)
    from orch.state import save_plan

    save_plan(session.loaded_project.orch_dir, persisted)
    return persisted


# ---------------------------------------------------------------------------
# 28. Success integration test
# ---------------------------------------------------------------------------


def test_success_full_run_applies_change_and_runs_command(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(
        project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    )
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.started is True
    run = outcome.run
    assert run.status == RunStatus.SUCCEEDED
    assert [s.status for s in run.steps] == [StepStatus.SUCCEEDED] * 3

    test_file = project_root / "tests" / "test_converter.py"
    assert test_file.read_text() == _real_test_content()
    assert "test_placeholder" not in test_file.read_text()
    assert (project_root / "src" / "converter.py").read_text() == "def fahrenheit_to_celsius(v):\n    return (v - 32) * 5 / 9\n"

    # Only the planned file changed.
    changed_paths = {p.relative_path for step in run.steps for p in step.file_changes}
    assert changed_paths == {"tests/test_converter.py"}

    edit_step = next(s for s in run.steps if s.step_id == "s2")
    record = edit_step.file_changes[0]
    assert record.existed_before is True
    assert record.backup_location is not None
    assert record.after_hash is not None
    assert record.rollback_status == RollbackStatus.NOT_APPLICABLE

    command_step = next(s for s in run.steps if s.step_id == "s3")
    assert command_step.command_result is not None
    assert command_step.command_result.return_code == 0
    assert list(command_step.command_result.argv) == [PYTHON, "-m", "pytest", "--version"]

    # The RunRecord was actually persisted, not just returned in memory.
    from orch.project_loader import load_initialized_project

    loaded = load_initialized_project(project_root)
    reloaded = load_run(loaded.orch_dir, run.run_id)
    assert reloaded.status == RunStatus.SUCCEEDED


# ---------------------------------------------------------------------------
# 29. Failure + rollback integration test
# ---------------------------------------------------------------------------


def test_failure_rolls_back_edit_when_command_fails(project_root: Path, registry: ProjectRegistry):
    original_test_content = (project_root / "tests" / "test_converter.py").read_text()
    persisted = _persist_plan(
        project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"))
    )
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content

    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes[0].rollback_status == RollbackStatus.COMPLETED

    command_step = next(s for s in run.steps if s.step_id == "s3")
    assert command_step.status == StepStatus.RUNNING or command_step.status == StepStatus.FAILED
    assert command_step.command_result is not None
    # An unrecognized pytest CLI flag is a usage error (pytest's own exit
    # code 4), not a test failure (1) -- either way, non-zero is what
    # triggers this test's rollback-on-command-failure behavior.
    assert command_step.command_result.return_code != 0

    # Unrelated file untouched.
    assert (project_root / "src" / "converter.py").read_text() == "def fahrenheit_to_celsius(v):\n    return (v - 32) * 5 / 9\n"


# ---------------------------------------------------------------------------
# 30. Invalid ChangeSet test
# ---------------------------------------------------------------------------


def test_invalid_change_set_rejected_before_mutation(project_root: Path, registry: ProjectRegistry):
    original_src = (project_root / "src" / "converter.py").read_text()
    original_test = (project_root / "tests" / "test_converter.py").read_text()
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    # Provider proposes editing src/converter.py, but the PlanStep only allows tests/test_converter.py.
    bad_change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="src/converter.py", new_content="tampered"),),
    )
    generator = _ScriptedChangeGenerator([_success(bad_change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert "validation" in run.error_message.lower() or "not one of" in run.error_message.lower()

    assert (project_root / "src" / "converter.py").read_text() == original_src
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test

    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes == ()  # nothing was ever applied, so nothing to roll back


# ---------------------------------------------------------------------------
# 31. External change / TOCTOU test
# ---------------------------------------------------------------------------


def test_external_change_between_steps_stops_execution_without_applying_provider_output(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    original_read_step = executor_mod._execute_read_step
    external_file = project_root / "external_change.txt"

    def _read_step_with_external_change(root: Path, step) -> None:
        original_read_step(root, step)
        # Simulate an external editor/process modifying the project between
        # this run's read step and its next (mutating) step.
        external_file.write_text("modified by something else\n", encoding="utf-8")

    monkeypatch.setattr(executor_mod, "_execute_read_step", _read_step_with_external_change)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert "changed unexpectedly" in run.error_message.lower() or "fingerprint" in run.error_message.lower()

    # The provider was never even asked -- the fingerprint check happens first.
    assert generator.requests == []

    # The original test file was never touched by Orch.
    assert (project_root / "tests" / "test_converter.py").read_text() == "def test_placeholder():\n    assert True\n"

    # The external change itself must never be overwritten/reverted by Orch's rollback.
    assert external_file.read_text() == "modified by something else\n"


# ---------------------------------------------------------------------------
# Post-provider TOCTOU: project changes WHILE the provider is "thinking"
# ---------------------------------------------------------------------------


def test_project_change_during_provider_call_discards_the_returned_change_set(
    project_root: Path, registry: ProjectRegistry
):
    """The unsafe sequence this guards against: fingerprint MATCH -> call
    provider -> EXTERNAL EDIT HAPPENS WHILE THE PROVIDER IS RUNNING ->
    provider returns a perfectly valid ChangeSet -> Orch must detect the
    POST-provider drift and never apply that ChangeSet, regardless of how
    valid it looks.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    original_test_content = (project_root / "tests" / "test_converter.py").read_text()
    external_file = project_root / "external_change_during_call.txt"

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )

    class _GeneratorThatMutatesProjectMidCall:
        name = "fake"

        def __init__(self) -> None:
            self.called = False

        def generate_change_set(self, request):
            self.called = True
            # Simulate the project changing WHILE the (mocked) provider call
            # is in flight -- e.g. a human editing a file while Claude/Codex
            # is still "thinking".
            external_file.write_text("modified while provider was running\n", encoding="utf-8")
            return _success(change_set)

    generator = _GeneratorThatMutatesProjectMidCall()

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert generator.called is True  # the provider WAS called and DID return a valid ChangeSet
    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert "changed unexpectedly" in run.error_message.lower() or "fingerprint" in run.error_message.lower()

    # The returned ChangeSet must never have been applied.
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content
    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes == ()  # never even reached prepare/backup

    # The external change itself is never touched/reverted by Orch.
    assert external_file.read_text() == "modified while provider was running\n"


# ---------------------------------------------------------------------------
# Durable pre-mutation journal: backup + FileChangeRecord saved BEFORE write
# ---------------------------------------------------------------------------


def test_backup_and_run_record_are_durably_saved_before_the_file_write(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    original_test_content = (project_root / "tests" / "test_converter.py").read_text()

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    real_apply = executor_mod.apply_prepared_change_set
    checked: dict[str, bool] = {"done": False}

    def _spying_apply(root, cs, prepared_records, *, on_file_applied=None):
        # At this exact point, PREPARE has already happened; verify the
        # durable journal (backup file + RunRecord referencing it) already
        # exists on disk, and that the real project file is STILL
        # untouched -- i.e. this check runs strictly BEFORE any write.
        loaded = load_initialized_project(project_root)
        runs = list_runs(loaded.orch_dir)
        assert len(runs) == 1
        saved_step = next(s for s in runs[0].steps if s.step_id == "s2")
        assert len(saved_step.file_changes) == 1
        record = saved_step.file_changes[0]
        assert record.application_status.value == "prepared"
        assert record.backup_location is not None
        assert Path(record.backup_location).is_file()
        assert Path(record.backup_location).read_text() == original_test_content
        assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content
        checked["done"] = True
        return real_apply(root, cs, prepared_records, on_file_applied=on_file_applied)

    monkeypatch.setattr(executor_mod, "apply_prepared_change_set", _spying_apply)

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert checked["done"] is True
    assert outcome.run.status == RunStatus.SUCCEEDED
    assert (project_root / "tests" / "test_converter.py").read_text() == _real_test_content()


def test_partial_application_status_is_accurately_represented_end_to_end(
    project_root: Path, registry: ProjectRegistry
):
    (project_root / "tests" / "other_dir").mkdir()
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    plan_dict["steps"][1]["target_paths"] = ["tests/test_converter.py", "tests/other_dir"]
    persisted = _persist_plan(project_root, registry, plan_dict)

    change_set = ChangeSet(
        step_id="s2",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/other_dir", new_content="cannot write, it's a directory"),
        ),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert len(edit_step.file_changes) == 2
    first, second = edit_step.file_changes
    assert first.relative_path == "tests/test_converter.py"
    assert first.application_status.value == "applied"
    assert first.rollback_status.value == "completed"
    assert second.relative_path == "tests/other_dir"
    assert second.application_status.value == "failed"


# ---------------------------------------------------------------------------
# 32. Partial-apply rollback test
# ---------------------------------------------------------------------------


def test_partial_apply_failure_rolls_back_only_the_applied_file(project_root: Path, registry: ProjectRegistry):
    (project_root / "tests" / "other_dir").mkdir()  # will collide with a proposed "edit" of the same path
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    plan_dict["steps"][1]["target_paths"] = ["tests/test_converter.py", "tests/other_dir"]
    persisted = _persist_plan(project_root, registry, plan_dict)

    original_test_content = (project_root / "tests" / "test_converter.py").read_text()

    change_set = ChangeSet(
        step_id="s2",
        changes=(
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),
            FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/other_dir", new_content="cannot write, it's a directory"),
        ),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content
    assert (project_root / "tests" / "other_dir").is_dir()  # untouched, never became a file


# ---------------------------------------------------------------------------
# 33. Cancellation test
# ---------------------------------------------------------------------------


def test_keyboard_interrupt_during_command_step_rolls_back_and_cancels(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    original_test_content = (project_root / "tests" / "test_converter.py").read_text()

    def _raise_keyboard_interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(executor_mod, "execute_command_spec", _raise_keyboard_interrupt)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.CANCELLED
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content

    step_statuses = {s.step_id: s.status for s in run.steps}
    assert step_statuses["s1"] == StepStatus.SUCCEEDED
    assert step_statuses["s2"] == StepStatus.SUCCEEDED  # the file mutation itself completed
    assert step_statuses["s3"] == StepStatus.CANCELLED

    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes[0].rollback_status == RollbackStatus.COMPLETED


# ---------------------------------------------------------------------------
# Dependency-respecting execution order
# ---------------------------------------------------------------------------


def _spy_on_step_start_order(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the exact order steps actually START executing, independent
    of `RunRecord.steps`' own (always original-plan-order) tuple layout.
    """
    original_mark_step = executor_mod._mark_step
    order: list[str] = []

    def _spy(run, step_id, *, status=None, set_current=False, **fields):
        if status == StepStatus.RUNNING and set_current:
            order.append(step_id)
        return original_mark_step(run, step_id, status=status, set_current=set_current, **fields)

    monkeypatch.setattr(executor_mod, "_mark_step", _spy)
    return order


def test_forward_dependency_executes_dependency_first(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    """The plan JSON itself lists the mutating step BEFORE the read step it
    depends on -- the executor must still run the dependency first.
    """
    plan_dict = {
        "summary": "Out-of-order plan.",
        "steps": [
            {
                "step_id": "s_edit",
                "title": "Edit (depends on s_read)",
                "description": "Edit the test file.",
                "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s_read"],
            },
            {
                "step_id": "s_read",
                "title": "Read converter (appears later in the JSON, but must run FIRST)",
                "description": "Read src/converter.py.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
        ],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)
    order = _spy_on_step_start_order(monkeypatch)

    change_set = ChangeSet(
        step_id="s_edit",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.run.status == RunStatus.SUCCEEDED
    assert order == ["s_read", "s_edit"]


def test_dependency_cycle_cannot_start(project_root: Path, registry: ProjectRegistry):
    plan_dict = {
        "summary": "Cyclic plan.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Step 1",
                "description": "Depends on step 2.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s2"],
            },
            {
                "step_id": "s2",
                "title": "Step 2",
                "description": "Depends on step 1.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s1"],
            },
        ],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert outcome.run is None
    assert any(r.code == StartRefusalCode.DEPENDENCY_CYCLE for r in outcome.eligibility.refusals)

    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    loaded = load_initialized_project(project_root)
    assert list_runs(loaded.orch_dir) == ()


def test_dependent_step_never_runs_when_its_dependency_fails(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    """s_edit depends on s_read; s_read is made to fail (its target does
    not exist). The dependent (s_edit) -- scheduled strictly after s_read
    in execution order -- must never execute at all: no provider call, no
    mutation, and it must remain PENDING.
    """
    plan_dict = {
        "summary": "Dependency fails; dependent must not run.",
        "steps": [
            {
                "step_id": "s_read",
                "title": "Read a file that will not exist",
                "description": "Read something missing.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/does_not_exist.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            },
            {
                "step_id": "s_edit",
                "title": "Edit tests (depends on s_read)",
                "description": "Should never run.",
                "proposed_action_type": "edit_file",
                "target_paths": ["tests/test_converter.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": ["s_read"],
            },
        ],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)
    order = _spy_on_step_start_order(monkeypatch)
    generator = _ScriptedChangeGenerator([])  # would raise if ever called
    original_content = (project_root / "tests" / "test_converter.py").read_text()

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    assert order == ["s_read"]  # s_edit never even started

    step_statuses = {s.step_id: s.status for s in run.steps}
    assert step_statuses["s_read"] == StepStatus.FAILED
    assert step_statuses["s_edit"] == StepStatus.PENDING

    assert generator.requests == []
    assert (project_root / "tests" / "test_converter.py").read_text() == original_content


# ---------------------------------------------------------------------------
# Start-eligibility refusals -- before any mutation
# ---------------------------------------------------------------------------


def test_v1_plan_cannot_start(project_root: Path, registry: ProjectRegistry):
    v1_plan_dict = {
        "summary": "Read only.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Read converter",
                "description": "Read it.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "proposed_command": None,
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    persisted = _persist_plan(project_root, registry, v1_plan_dict, use_v1=True)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert outcome.run is None
    assert any(r.code == StartRefusalCode.PLAN_SCHEMA_NOT_V2 for r in outcome.eligibility.refusals)


def test_run_command_action_type_cannot_start(project_root: Path, registry: ProjectRegistry):
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    plan_dict["steps"][2]["proposed_action_type"] = "run_command"
    persisted = _persist_plan(project_root, registry, plan_dict)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert any(r.code == StartRefusalCode.UNSUPPORTED_ACTION_TYPE for r in outcome.eligibility.refusals)


def test_install_dependency_action_type_cannot_start(project_root: Path, registry: ProjectRegistry):
    plan_dict = {
        "summary": "Install something.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Install deps",
                "description": "Install.",
                "proposed_action_type": "install_dependency",
                "target_paths": [],
                "command_spec": {"argv": ["pip", "install", "requests"], "cwd": ".", "purpose": ""},
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    persisted = _persist_plan(project_root, registry, plan_dict)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert any(r.code == StartRefusalCode.UNSUPPORTED_ACTION_TYPE for r in outcome.eligibility.refusals)


def test_approval_required_step_pauses_run_instead_of_refusing_start(project_root: Path, registry: ProjectRegistry):
    """A plan whose only issue is one `HUMAN_APPROVAL_REQUIRED` step must
    now START -- see this milestone's "AUTOMATIC STEPS BEFORE APPROVAL".
    Automatic predecessors execute; the approval-required step durably
    pauses the run instead of refusing eligibility outright.
    """
    from orch.approval_model import ApprovalStatus
    from orch.run_model import StepStatus

    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    plan_dict["steps"][1]["target_paths"] = ["../outside.txt"]
    persisted = _persist_plan(project_root, registry, plan_dict)
    generator = _ScriptedChangeGenerator([])  # would raise if ever called -- s2 never executes

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.started is True
    run = outcome.run
    assert run.status == RunStatus.WAITING_FOR_APPROVAL
    assert run.current_step_id == "s2"

    step_statuses = {s.step_id: s.status for s in run.steps}
    assert step_statuses["s1"] == StepStatus.SUCCEEDED
    assert step_statuses["s2"] == StepStatus.WAITING_FOR_APPROVAL
    assert step_statuses["s3"] == StepStatus.PENDING  # never reached
    assert generator.requests == []

    assert len(run.approval_requests) == 1
    approval = run.approval_requests[0]
    assert approval.status == ApprovalStatus.PENDING
    assert approval.run_id == run.run_id
    assert approval.plan_id == run.plan_id
    assert approval.step_id == "s2"
    assert approval.targets == ("../outside.txt",)
    assert run.pause_fingerprint is not None

    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project

    loaded = load_initialized_project(project_root)
    lock = read_execution_lock(loaded.orch_dir)
    assert lock is not None  # PROJECT MUST REMAIN RESERVED WHILE WAITING
    assert lock.run_id == run.run_id


def test_denied_step_cannot_start(project_root: Path, registry: ProjectRegistry):
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    persisted = _persist_plan(project_root, registry, plan_dict)
    engine = PermissionEngine(project_root, always_deny=frozenset({ActionType.EDIT_FILE}))

    outcome = start_run(project_root, persisted.plan_id, engine=engine)

    assert outcome.started is False
    assert any(r.code == StartRefusalCode.PLAN_NOT_ELIGIBLE for r in outcome.eligibility.refusals)


def test_unresolved_plan_questions_cannot_start(project_root: Path, registry: ProjectRegistry):
    from orch.execution_preflight import PreflightBlockerCode

    persisted = _persist_plan(
        project_root,
        registry,
        _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"), questions=["Should this handle negative temperatures?"]),
    )
    generator = _ScriptedChangeGenerator([])  # would raise AssertionError if ever called

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.started is False
    assert outcome.run is None
    assert generator.requests == []
    preflight = outcome.eligibility.preflight
    assert preflight is not None
    assert any(b.code == PreflightBlockerCode.UNRESOLVED_PLAN_QUESTIONS for b in preflight.blockers)

    original_test_content = "def test_placeholder():\n    assert True\n"
    assert (project_root / "tests" / "test_converter.py").read_text() == original_test_content

    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    loaded = load_initialized_project(project_root)
    assert list_runs(loaded.orch_dir) == ()


def test_self_repository_mutation_cannot_start(project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch):
    plan_dict = _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version"))
    persisted = _persist_plan(project_root, registry, plan_dict)
    monkeypatch.setattr(executor_mod, "is_orch_source_repository", lambda root: True)

    outcome = start_run(project_root, persisted.plan_id)

    assert outcome.started is False
    assert any(r.code == StartRefusalCode.SELF_REPOSITORY_BLOCKED for r in outcome.eligibility.refusals)

    # Not even a RunRecord was created.
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    loaded = load_initialized_project(project_root)
    assert list_runs(loaded.orch_dir) == ()


def test_no_run_created_when_refused(project_root: Path, registry: ProjectRegistry):
    v1_plan_dict = {
        "summary": "Read only.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Read converter",
                "description": "Read it.",
                "proposed_action_type": "read_file",
                "target_paths": ["src/converter.py"],
                "proposed_command": None,
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    persisted = _persist_plan(project_root, registry, v1_plan_dict, use_v1=True)

    start_run(project_root, persisted.plan_id)

    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    loaded = load_initialized_project(project_root)
    assert list_runs(loaded.orch_dir) == ()


# ---------------------------------------------------------------------------
# Execution lock lifecycle
# ---------------------------------------------------------------------------


def test_lock_acquired_and_released_on_successful_run(project_root: Path, registry: ProjectRegistry):
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.run.status == RunStatus.SUCCEEDED
    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is None


def test_lock_released_after_failed_and_rolled_back_run(project_root: Path, registry: ProjectRegistry):
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project

    persisted = _persist_plan(
        project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"))
    )
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.run.status == RunStatus.FAILED
    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is None


def test_lock_released_after_cancellation(project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch):
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    def _raise_keyboard_interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(executor_mod, "execute_command_spec", _raise_keyboard_interrupt)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert outcome.run.status == RunStatus.CANCELLED
    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is None


def test_second_start_refused_while_first_holds_the_lock(project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch):
    """The first `start_run` call is made to hang (never release its lock,
    simulating a still-in-progress -- or hard-crashed -- execution) by
    monkeypatching lock release to a no-op for it specifically. A second,
    concurrent `start_run` against the same project must then be refused
    BEFORE calling the provider, creating a RunRecord, or mutating
    anything -- see `orch.execution_lock`'s atomic acquisition.
    """
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    monkeypatch.setattr(executor_mod, "release_execution_lock", lambda *a, **k: None)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    first_generator = _ScriptedChangeGenerator([_success(change_set)])
    first_outcome = start_run(project_root, persisted.plan_id, change_generators=[first_generator])
    assert first_outcome.run.status == RunStatus.SUCCEEDED

    loaded = load_initialized_project(project_root)
    held_lock = read_execution_lock(loaded.orch_dir)
    assert held_lock is not None  # simulated still-held lock from the "first" run

    # A second plan, freshly planned AGAINST THE POST-FIRST-RUN project state
    # (so it is otherwise fully execution-eligible -- fingerprint matches
    # what is on disk right now) -- isolating the refusal under test to the
    # execution lock itself, not an unrelated stale-fingerprint refusal.
    second_persisted = _persist_additional_plan(project_root, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    second_generator = _ScriptedChangeGenerator([])  # would raise if ever called
    second_outcome = start_run(project_root, second_persisted.plan_id, change_generators=[second_generator])

    assert second_outcome.started is False
    assert any(r.code == StartRefusalCode.PROJECT_EXECUTION_LOCKED for r in second_outcome.eligibility.refusals)
    assert held_lock.run_id in second_outcome.eligibility.refusals[0].message

    # No provider call, no new RunRecord, no further mutation from the second attempt.
    assert second_generator.requests == []
    assert len(list_runs(loaded.orch_dir)) == 1
    assert (project_root / "tests" / "test_converter.py").read_text() == _real_test_content()

    # The lock on disk is still the first run's, untouched by the refused second attempt.
    assert read_execution_lock(loaded.orch_dir).run_id == held_lock.run_id


def test_run_record_and_lock_both_exist_before_any_mutation(project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch):
    """The stated invariant: a mutation must never happen without BOTH a
    durable RunRecord and an owned execution lock already in place.
    """
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    checked: dict[str, bool] = {"done": False}

    real_apply = executor_mod.apply_prepared_change_set

    def _spying_apply(root, cs, prepared_records, *, on_file_applied=None):
        loaded = load_initialized_project(project_root)
        lock = read_execution_lock(loaded.orch_dir)
        assert lock is not None
        runs = list_runs(loaded.orch_dir)
        assert len(runs) == 1
        assert lock.run_id == runs[0].run_id
        checked["done"] = True
        return real_apply(root, cs, prepared_records, on_file_applied=on_file_applied)

    monkeypatch.setattr(executor_mod, "apply_prepared_change_set", _spying_apply)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    start_run(project_root, persisted.plan_id, change_generators=[generator])

    assert checked["done"] is True


# ---------------------------------------------------------------------------
# Incomplete rollback must keep the execution lock held (never an
# unconditional release) -- a NORMAL in-process failure/cancellation whose
# own rollback did not fully complete leaves the project in exactly the
# same unresolved state a hard crash would.
# ---------------------------------------------------------------------------


def test_incomplete_rollback_keeps_execution_lock_held_and_blocks_new_start(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(
        project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--not-a-real-flag-xyz"))
    )
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    # Simulate a rollback that itself fails (e.g. the backup became
    # unreadable, the target became unwritable) -- never actually restores
    # the file, and reports every record as FAILED, exactly like a real
    # `orch.file_application.rollback_file_changes` failure would.
    def _rollback_always_fails(root, records):
        return tuple(dataclasses.replace(r, rollback_status=RollbackStatus.FAILED) for r in records)

    monkeypatch.setattr(executor_mod, "rollback_file_changes", _rollback_always_fails)

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.FAILED
    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes[0].rollback_status == RollbackStatus.FAILED
    # The file was never actually restored -- it's still the applied content.
    assert (project_root / "tests" / "test_converter.py").read_text() == _real_test_content()

    loaded = load_initialized_project(project_root)
    held_lock = read_execution_lock(loaded.orch_dir)
    assert held_lock is not None
    assert held_lock.run_id == run.run_id

    # A subsequent `orch start` must refuse BEFORE any provider call or mutation.
    second_persisted = _persist_additional_plan(project_root, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    second_generator = _ScriptedChangeGenerator([])  # would raise if ever called
    second_outcome = start_run(project_root, second_persisted.plan_id, change_generators=[second_generator])

    assert second_outcome.started is False
    assert any(r.code == StartRefusalCode.PROJECT_EXECUTION_LOCKED for r in second_outcome.eligibility.refusals)
    assert second_generator.requests == []
    assert len(list_runs(loaded.orch_dir)) == 1  # no new RunRecord was created


def test_incomplete_rollback_after_cancellation_also_keeps_lock_held(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    def _raise_keyboard_interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(executor_mod, "execute_command_spec", _raise_keyboard_interrupt)

    def _rollback_always_fails(root, records):
        return tuple(dataclasses.replace(r, rollback_status=RollbackStatus.FAILED) for r in records)

    monkeypatch.setattr(executor_mod, "rollback_file_changes", _rollback_always_fails)

    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])

    run = outcome.run
    assert run.status == RunStatus.CANCELLED
    edit_step = next(s for s in run.steps if s.step_id == "s2")
    assert edit_step.file_changes[0].rollback_status == RollbackStatus.FAILED

    loaded = load_initialized_project(project_root)
    assert read_execution_lock(loaded.orch_dir) is not None


# ---------------------------------------------------------------------------
# Pre-execution lock-release window: a RunRecord persistence failure BEFORE
# the step loop could possibly have mutated anything must not permanently
# orphan the execution lock this run itself just acquired -- a RunRecord
# that never (or barely) got persisted can never be picked up by
# `orch recover` in the first place.
# ---------------------------------------------------------------------------


def test_run_record_persistence_failure_before_execution_releases_the_lock(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    from orch.errors import RunStateWriteError
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    call_count = {"n": 0}

    def _save_run_fails_once(orch_dir, run):
        call_count["n"] += 1
        raise RunStateWriteError("simulated disk failure before any RunRecord could be persisted")

    monkeypatch.setattr(executor_mod, "save_run", _save_run_fails_once)

    with pytest.raises(RunStateWriteError):
        start_run(project_root, persisted.plan_id)

    assert call_count["n"] == 1  # failed on the very first save attempt (the READY record)

    loaded = load_initialized_project(project_root)
    # No durable RunRecord was ever created for this failed attempt --
    # `orch recover` would have nothing to act on, so the lock must not be
    # left permanently orphaned.
    assert list_runs(loaded.orch_dir) == ()
    assert read_execution_lock(loaded.orch_dir) is None

    monkeypatch.undo()  # restore the real save_run for the follow-up run below

    # A subsequent, legitimate `orch start` must proceed completely normally.
    change_set = ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )
    generator = _ScriptedChangeGenerator([_success(change_set)])
    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])
    assert outcome.run.status == RunStatus.SUCCEEDED


def test_run_record_persistence_failure_on_running_transition_also_releases_the_lock(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    """The FIRST `save_run` (persisting `READY`) succeeds -- a RunRecord
    DOES durably exist -- but the SECOND (`RUNNING` transition) fails
    before the step loop ever starts. Even though a RunRecord now exists,
    nothing was ever mutated, so the lock must still be released -- "no
    project mutation yet" is the criterion, not "no RunRecord write yet".
    """
    from orch.errors import RunStateWriteError
    from orch.execution_lock import read_execution_lock
    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))

    real_save_run = executor_mod.save_run
    call_count = {"n": 0}

    def _save_run_fails_on_second_call(orch_dir, run):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RunStateWriteError("simulated disk failure persisting the RUNNING transition")
        return real_save_run(orch_dir, run)

    monkeypatch.setattr(executor_mod, "save_run", _save_run_fails_on_second_call)

    with pytest.raises(RunStateWriteError):
        start_run(project_root, persisted.plan_id)

    loaded = load_initialized_project(project_root)
    runs = list_runs(loaded.orch_dir)
    assert len(runs) == 1
    assert runs[0].status == RunStatus.READY  # the RUNNING transition never made it to disk


# ---------------------------------------------------------------------------
# Caller-supplied `run_id` -- see `orch.orchestrator`'s "DURABLY RESERVE RUN
# ID BEFORE EXECUTION": `start_run` may be given a pre-reserved run ID
# instead of generating its own, but must never overwrite/reinitialize an
# existing RunRecord under that ID, and a plain `orch start` (no run_id
# kwarg) must behave exactly as before.
# ---------------------------------------------------------------------------


def test_start_run_without_run_id_still_generates_its_own(project_root: Path, registry: ProjectRegistry):
    """Plain `orch start` (no `run_id` kwarg) is unchanged: it still
    generates its own fresh ID and runs to completion normally.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    generator = _ScriptedChangeGenerator([_success(_edit_change_set_for_persisted())])

    outcome = start_run(project_root, persisted.plan_id, change_generators=[generator])
    assert outcome.started is True
    assert outcome.run.status == RunStatus.SUCCEEDED
    assert outcome.run.run_id  # a real, non-empty, auto-generated ID


def test_start_run_honors_caller_supplied_run_id(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    generator = _ScriptedChangeGenerator([_success(_edit_change_set_for_persisted())])

    outcome = start_run(project_root, persisted.plan_id, run_id="caller-reserved-run-id", change_generators=[generator])
    assert outcome.started is True
    assert outcome.run.run_id == "caller-reserved-run-id"
    assert outcome.run.status == RunStatus.SUCCEEDED

    from orch.project_loader import load_initialized_project

    loaded = load_initialized_project(project_root)
    assert load_run(loaded.orch_dir, "caller-reserved-run-id").status == RunStatus.SUCCEEDED


def test_start_run_refuses_to_overwrite_an_existing_run_id(project_root: Path, registry: ProjectRegistry):
    """A caller-supplied `run_id` is a RESERVATION, never permission to
    replace whatever might already exist under that exact ID -- see
    `StartRefusalCode.RUN_ID_ALREADY_EXISTS`.
    """
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    generator = _ScriptedChangeGenerator([_success(_edit_change_set_for_persisted())])

    first = start_run(project_root, persisted.plan_id, run_id="reused-run-id", change_generators=[generator])
    assert first.started is True
    assert first.run.status == RunStatus.SUCCEEDED

    from orch.project_loader import load_initialized_project

    loaded = load_initialized_project(project_root)
    original = load_run(loaded.orch_dir, "reused-run-id")

    # Plan a second time so there is something new to (refuse to) execute.
    second_persisted = _persist_additional_plan(project_root, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    second_generator = _ScriptedChangeGenerator([])  # would raise if ever called -- refused before any generation

    second = start_run(project_root, second_persisted.plan_id, run_id="reused-run-id", change_generators=[second_generator])
    assert second.started is False
    assert second.run is None
    assert second.eligibility.refusals[0].code == StartRefusalCode.RUN_ID_ALREADY_EXISTS

    # The ORIGINAL run was never touched.
    reloaded = load_run(loaded.orch_dir, "reused-run-id")
    assert reloaded == original


def test_start_run_rejects_an_unsafe_caller_supplied_run_id(project_root: Path, registry: ProjectRegistry):
    persisted = _persist_plan(project_root, registry, _plan_dict(command_argv=(PYTHON, "-m", "pytest", "--version")))
    generator = _ScriptedChangeGenerator([])  # would raise if ever called -- refused before any generation

    outcome = start_run(project_root, persisted.plan_id, run_id="../escape", change_generators=[generator])
    assert outcome.started is False
    assert outcome.run is None
    assert outcome.eligibility.refusals[0].code == StartRefusalCode.RUN_ID_INVALID

    from orch.project_loader import load_initialized_project
    from orch.run_loader import list_runs

    loaded = load_initialized_project(project_root)
    assert list_runs(loaded.orch_dir) == ()


def _edit_change_set_for_persisted() -> ChangeSet:
    return ChangeSet(
        step_id="s2",
        changes=(FileChange(operation=FileChangeOperation.EDIT, relative_path="tests/test_converter.py", new_content=_real_test_content()),),
    )

    assert read_execution_lock(loaded.orch_dir) is None
