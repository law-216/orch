"""Step-callable GUI wrapper around `orch.interactive_init`'s workflow.

`orch.interactive_init.run_interactive_initialization` is one long, blocking
function built around `input()`/`print()` -- correct and well-tested for the
CLI, but impossible to pause and resume across separate HTTP requests. This
module is a PARALLEL, GUI-only orchestration that calls the exact same
lower-level functions the CLI path calls (`prepare_project_initialization`,
`run_project_analysis_with_fallback`, `run_reconciliation_with_fallback`,
`build_project_profile`, `finalize_project_initialization`) one step at a
time, persisting an `orch.project_init_session.InitSession` between steps.
`orch.interactive_init`/`ConsoleInitIO`/the CLI path are never modified or
imported here -- the two workflows share only the underlying domain
functions, never orchestration code, so nothing here can regress `orch init`.

Long-running AI calls (analysis, reconciliation) run via
`orch.background_ops` so no HTTP request ever blocks on them; a route
submits the step and returns immediately with a `stage` a client can poll
for (see `get_init_session`'s crash-recovery handling of an interrupted
background op).
"""

from __future__ import annotations

import dataclasses
import os
from datetime import datetime, timezone
from pathlib import Path

from orch import background_ops
from orch.errors import InitStageConflictError, OrchError
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationStatus, finalize_project_initialization
from orch.project_init import (
    ProjectInitSession,
    prepare_project_initialization,
    run_project_analysis_with_fallback,
    run_reconciliation_with_fallback,
)
from orch.init_session_state import load_init_session, save_init_session
from orch.project_init_session import (
    CREATION_MODE_EXISTING_FOLDER,
    CREATION_MODE_NEW_EMPTY_PROJECT,
    InitSession,
    InitSessionStage,
    new_init_session_id,
)
from orch.project_profile import HumanAnswer, ProjectProfile, build_project_profile
from orch.project_registry import ProjectRegistry
from orch.providers.base import ProjectAnalyzer
from orch.providers.scripted import ScriptedAnalyzer

_CREATION_MODES = frozenset({CREATION_MODE_EXISTING_FOLDER, CREATION_MODE_NEW_EMPTY_PROJECT})

# Set ONLY for the manual, zero-live-provider-call GUI smoke test (see
# `orch.providers.scripted` module docstring). Unreachable from the
# Settings UI or any config file -- deliberately an environment variable
# only, so it can never be left on by accident during ordinary use.
FORCE_SCRIPTED_ANALYZER_ENV_VAR = "ORCH_FORCE_SCRIPTED_ANALYZER"

# The same 8 fields `orch.interactive_init.run_edit_menu` already lets a
# human edit -- nothing more. `permissions` is deliberately never
# reachable here: it reflects Orch's GLOBAL default policy, not a
# per-project setting (see `orch.project_profile.PermissionPolicySummary`).
_EDITABLE_TEXT_FIELDS: frozenset[str] = frozenset({"project_name", "purpose", "project_type"})
_EDITABLE_LIST_FIELDS: frozenset[str] = frozenset(
    {"test_commands", "build_commands", "run_commands", "remaining_uncertainties", "project_rules"}
)
EDITABLE_PROFILE_FIELDS: frozenset[str] = _EDITABLE_TEXT_FIELDS | _EDITABLE_LIST_FIELDS


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_analyzers(analyzers: list[ProjectAnalyzer] | None) -> list[ProjectAnalyzer] | None:
    """Resolve the analyzer chain to use for one background AI step.

    `analyzers`, when given, is used as-is -- this is how tests inject fake
    analyzers, mirroring `run_project_analysis_with_fallback`'s own
    existing test seam. Otherwise, if `ORCH_FORCE_SCRIPTED_ANALYZER=1` is
    set in the environment, a single deterministic `ScriptedAnalyzer` is
    used instead of Orch's normally-configured provider chain -- see
    `orch.providers.scripted`. `None` is returned when neither applies, so
    callers fall through to their own normal, config-driven chain.
    """
    if analyzers is not None:
        return analyzers
    if os.environ.get(FORCE_SCRIPTED_ANALYZER_ENV_VAR) == "1":
        return [ScriptedAnalyzer()]
    return None


