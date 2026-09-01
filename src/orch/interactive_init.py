"""Interactive human-question / review / edit / approval workflow for `orch init`.

This module implements the part of the product flow that sits between a
successful `ProjectAnalysis` and writing `.orch/`:

    AI project analysis -> ask important human questions one at a time ->
    AI reconciliation pass (revises the analysis using the human answers as
    authoritative project facts) -> build proposed ProjectProfile FROM THE
    REVISED ANALYSIS -> final review -> [Y] approve / [E] edit / [N] cancel
    -> (only on approval) create .orch/ + register

There is only ever one human questionnaire round: reconciliation never
triggers a second round of questions. Whatever the revised analysis still
lists under `questions` becomes a remaining uncertainty in the final
profile instead (see `run_interactive_initialization`).

All terminal interaction goes through the small `InitIO` protocol rather
than calling `input()`/`print()` directly, so this workflow is fully
testable without a real terminal (tests inject a scripted `InitIO` that
returns canned answers and records everything printed). `ConsoleInitIO` is
the real, interactive default used by the CLI.

Nothing here writes `.orch/` or touches the global registry directly --
that only happens via `orch.project_finalize.finalize_project_initialization`,
called once, only after approval. Reconciliation is a read-only AI call,
exactly like first-pass analysis (see
`orch.project_init.run_reconciliation_with_fallback`): if it fails, this
module returns `InteractiveInitOutcome.RECONCILIATION_FAILED` immediately
and never falls back to the stale, unreconciled original analysis to build
a profile anyway.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Protocol

from orch.config import OrchConfig
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationResult, FinalizationStatus, finalize_project_initialization
from orch.project_init import ProjectInitSession, run_reconciliation_with_fallback
from orch.project_profile import HumanAnswer, ProjectProfile, build_project_profile, render_profile_review
from orch.project_registry import ProjectRegistry
from orch.providers.base import ProjectAnalyzer
from orch.providers.router import ProviderAttempt, RoutedAnalysisResult


class InitIO(Protocol):
    """Everything the interactive init workflow needs from a terminal."""

    def print(self, text: str = "") -> None: ...

    def prompt(self, text: str) -> str: ...


class ConsoleInitIO:
    """Real terminal `InitIO`, backed by `print`/`input`."""

    def print(self, text: str = "") -> None:
        print(text)

    def prompt(self, text: str) -> str:
        return input(text)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Question flow
# ---------------------------------------------------------------------------

_SKIP_INPUTS = frozenset({"s", "skip", "unknown", ""})
_CANCEL_INPUTS = frozenset({"q", "quit", "cancel"})


@dataclass(frozen=True)
class QuestionFlowResult:
    answers: tuple[HumanAnswer, ...]
    cancelled: bool


def run_question_flow(questions: tuple[str, ...], io: InitIO) -> QuestionFlowResult:
    """Ask each of `questions` one at a time; user may answer, skip, or cancel.

    A skipped question is recorded as such (never as a guessed answer). A
    cancellation stops immediately, before any further questions are asked;
    the caller is responsible for treating a cancelled result as "make no
    changes to the target project."
    """
    answers: list[HumanAnswer] = []
    total = len(questions)

    for index, question in enumerate(questions, start=1):
        io.print(f"[{index}/{total}] {question}")
        io.print("")
        io.print("Enter your answer.")
        io.print("[S] Skip / Unknown")
        io.print("[Q] Cancel initialization")
        io.print("")
        raw = io.prompt("> ")
        normalized = raw.strip().lower()

        if normalized in _CANCEL_INPUTS:
            return QuestionFlowResult(answers=tuple(answers), cancelled=True)

        if normalized in _SKIP_INPUTS:
            answers.append(
                HumanAnswer(question=question, answer=None, skipped=True, answered_at=_utc_now_iso())
            )
        else:
            answers.append(
                HumanAnswer(question=question, answer=raw.strip(), skipped=False, answered_at=_utc_now_iso())
            )
        io.print("")

    return QuestionFlowResult(answers=tuple(answers), cancelled=False)


# ---------------------------------------------------------------------------
# Final review approval
# ---------------------------------------------------------------------------


class FinalizeChoice(str, Enum):
    APPROVE = "approve"
    EDIT = "edit"
    CANCEL = "cancel"


_APPROVE_INPUTS = frozenset({"y", "yes"})
_EDIT_INPUTS = frozenset({"e", "edit"})
_CANCEL_REVIEW_INPUTS = frozenset({"n", "no", "cancel", "q"})


def _prompt_finalize_choice(io: InitIO) -> FinalizeChoice:
    io.print("")
    io.print("Create this Orch project profile?")
    io.print("")
    io.print("[Y] Yes")
    io.print("[E] Edit")
    io.print("[N] Cancel")
    io.print("")
    while True:
        raw = io.prompt("> ").strip().lower()
        if raw in _APPROVE_INPUTS:
            return FinalizeChoice.APPROVE
        if raw in _EDIT_INPUTS:
            return FinalizeChoice.EDIT
        if raw in _CANCEL_REVIEW_INPUTS:
            return FinalizeChoice.CANCEL
        io.print("Please enter Y, E, or N.")


# ---------------------------------------------------------------------------
# Edit flow (small, practical -- not a general TUI)
# ---------------------------------------------------------------------------

_EDIT_DONE_INPUTS = frozenset({"0", "done", "d"})


def _prompt_string_list(io: InitIO, label: str) -> tuple[str, ...]:
    io.print(f"Enter {label}, comma-separated (blank to clear):")
    raw = io.prompt("> ")
    items = [item.strip() for item in raw.split(",")]
    return tuple(item for item in items if item)


def run_edit_menu(profile: ProjectProfile, io: InitIO) -> ProjectProfile:
    """Let a human edit a small, fixed set of important profile fields.

    Deliberately does not expose `profile.permissions` -- global mandatory
    safety policy cannot be weakened through this menu because there is no
    option here that touches it.
    """
    while True:
        io.print("")
        io.print("Edit Project Profile")
        io.print("")
        io.print("[1] Project name")
        io.print("[2] Purpose")
        io.print("[3] Test commands")
        io.print("[4] Build commands")
        io.print("[5] Run commands")
        io.print("[6] Remaining uncertainties")
        io.print("[7] Project-specific rules")
        io.print("[8] Project type")
        io.print("[0] Done editing")
        io.print("")
        choice = io.prompt("> ").strip().lower()

        if choice in _EDIT_DONE_INPUTS:
            return profile

        if choice == "1":
            new_value = io.prompt("New project name: ").strip()
            if new_value:
                profile = dataclasses.replace(profile, project_name=new_value)
        elif choice == "2":
            new_value = io.prompt("New purpose: ").strip()
            if new_value:
                profile = dataclasses.replace(profile, purpose=new_value)
        elif choice == "3":
            profile = dataclasses.replace(
                profile, test_commands=_prompt_string_list(io, "test commands")
            )
        elif choice == "4":
            profile = dataclasses.replace(
                profile, build_commands=_prompt_string_list(io, "build commands")
            )
        elif choice == "5":
            profile = dataclasses.replace(
                profile, run_commands=_prompt_string_list(io, "run commands")
            )
        elif choice == "6":
            profile = dataclasses.replace(
                profile, remaining_uncertainties=_prompt_string_list(io, "remaining uncertainties")
            )
        elif choice == "7":
            profile = dataclasses.replace(
                profile, project_rules=_prompt_string_list(io, "project-specific rules")
            )
        elif choice == "8":
            new_value = io.prompt("New project type: ").strip()
            if new_value:
                profile = dataclasses.replace(profile, project_type=new_value)
        else:
            io.print("Unrecognized option.")


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------


class InteractiveInitOutcome(str, Enum):
    FINALIZED = "finalized"
    CANCELLED = "cancelled"
    REGISTRATION_FAILED = "registration_failed"
    RECONCILIATION_FAILED = "reconciliation_failed"


@dataclass(frozen=True)
class InteractiveInitResult:
    outcome: InteractiveInitOutcome
    profile: ProjectProfile | None = None
    orch_dir: Path | None = None
    finalization: FinalizationResult | None = None
    message: str = ""


def _render_reconciliation_failure(routed: RoutedAnalysisResult) -> str:
    """Render a short, human-readable summary of a failed reconciliation pass.

    Mirrors `orch.cli`'s attempt-trail rendering for first-pass analysis
    failures, kept small and local to this module rather than shared, since
    the two failure modes are reported to the user at different points in
    the flow.
    """
    lines = [routed.message]
    for attempt in routed.attempts:
        detail = f"  - {attempt.provider_name}: {attempt.status.value}"
        if attempt.message:
            detail += f" ({attempt.message})"
        lines.append(detail)
    return "\n".join(lines)


def run_interactive_initialization(
    session: ProjectInitSession,
    analysis: ProjectAnalysis,
    analyzer_name: str,
    *,
    io: InitIO | None = None,
    registry: ProjectRegistry | None = None,
    reconciliation_analyzers: list[ProjectAnalyzer] | None = None,
    reconciliation_config: OrchConfig | None = None,
) -> InteractiveInitResult:
    """Run the full post-analysis human workflow for `orch init`.

    Returns without ever touching the target project or the registry if
    the user cancels at any point. Only calls
    `orch.project_finalize.finalize_project_initialization` once, after
    explicit `[Y]` approval at the final review screen.

    `reconciliation_analyzers`, when given, is the analyzer chain (in
    normal configured fallback order -- see
    `orch.project_init.build_provider_chain`) used to run a single AI
    reconciliation pass over the human's answers once the question round
    completes (see `orch.project_init.run_reconciliation_with_fallback`),
    REVISING `analysis` before it becomes the final profile. The provider
    that produced the SUCCESSFUL initial `analysis` (`analyzer_name`) is
    preferred first for reconciliation too, ahead of the normally-configured
    primary -- see `orch.project_init.reorder_analyzers_preferring`; this
    is an ordering preference only; if that provider fails or is
    unavailable during reconciliation, the remaining configured providers
    are tried exactly like any other failure. There is only ever one
    questionnaire round: reconciliation never asks the human more
    questions; whatever the revised analysis still lists under `questions`
    becomes a remaining uncertainty instead.

    This reconciliation step is skipped -- `analysis` is used as-is -- when
    `reconciliation_analyzers` is omitted (`None`), or when every answer in
    the round was skipped. A fully-skipped round contributes no new
    project facts to reconcile, so there is nothing for a second AI pass to
    do; skipping it avoids an unnecessary AI call while remaining correct,
    since a skipped question is preserved as a remaining uncertainty by
    `orch.project_profile.build_project_profile` independently of whether
    reconciliation ran (see the skipped-answer handling below). As soon as
    at least one answer in the round is NOT skipped, reconciliation runs
    and receives every answer from the round -- both answered and skipped
    -- so the AI can see the full context, not just what was answered.
    `reconciliation_analyzers=None` is also how tests that only exercise
    the question/review/edit flow opt out of requiring a reconciliation
    provider. If reconciliation IS attempted and fails, this returns
    `InteractiveInitOutcome.RECONCILIATION_FAILED` immediately, before
    building or reviewing any profile, and never falls back to the stale,
    unreconciled `analysis` to proceed anyway.
    """
    resolved_io = io if io is not None else ConsoleInitIO()

    question_result = run_question_flow(analysis.questions, resolved_io)
    if question_result.cancelled:
        resolved_io.print("")
        resolved_io.print("Initialization cancelled. No changes were made.")
        return InteractiveInitResult(
            outcome=InteractiveInitOutcome.CANCELLED,
            message="Cancelled while answering questions.",
        )

    resolved_analysis = analysis
    post_reconciliation_questions: tuple[str, ...] = ()
    has_new_information = any(not answer.skipped for answer in question_result.answers)
    if reconciliation_analyzers is not None and has_new_information:
        routed = run_reconciliation_with_fallback(
            session,
            analysis,
            question_result.answers,
            analyzers=reconciliation_analyzers,
            config=reconciliation_config,
            preferred_provider_name=analyzer_name,
        )
        if not routed.success or routed.analysis is None:
            resolved_io.print("")
            resolved_io.print("Orch could not reconcile your answers with the AI analysis:")
            resolved_io.print(_render_reconciliation_failure(routed))
            resolved_io.print("")
            resolved_io.print("Initialization cancelled. No changes were made.")
            return InteractiveInitResult(
                outcome=InteractiveInitOutcome.RECONCILIATION_FAILED,
                message=routed.message,
            )
        resolved_analysis = routed.analysis
        # Reconciliation is the only round -- an unresolved question here is
        # never asked again; it becomes a remaining uncertainty instead.
        post_reconciliation_questions = resolved_analysis.questions

    profile = build_project_profile(
        project_name=session.proposed_name,
        project_root=session.snapshot.project_root,
        purpose=resolved_analysis.purpose,
        project_type=resolved_analysis.project_type,
        languages=resolved_analysis.languages,
        frameworks=resolved_analysis.frameworks,
        source_directories=resolved_analysis.source_directories or session.snapshot.source_directories,
        test_directories=resolved_analysis.test_directories or session.snapshot.test_directories,
        entry_points=resolved_analysis.entry_points,
        test_commands=resolved_analysis.test_commands,
        build_commands=resolved_analysis.build_commands,
        run_commands=resolved_analysis.run_commands,
        important_files=resolved_analysis.important_files,
        architectural_notes=resolved_analysis.architectural_notes,
        existing_instructions=resolved_analysis.existing_instructions,
        human_answers=question_result.answers,
        analysis_uncertainties=resolved_analysis.uncertainties + post_reconciliation_questions,
        analysis_warnings=resolved_analysis.warnings,
        snapshot_warnings=session.warnings,
        analyzer_name=analyzer_name,
        analysis_confidence=resolved_analysis.confidence,
    )

    while True:
        resolved_io.print("")
        resolved_io.print(render_profile_review(profile))
        choice = _prompt_finalize_choice(resolved_io)

        if choice == FinalizeChoice.CANCEL:
            resolved_io.print("")
            resolved_io.print("Initialization cancelled. No changes were made.")
            return InteractiveInitResult(
                outcome=InteractiveInitOutcome.CANCELLED,
                profile=profile,
                message="Cancelled at final review.",
            )

        if choice == FinalizeChoice.EDIT:
            profile = run_edit_menu(profile, resolved_io)
            continue

        break  # FinalizeChoice.APPROVE

    finalization = finalize_project_initialization(
        session.identity.root, profile, registry=registry
    )

    if finalization.status == FinalizationStatus.REGISTRATION_FAILED:
        resolved_io.print("")
        resolved_io.print(
            "The Orch project profile was created, but registering the project "
            f"failed: {finalization.error_message}"
        )
        resolved_io.print(f"Profile: {finalization.orch_dir}")
        resolved_io.print("You can repair registry linkage later; the profile itself is valid.")
        return InteractiveInitResult(
            outcome=InteractiveInitOutcome.REGISTRATION_FAILED,
            profile=profile,
            orch_dir=finalization.orch_dir,
            finalization=finalization,
            message=finalization.error_message,
        )

    return InteractiveInitResult(
        outcome=InteractiveInitOutcome.FINALIZED,
        profile=profile,
        orch_dir=finalization.orch_dir,
        finalization=finalization,
    )
