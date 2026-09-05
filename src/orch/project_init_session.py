"""Durable, GUI-ready state for one project-initialization wizard session.

`InitSession` is the single durable record that lets `orch.interactive_init`'s
question/reconciliation/review/edit workflow be driven step-by-step over
HTTP instead of one blocking, `input()`-based function call (see
`orch.project_init_session_service`, which advances this record one step at
a time). Nothing in this module calls an AI provider, writes `.orch/`, or
registers a project -- it only describes where one initialization attempt
currently stands.

Stored OUTSIDE the target project (see `orch.init_session_state`): a
"New Empty Project" session may be created before its directory even
exists, and neither creation mode has an `.orch/` directory yet -- that is
the entire point of this workflow. `project_root` is the one field that
lets a session be resumed against the right target once `.orch/` does
exist.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum

from orch.errors import InitSessionCorruptionError, OrchError
from orch.project_analysis import ProjectAnalysis, parse_project_analysis
from orch.project_profile import HumanAnswer, ProjectProfile, parse_project_profile

INIT_SESSION_SCHEMA_VERSION = 1

CREATION_MODE_EXISTING_FOLDER = "existing_folder"
CREATION_MODE_NEW_EMPTY_PROJECT = "new_empty_project"
_CREATION_MODES: frozenset[str] = frozenset({CREATION_MODE_EXISTING_FOLDER, CREATION_MODE_NEW_EMPTY_PROJECT})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_init_session_id() -> str:
    return uuid.uuid4().hex


class InitSessionStage(str, Enum):
    """Where one GUI initialization session currently stands.

    Mirrors `orch.interactive_init.run_interactive_initialization`'s actual
    steps (question flow -> reconciliation -> profile review -> approve),
    split so each one can be a separate, resumable HTTP request instead of
    one blocking call. `RECONCILING`/`ANALYZING` are transient stages a
    background operation is actively working on (see
    `orch.background_ops`); every other stage is stable and waits on a
    human or is terminal.
    """

    INSPECTING = "inspecting"
    ANALYZING = "analyzing"
    QUESTIONS = "questions"
    RECONCILING = "reconciling"
    PROFILE_REVIEW = "profile_review"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class InitSession:
    """One durable GUI project-initialization attempt.

    `analysis` is the original, first-pass AI analysis; `reconciled_analysis`
    (when reconciliation ran) is the revised analysis `profile_draft` was
    actually built from -- both are kept so a GUI can show what changed.
    `profile_draft` only exists once `stage` reaches `PROFILE_REVIEW` or
    later, and is the ONLY mutable-by-the-human part of this session (via
    `orch.project_init_session_service.update_profile_draft`'s small
    allowlist of fields). `project_id` is set only after `finalize_init_session`
    successfully registers the project.
    """

    session_id: str
    project_root: str
    creation_mode: str
    stage: InitSessionStage
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    analyzer_name: str = ""
    analysis: ProjectAnalysis | None = None
    questions: tuple[str, ...] = ()
    current_question_index: int = 0
    answers: tuple[HumanAnswer, ...] = ()
    reconciled_analysis: ProjectAnalysis | None = None
    profile_draft: ProjectProfile | None = None
    project_id: str | None = None
    error_message: str = ""
    retryable: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": INIT_SESSION_SCHEMA_VERSION,
            "session_id": self.session_id,
            "project_root": self.project_root,
            "creation_mode": self.creation_mode,
            "stage": self.stage.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "analyzer_name": self.analyzer_name,
            "analysis": self.analysis.to_dict() if self.analysis is not None else None,
            "questions": list(self.questions),
            "current_question_index": self.current_question_index,
            "answers": [a.to_dict() for a in self.answers],
            "reconciled_analysis": (
                self.reconciled_analysis.to_dict() if self.reconciled_analysis is not None else None
            ),
            "profile_draft": self.profile_draft.to_dict() if self.profile_draft is not None else None,
            "project_id": self.project_id,
            "error_message": self.error_message,
            "retryable": self.retryable,
        }

    @staticmethod
    def from_dict(data: object) -> "InitSession":
        if not isinstance(data, dict):
            raise InitSessionCorruptionError(f"Malformed init session data: {data!r}")
        try:
            schema_version = data.get("schema_version", INIT_SESSION_SCHEMA_VERSION)
            if schema_version != INIT_SESSION_SCHEMA_VERSION:
                raise ValueError(f"Unsupported init session schema_version: {schema_version!r}")

            creation_mode = str(data["creation_mode"])
            if creation_mode not in _CREATION_MODES:
                raise ValueError(f"Unknown creation_mode: {creation_mode!r}")

            project_root = str(data["project_root"])
            stage = InitSessionStage(data["stage"])

            analysis_raw = data.get("analysis")
            analysis = parse_project_analysis(analysis_raw) if analysis_raw is not None else None

            reconciled_raw = data.get("reconciled_analysis")
            reconciled_analysis = (
                parse_project_analysis(reconciled_raw) if reconciled_raw is not None else None
            )

            answers_raw = data.get("answers", [])
            if not isinstance(answers_raw, list):
                raise ValueError("'answers' must be a list.")
            answers = tuple(HumanAnswer.from_dict(entry) for entry in answers_raw)

            questions_raw = data.get("questions", [])
            if not isinstance(questions_raw, list) or not all(isinstance(q, str) for q in questions_raw):
                raise ValueError("'questions' must be a list of strings.")

            profile_raw = data.get("profile_draft")
            profile_draft = (
                parse_project_profile(profile_raw, project_root=project_root)
                if profile_raw is not None
                else None
            )

            project_id = data.get("project_id")
            if project_id is not None and not isinstance(project_id, str):
                raise ValueError("'project_id' must be a string or null.")

            return InitSession(
                session_id=str(data["session_id"]),
                project_root=project_root,
                creation_mode=creation_mode,
                stage=stage,
                created_at=str(data["created_at"]),
                updated_at=str(data["updated_at"]),
                analyzer_name=str(data.get("analyzer_name", "")),
                analysis=analysis,
                questions=tuple(questions_raw),
                current_question_index=int(data.get("current_question_index", 0)),
                answers=answers,
                reconciled_analysis=reconciled_analysis,
                profile_draft=profile_draft,
                project_id=project_id,
                error_message=str(data.get("error_message", "")),
                retryable=bool(data.get("retryable", False)),
            )
        except (KeyError, ValueError, TypeError, OrchError) as exc:
            raise InitSessionCorruptionError(f"Saved init session is not valid: {exc}") from exc