def _analysis_op_key(session_id: str) -> str:
    return f"init-analysis:{session_id}"


def _reconciliation_op_key(session_id: str) -> str:
    return f"init-reconciliation:{session_id}"


def start_init_session(
    project_root: Path | str, *, creation_mode: str, registry: ProjectRegistry | None = None
) -> InitSession:
    """Validate `project_root` and create a new, persisted `InitSession`.

    Delegates entirely to `prepare_project_initialization` for validation
    (raises the same `OrchError`s for a missing/non-directory/already-
    initialized target -- no separate, weaker GUI validation path). Does
    NOT call an AI provider -- see `begin_analysis` for that, a distinct,
    later step so this call never blocks on a provider.
    """
    if creation_mode not in _CREATION_MODES:
        raise ValueError(f"Unknown creation_mode: {creation_mode!r}")

    prep_session = prepare_project_initialization(project_root, registry=registry)
    session = InitSession(
        session_id=new_init_session_id(),
        project_root=str(prep_session.identity.root),
        creation_mode=creation_mode,
        stage=InitSessionStage.INSPECTING,
    )
    save_init_session(session)
    return session


def get_init_session(session_id: str) -> InitSession:
    """Return the current state of `session_id`, detecting an interrupted background step.

    If the session is `analyzing`/`reconciling` but the in-process
    background operation tracking it is gone (e.g. the dashboard process
    restarted), this marks `retryable=True` rather than leaving a GUI
    client polling forever -- analysis/reconciliation are read-only and
    side-effect-free against the project, so simply calling
    `begin_analysis` again is always safe.
    """
    session = load_init_session(session_id)
    if session.stage in (InitSessionStage.ANALYZING, InitSessionStage.RECONCILING) and not session.retryable:
        op_key = (
            _analysis_op_key(session_id)
            if session.stage == InitSessionStage.ANALYZING
            else _reconciliation_op_key(session_id)
        )
        if not background_ops.is_active(op_key):
            session = dataclasses.replace(session, retryable=True, updated_at=_utc_now_iso())
            save_init_session(session)
    return session


def _mark_failed(session_id: str, message: str) -> None:
    try:
        session = load_init_session(session_id)
    except OrchError:
        return
    updated = dataclasses.replace(
        session,
        stage=InitSessionStage.FAILED,
        error_message=message,
        retryable=False,
        updated_at=_utc_now_iso(),
    )
    save_init_session(updated)


def _build_profile(
    prep_session: ProjectInitSession,
    analysis: ProjectAnalysis,
    answers: tuple[HumanAnswer, ...],
    analyzer_name: str,
    *,
    post_reconciliation_questions: tuple[str, ...] = (),
) -> ProjectProfile:
    """Mirror `run_interactive_initialization`'s `build_project_profile` call exactly."""
    return build_project_profile(
        project_name=prep_session.proposed_name,
        project_root=prep_session.snapshot.project_root,
        purpose=analysis.purpose,
        project_type=analysis.project_type,
        languages=analysis.languages,
        frameworks=analysis.frameworks,
        source_directories=analysis.source_directories or prep_session.snapshot.source_directories,
        test_directories=analysis.test_directories or prep_session.snapshot.test_directories,
        entry_points=analysis.entry_points,
        test_commands=analysis.test_commands,
        build_commands=analysis.build_commands,
        run_commands=analysis.run_commands,
        important_files=analysis.important_files,
        architectural_notes=analysis.architectural_notes,
        existing_instructions=analysis.existing_instructions,
        human_answers=answers,
        analysis_uncertainties=analysis.uncertainties + post_reconciliation_questions,
        analysis_warnings=analysis.warnings,
        snapshot_warnings=prep_session.warnings,
        analyzer_name=analyzer_name,
        analysis_confidence=analysis.confidence,
    )


