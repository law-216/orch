from __future__ import annotations

import dataclasses
import threading
import time
from pathlib import Path

import pytest

from orch import background_ops
from orch.errors import InitStageConflictError, ProjectPathNotFoundError
from orch.init_session_state import load_init_session, save_init_session
from orch.project_analysis import ProjectAnalysis
from orch.project_init_session import (
    CREATION_MODE_EXISTING_FOLDER,
    CREATION_MODE_NEW_EMPTY_PROJECT,
    InitSession,
    InitSessionStage,
)
from orch.project_init_session_service import (
    begin_analysis,
    cancel_init_session,
    finalize_init_session,
    get_init_session,
    start_init_session,
    submit_answer,
    update_profile_draft,
)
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
from tests.test_project_init import _FakeAnalyzer


@pytest.fixture(autouse=True)
def orch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "orch-home"
    monkeypatch.setenv("ORCH_HOME", str(home))
    return home


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def _analysis(**overrides) -> ProjectAnalysis:
    defaults = dict(purpose="Do a thing.", project_type="cli", questions=())
    defaults.update(overrides)
    return ProjectAnalysis(**defaults)


def _wait_until(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _wait_for_stage(session_id: str, stages: set[InitSessionStage], *, timeout: float = 2.0) -> InitSession:
    deadline = time.monotonic() + timeout
    session = load_init_session(session_id)
    while session.stage not in stages and time.monotonic() < deadline:
        time.sleep(0.01)
        session = load_init_session(session_id)
    return session


class _BlockingAnalyzer(ProjectAnalyzer):
    name = "blocking"

    def __init__(self, response: AnalysisResponse, release: threading.Event) -> None:
        self._response = response
        self._release = release
        self.call_count = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        self.call_count += 1
        self._release.wait(timeout=2.0)
        return self._response

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        return self._response

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("plan() should never be called by these tests")


# ---------------------------------------------------------------------------
# start_init_session
# ---------------------------------------------------------------------------


def test_start_init_session_uses_prepare_project_initialization(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    assert session.stage == InitSessionStage.INSPECTING
    assert session.project_root == str(project_root.resolve())
    assert load_init_session(session.session_id) == session


def test_start_init_session_propagates_prepare_errors(tmp_path: Path, registry: ProjectRegistry):
    with pytest.raises(ProjectPathNotFoundError):
        start_init_session(tmp_path / "missing", creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)


def test_start_init_session_rejects_unknown_creation_mode(project_root: Path, registry: ProjectRegistry):
    with pytest.raises(ValueError):
        start_init_session(project_root, creation_mode="bogus", registry=registry)


# ---------------------------------------------------------------------------
# begin_analysis
# ---------------------------------------------------------------------------


def test_begin_analysis_transitions_to_questions(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    analyzer = _FakeAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="fake", analysis=_analysis(questions=("Q1?", "Q2?")))
    )

    result = begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)
    assert result.stage == InitSessionStage.ANALYZING

    final = _wait_for_stage(session.session_id, {InitSessionStage.QUESTIONS, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.QUESTIONS
    assert final.questions == ("Q1?", "Q2?")
    assert final.analyzer_name == "fake"


def test_begin_analysis_zero_questions_skips_to_profile_review(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    analyzer = _FakeAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="fake", analysis=_analysis(questions=()))
    )

    begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)

    final = _wait_for_stage(session.session_id, {InitSessionStage.PROFILE_REVIEW, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.PROFILE_REVIEW
    assert final.profile_draft is not None
    assert final.profile_draft.project_name == project_root.name


def test_begin_analysis_failure_marks_session_failed(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE, provider_name="fake"))

    begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)

    final = _wait_for_stage(session.session_id, {InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.FAILED
    assert final.error_message


def test_begin_analysis_uses_scripted_analyzer_when_env_var_forced(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ORCH_FORCE_SCRIPTED_ANALYZER", "1")
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    begin_analysis(session.session_id, registry=registry)  # no analyzers override supplied

    final = _wait_for_stage(session.session_id, {InitSessionStage.QUESTIONS, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.QUESTIONS
    assert final.analyzer_name == "scripted"


def test_begin_analysis_is_idempotent_while_active(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    release = threading.Event()
    analyzer = _BlockingAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="blocking", analysis=_analysis(questions=())),
        release,
    )

    first = begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)
    assert first.stage == InitSessionStage.ANALYZING
    assert _wait_until(lambda: analyzer.call_count == 1)

    second = begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)
    assert second.stage == InitSessionStage.ANALYZING
    assert analyzer.call_count == 1  # not re-invoked while still active

    release.set()
    final = _wait_for_stage(session.session_id, {InitSessionStage.PROFILE_REVIEW, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.PROFILE_REVIEW
    assert analyzer.call_count == 1


def test_begin_analysis_recovers_after_simulated_process_restart(
    project_root: Path, registry: ProjectRegistry, monkeypatch: pytest.MonkeyPatch
):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    stuck = dataclasses.replace(session, stage=InitSessionStage.ANALYZING)
    save_init_session(stuck)
    monkeypatch.setattr(background_ops, "is_active", lambda key: False)

    analyzer = _FakeAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="fake", analysis=_analysis(questions=()))
    )
    begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)

    final = _wait_for_stage(session.session_id, {InitSessionStage.PROFILE_REVIEW, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.PROFILE_REVIEW


def test_begin_analysis_rejects_wrong_stage(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    save_init_session(dataclasses.replace(session, stage=InitSessionStage.COMPLETED))

    with pytest.raises(InitStageConflictError):
        begin_analysis(session.session_id, analyzers=[], registry=registry)


# ---------------------------------------------------------------------------
# get_init_session crash-recovery
# ---------------------------------------------------------------------------


def test_get_init_session_marks_retryable_when_background_op_is_gone(
    project_root: Path, registry: ProjectRegistry
):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    save_init_session(dataclasses.replace(session, stage=InitSessionStage.ANALYZING))

    result = get_init_session(session.session_id)

    assert result.stage == InitSessionStage.ANALYZING
    assert result.retryable is True


def test_get_init_session_does_not_mark_retryable_while_active(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    release = threading.Event()
    analyzer = _BlockingAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="blocking", analysis=_analysis(questions=())),
        release,
    )
    begin_analysis(session.session_id, analyzers=[analyzer], registry=registry)
    assert _wait_until(lambda: analyzer.call_count == 1)

    result = get_init_session(session.session_id)
    assert result.retryable is False

    release.set()
    _wait_for_stage(session.session_id, {InitSessionStage.PROFILE_REVIEW})


# ---------------------------------------------------------------------------
# submit_answer
# ---------------------------------------------------------------------------


def _questions_session(project_root: Path, registry: ProjectRegistry, *, questions=("Q1?", "Q2?")) -> InitSession:
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    updated = dataclasses.replace(
        session,
        stage=InitSessionStage.QUESTIONS,
        analyzer_name="fake",
        analysis=_analysis(questions=questions),
        questions=questions,
        current_question_index=0,
    )
    save_init_session(updated)
    return updated


def test_submit_answer_advances_to_next_question(project_root: Path, registry: ProjectRegistry):
    session = _questions_session(project_root, registry)

    result = submit_answer(session.session_id, answer="answer one", skipped=False, registry=registry)

    assert result.stage == InitSessionStage.QUESTIONS
    assert result.current_question_index == 1
    assert result.answers[0].answer == "answer one"
    assert result.answers[0].skipped is False


def test_submit_answer_blank_answer_counts_as_skip(project_root: Path, registry: ProjectRegistry):
    session = _questions_session(project_root, registry, questions=("Q1?",))

    result = submit_answer(session.session_id, answer="   ", skipped=False, registry=registry)

    assert result.answers[0].skipped is True
    assert result.answers[0].answer is None


def test_all_answers_skipped_bypasses_reconciliation(project_root: Path, registry: ProjectRegistry):
    session = _questions_session(project_root, registry, questions=("Q1?",))

    result = submit_answer(session.session_id, answer=None, skipped=True, registry=registry)

    assert result.stage == InitSessionStage.PROFILE_REVIEW
    assert result.reconciled_analysis is None
    assert result.profile_draft is not None


def test_submit_answer_last_question_triggers_reconciliation(project_root: Path, registry: ProjectRegistry):
    session = _questions_session(project_root, registry, questions=("Q1?",))
    reconciler = _FakeAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="fake", analysis=_analysis(purpose="Revised."))
    )

    result = submit_answer(session.session_id, answer="answer", skipped=False, analyzers=[reconciler], registry=registry)
    assert result.stage == InitSessionStage.RECONCILING

    final = _wait_for_stage(session.session_id, {InitSessionStage.PROFILE_REVIEW, InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.PROFILE_REVIEW
    assert final.reconciled_analysis.purpose == "Revised."
    assert final.profile_draft.purpose == "Revised."


def test_reconciliation_failure_sets_failed_stage(project_root: Path, registry: ProjectRegistry):
    session = _questions_session(project_root, registry, questions=("Q1?",))
    reconciler = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE, provider_name="fake"))

    submit_answer(session.session_id, answer="answer", skipped=False, analyzers=[reconciler], registry=registry)

    final = _wait_for_stage(session.session_id, {InitSessionStage.FAILED})
    assert final.stage == InitSessionStage.FAILED
    assert final.error_message


def test_submit_answer_rejects_wrong_stage(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    with pytest.raises(InitStageConflictError):
        submit_answer(session.session_id, answer="x", skipped=False, registry=registry)


# ---------------------------------------------------------------------------
# update_profile_draft
# ---------------------------------------------------------------------------


def _profile_review_session(project_root: Path, registry: ProjectRegistry) -> InitSession:
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(project_root.resolve()),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=(),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="fake",
        analysis_confidence="high",
    )
    updated = dataclasses.replace(session, stage=InitSessionStage.PROFILE_REVIEW, profile_draft=profile)
    save_init_session(updated)
    return updated


def test_update_profile_draft_edits_allowed_field(project_root: Path, registry: ProjectRegistry):
    session = _profile_review_session(project_root, registry)

    result = update_profile_draft(session.session_id, {"project_name": "renamed"})

    assert result.profile_draft.project_name == "renamed"


def test_update_profile_draft_rejects_unknown_field(project_root: Path, registry: ProjectRegistry):
    session = _profile_review_session(project_root, registry)

    with pytest.raises(InitStageConflictError):
        update_profile_draft(session.session_id, {"permissions": {"automatic": []}})


def test_update_profile_draft_rejects_wrong_stage(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    with pytest.raises(InitStageConflictError):
        update_profile_draft(session.session_id, {"project_name": "x"})


# ---------------------------------------------------------------------------
# finalize_init_session
# ---------------------------------------------------------------------------


def test_finalize_creates_orch_and_registers(project_root: Path, registry: ProjectRegistry):
    session = _profile_review_session(project_root, registry)

    result = finalize_init_session(session.session_id, registry=registry)

    assert result.stage == InitSessionStage.COMPLETED
    assert result.project_id
    assert (project_root / ".orch").is_dir()
    assert registry.find_by_id(result.project_id) is not None


def test_finalize_is_idempotent_after_completion(project_root: Path, registry: ProjectRegistry):
    session = _profile_review_session(project_root, registry)
    first = finalize_init_session(session.session_id, registry=registry)

    second = finalize_init_session(session.session_id, registry=registry)

    assert second.project_id == first.project_id
    assert second == first


def test_finalize_rejects_wrong_stage(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    with pytest.raises(InitStageConflictError):
        finalize_init_session(session.session_id, registry=registry)


# ---------------------------------------------------------------------------
# cancel_init_session
# ---------------------------------------------------------------------------


def test_cancel_removes_only_empty_orch_created_directory(tmp_path: Path, registry: ProjectRegistry):
    new_dir = tmp_path / "brand-new"
    new_dir.mkdir()
    session = start_init_session(new_dir, creation_mode=CREATION_MODE_NEW_EMPTY_PROJECT, registry=registry)

    result = cancel_init_session(session.session_id)

    assert result.stage == InitSessionStage.CANCELLED
    assert not new_dir.exists()


def test_cancel_never_touches_existing_folder_content(project_root: Path, registry: ProjectRegistry):
    session = start_init_session(project_root, creation_mode=CREATION_MODE_EXISTING_FOLDER, registry=registry)

    result = cancel_init_session(session.session_id)

    assert result.stage == InitSessionStage.CANCELLED
    assert project_root.exists()
    assert (project_root / "README.md").exists()


def test_cancel_never_removes_non_empty_new_directory(tmp_path: Path, registry: ProjectRegistry):
    new_dir = tmp_path / "brand-new"
    new_dir.mkdir()
    (new_dir / "something.txt").write_text("keep me", encoding="utf-8")
    session = start_init_session(new_dir, creation_mode=CREATION_MODE_NEW_EMPTY_PROJECT, registry=registry)

    cancel_init_session(session.session_id)

    assert new_dir.exists()
    assert (new_dir / "something.txt").exists()


def test_cancel_is_idempotent_from_completed(project_root: Path, registry: ProjectRegistry):
    session = _profile_review_session(project_root, registry)
    completed = finalize_init_session(session.session_id, registry=registry)

    result = cancel_init_session(session.session_id)

    assert result == completed