def _run_analysis(
    session_id: str, analyzers: list[ProjectAnalyzer] | None, registry: ProjectRegistry | None
) -> None:
    session = load_init_session(session_id)
    try:
        prep_session = prepare_project_initialization(session.project_root, registry=registry)
    except OrchError as exc:
        _mark_failed(session_id, str(exc))
        return

    try:
        routed = run_project_analysis_with_fallback(prep_session, analyzers=_resolve_analyzers(analyzers))
    except OrchError as exc:
        _mark_failed(session_id, str(exc))
        return

    if not routed.success or routed.analysis is None:
        _mark_failed(session_id, routed.message or "Project analysis failed.")
        return

    analysis = routed.analysis
    provider_name = routed.provider_name or ""
    current = load_init_session(session_id)

    if not analysis.questions:
        # No questions to ask -- nothing for a human to answer, so there is
        # also nothing for a reconciliation pass to reconcile. Mirrors
        # `run_interactive_initialization`'s fully-skipped-round
        # short-circuit, just reached a different way (zero questions
        # instead of every question being skipped).
        profile = _build_profile(prep_session, analysis, (), provider_name)
        next_session = dataclasses.replace(
            current,
            stage=InitSessionStage.PROFILE_REVIEW,
            analyzer_name=provider_name,
            analysis=analysis,
            questions=(),
            profile_draft=profile,
            retryable=False,
            updated_at=_utc_now_iso(),
        )
    else:
        next_session = dataclasses.replace(
            current,
            stage=InitSessionStage.QUESTIONS,
            analyzer_name=provider_name,
            analysis=analysis,
            questions=analysis.questions,
            current_question_index=0,
            retryable=False,
            updated_at=_utc_now_iso(),
        )
    save_init_session(next_session)


def _run_reconciliation(
    session_id: str, analyzers: list[ProjectAnalyzer] | None, registry: ProjectRegistry | None
) -> None:
    session = load_init_session(session_id)
    assert session.analysis is not None  # RECONCILING is only ever reached after ANALYZING succeeds
    try:
        prep_session = prepare_project_initialization(session.project_root, registry=registry)
    except OrchError as exc:
        _mark_failed(session_id, str(exc))
        return

    try:
        routed = run_reconciliation_with_fallback(
            prep_session,
            session.analysis,
            session.answers,
            analyzers=_resolve_analyzers(analyzers),
            preferred_provider_name=session.analyzer_name,
        )
    except OrchError as exc:
        _mark_failed(session_id, str(exc))
        return

    if not routed.success or routed.analysis is None:
        _mark_failed(session_id, routed.message or "Orch could not reconcile your answers with the AI analysis.")
        return

    reconciled = routed.analysis
    current = load_init_session(session_id)
    # Reconciliation is the only round -- an unresolved question here is
    # never asked again; it becomes a remaining uncertainty instead. See
    # `run_interactive_initialization`'s identical handling.
    profile = _build_profile(
        prep_session,
        reconciled,
        current.answers,
        current.analyzer_name,
        post_reconciliation_questions=reconciled.questions,
    )
    next_session = dataclasses.replace(
        current,
        stage=InitSessionStage.PROFILE_REVIEW,
        reconciled_analysis=reconciled,
        profile_draft=profile,
        retryable=False,
        updated_at=_utc_now_iso(),
    )
    save_init_session(next_session)


def begin_analysis(
    session_id: str,
    *,
    analyzers: list[ProjectAnalyzer] | None = None,
    registry: ProjectRegistry | None = None,
) -> InitSession:
    """Start (or, if interrupted, retry) the current background AI step.

    From `inspecting`, starts first-pass analysis. If the session is
    already `analyzing`/`reconciling` and the background operation is
    still tracked as active, this is an idempotent no-op (returns the
    session unchanged) -- a GUI client may safely call this more than
    once. If it is `analyzing`/`reconciling` but the tracked operation is
    gone (a crashed/restarted dashboard process), this resubmits the SAME
    step -- safe, because analysis/reconciliation never write to the
    target project. Raises `InitStageConflictError` from any other stage.
    """
    session = load_init_session(session_id)

    if session.stage == InitSessionStage.ANALYZING:
        op_key = _analysis_op_key(session_id)
        if not background_ops.is_active(op_key):
            background_ops.start_background_op(op_key, lambda: _run_analysis(session_id, analyzers, registry))
        return session

    if session.stage == InitSessionStage.RECONCILING:
        op_key = _reconciliation_op_key(session_id)
        if not background_ops.is_active(op_key):
            background_ops.start_background_op(
                op_key, lambda: _run_reconciliation(session_id, analyzers, registry)
            )
        return session

    if session.stage != InitSessionStage.INSPECTING:
        raise InitStageConflictError(f"Cannot start analysis while session is at stage {session.stage.value!r}.")

    session = dataclasses.replace(
        session, stage=InitSessionStage.ANALYZING, retryable=False, updated_at=_utc_now_iso()
    )
    save_init_session(session)
    background_ops.start_background_op(
        _analysis_op_key(session_id), lambda: _run_analysis(session_id, analyzers, registry)
    )
    return session


def submit_answer(
    session_id: str,
    *,
    answer: str | None,
    skipped: bool,
    analyzers: list[ProjectAnalyzer] | None = None,
    registry: ProjectRegistry | None = None,
) -> InitSession:
    """Record one answer and advance the question flow.

    Advancing to the next question is a plain, immediate state update. On
    the LAST question, this mirrors `run_interactive_initialization`
    exactly: if every answer in the round was skipped, reconciliation is
    skipped and the profile is built directly from the original analysis;
    otherwise a single, automatic reconciliation pass is submitted as a
    background operation (see `_run_reconciliation`) and the session moves
    to `reconciling`. There is only ever one questionnaire round.
    """
    session = load_init_session(session_id)
    if session.stage != InitSessionStage.QUESTIONS:
        raise InitStageConflictError(f"Cannot submit an answer while session is at stage {session.stage.value!r}.")
    if session.current_question_index >= len(session.questions):
        raise InitStageConflictError("No question is currently pending for this session.")

    question = session.questions[session.current_question_index]
    stripped = (answer or "").strip()
    is_skipped = skipped or not stripped
    new_answer = HumanAnswer(
        question=question,
        answer=None if is_skipped else stripped,
        skipped=is_skipped,
        answered_at=_utc_now_iso(),
    )
    answers = session.answers + (new_answer,)
    next_index = session.current_question_index + 1

    if next_index < len(session.questions):
        updated = dataclasses.replace(
            session, answers=answers, current_question_index=next_index, updated_at=_utc_now_iso()
        )
        save_init_session(updated)
        return updated

    has_new_information = any(not a.skipped for a in answers)
    if not has_new_information:
        assert session.analysis is not None
        prep_session = prepare_project_initialization(session.project_root, registry=registry)
        profile = _build_profile(prep_session, session.analysis, answers, session.analyzer_name)
        updated = dataclasses.replace(
            session,
            answers=answers,
            current_question_index=next_index,
            stage=InitSessionStage.PROFILE_REVIEW,
            profile_draft=profile,
            updated_at=_utc_now_iso(),
        )
        save_init_session(updated)
        return updated

    updated = dataclasses.replace(
        session,
        answers=answers,
        current_question_index=next_index,
        stage=InitSessionStage.RECONCILING,
        updated_at=_utc_now_iso(),
    )
    save_init_session(updated)
    background_ops.start_background_op(
        _reconciliation_op_key(session_id), lambda: _run_reconciliation(session_id, analyzers, registry)
    )
    return updated


def update_profile_draft(session_id: str, edits: dict[str, object]) -> InitSession:
    """Apply a small, explicit allowlist of edits to the profile draft.

    Only the fields `orch.interactive_init.run_edit_menu` already lets a
    human edit (see `EDITABLE_PROFILE_FIELDS`) may be changed; anything
    else raises `InitStageConflictError`. `permissions` can never be
    reached this way -- see module docstring.
    """
    session = load_init_session(session_id)
    if session.stage != InitSessionStage.PROFILE_REVIEW:
        raise InitStageConflictError(f"Cannot edit the profile while session is at stage {session.stage.value!r}.")
    if session.profile_draft is None:
        raise InitStageConflictError("Session has no profile draft to edit.")

    unknown = set(edits) - EDITABLE_PROFILE_FIELDS
    if unknown:
        raise InitStageConflictError(f"Cannot edit field(s): {sorted(unknown)}.")

    profile = session.profile_draft
    for field_name, value in edits.items():
        if field_name in _EDITABLE_TEXT_FIELDS:
            if not isinstance(value, str) or not value.strip():
                raise InitStageConflictError(f"'{field_name}' must be a non-empty string.")
            profile = dataclasses.replace(profile, **{field_name: value.strip()})
        else:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise InitStageConflictError(f"'{field_name}' must be a list of strings.")
            profile = dataclasses.replace(profile, **{field_name: tuple(value)})

    updated = dataclasses.replace(session, profile_draft=profile, updated_at=_utc_now_iso())
    save_init_session(updated)
    return updated


def finalize_init_session(session_id: str, *, registry: ProjectRegistry | None = None) -> InitSession:
    """Approve the profile draft and create `.orch/` via the real finalization service.

    Idempotent: calling this again after `completed` is a no-op that
    returns the existing session rather than re-finalizing. If
    `finalize_project_initialization` itself raises (nothing was written),
    the exception propagates unchanged and the session stays at
    `profile_review` -- this function never persists a stage change on a
    failed write, matching `finalize_project_initialization`'s own
    guarantee that no `.orch/` is left behind on failure.
    """
    session = load_init_session(session_id)
    if session.stage == InitSessionStage.COMPLETED:
        return session
    if session.stage != InitSessionStage.PROFILE_REVIEW:
        raise InitStageConflictError(f"Cannot finalize while session is at stage {session.stage.value!r}.")
    if session.profile_draft is None:
        raise InitStageConflictError("Session has no profile draft to finalize.")

    finalization = finalize_project_initialization(session.project_root, session.profile_draft, registry=registry)

    if finalization.status == FinalizationStatus.REGISTRATION_FAILED:
        updated = dataclasses.replace(
            session,
            stage=InitSessionStage.COMPLETED,
            error_message=finalization.error_message,
            updated_at=_utc_now_iso(),
        )
    else:
        assert finalization.registered_project is not None
        updated = dataclasses.replace(
            session,
            stage=InitSessionStage.COMPLETED,
            project_id=finalization.registered_project.project_id,
            updated_at=_utc_now_iso(),
        )
    save_init_session(updated)
    return updated


def cancel_init_session(session_id: str) -> InitSession:
    """Cancel a session that has not yet been finalized.

    Idempotent from `completed`/`cancelled` (returns unchanged). If this
    session's creation mode is "new_empty_project" AND the directory Orch
    itself created is still completely empty (verified fresh from disk,
    never trusted from session state), that directory is removed -- the
    only "narrow safe cleanup" this performs. Every other case (an
    existing folder, a non-empty directory, or any sign `.orch/` exists)
    leaves the filesystem untouched.
    """
    session = load_init_session(session_id)
    if session.stage in (InitSessionStage.COMPLETED, InitSessionStage.CANCELLED):
        return session

    cleaned_up = False
    if session.creation_mode == CREATION_MODE_NEW_EMPTY_PROJECT:
        root = Path(session.project_root)
        try:
            is_empty = root.is_dir() and not any(root.iterdir())
        except OSError:
            is_empty = False
        if is_empty:
            try:
                root.rmdir()
                cleaned_up = True
            except OSError:
                cleaned_up = False

    updated = dataclasses.replace(
        session,
        stage=InitSessionStage.CANCELLED,
        error_message="The empty project directory Orch created was removed." if cleaned_up else "",
        updated_at=_utc_now_iso(),
    )
    save_init_session(updated)
    return updated
