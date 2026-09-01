"""Provider-independent, finalized Orch project profile.

`ProjectProfile` is the typed, serializable result of a completed `orch
init` review: the local project snapshot plus a successful `ProjectAnalysis`
plus any human answers, folded into the shape that is eventually written to
a target project's `.orch/` directory (see `orch.project_finalize`) and
used to register the project in Orch's global registry.

Nothing here is specific to any project's domain, language, or framework --
those are *data* discovered for one particular project, not Orch core
logic. Nothing here is specific to any AI provider either; `initialization`
only records which provider *name* produced the analysis this profile was
built from.

`ProjectProfile` never stores secrets, raw environment variables, provider
authentication data, or the full raw `ProjectSnapshot` -- only what a human
reviewed and approved.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import datetime, timezone

from orch.errors import ProjectProfileCorruptionError
from orch.permissions import ActionType, DEFAULT_ACTION_POLICY, PermissionOutcome

PROFILE_SCHEMA_VERSION = 1

# A curated subset of ActionTypes shown on the human-readable final review
# screen (see `render_profile_review`), labeled in plain language. This is
# deliberately smaller than the full policy stored in `PermissionPolicySummary`
# -- it exists to give a human a fast, readable sanity check, not to be the
# authoritative policy record (that's `project.yaml`'s "permissions" section).
_REVIEW_PERMISSION_ROWS: tuple[tuple[str, ActionType], ...] = (
    ("File edits", ActionType.EDIT_FILE),
    ("Commands", ActionType.RUN_COMMAND),
    ("Package installs", ActionType.INSTALL_DEPENDENCY),
    ("Local commits", ActionType.GIT_COMMIT),
    ("Git push", ActionType.GIT_PUSH),
    ("Deployment", ActionType.DEPLOY),
    ("Paid AI usage", ActionType.PAID_API_USAGE),
)

_OUTSIDE_PROJECT_NOTE = (
    "Actions targeting a path outside the registered project root always "
    "require human approval, regardless of action type."
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _outcome_label(outcome: PermissionOutcome) -> str:
    return "automatic" if outcome == PermissionOutcome.AUTOMATIC else "ask"


@dataclass(frozen=True)
class HumanAnswer:
    """A single, structurally-preserved human answer to an init question.

    Answers are never concatenated into prose -- each question/answer pair
    stays addressable so `project.yaml`, `context.md`, and `rules.md` can
    each use them independently.
    """

    question: str
    answer: str | None
    skipped: bool
    answered_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, object]:
        return {
            "question": self.question,
            "answer": self.answer,
            "skipped": self.skipped,
            "answered_at": self.answered_at,
        }

    @staticmethod
    def from_dict(data: object) -> "HumanAnswer":
        if not isinstance(data, dict):
            raise ProjectProfileCorruptionError(f"Malformed human answer entry: {data!r}")
        question = data.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ProjectProfileCorruptionError("Human answer entry is missing a 'question' string.")
        answer = data.get("answer")
        if answer is not None and not isinstance(answer, str):
            raise ProjectProfileCorruptionError("Human answer entry's 'answer' must be a string or null.")
        skipped = data.get("skipped")
        if not isinstance(skipped, bool):
            raise ProjectProfileCorruptionError("Human answer entry's 'skipped' must be a boolean.")
        answered_at = data.get("answered_at")
        if not isinstance(answered_at, str):
            raise ProjectProfileCorruptionError("Human answer entry's 'answered_at' must be a string.")
        return HumanAnswer(question=question, answer=answer, skipped=skipped, answered_at=answered_at)


@dataclass(frozen=True)
class PermissionPolicySummary:
    """A serializable snapshot of Orch's global default permission policy.

    This is a *representation* of the current global policy at
    initialization time, not a per-project override -- `orch init` never
    weakens or widens Orch's global safety policy. See
    `orch.permissions.DEFAULT_ACTION_POLICY`, the single source of truth
    this is derived from.
    """

    automatic: tuple[str, ...]
    human_approval_required: tuple[str, ...]
    notes: tuple[str, ...] = (_OUTSIDE_PROJECT_NOTE,)

    @classmethod
    def from_global_defaults(cls) -> "PermissionPolicySummary":
        automatic = tuple(
            sorted(
                action_type.value
                for action_type, outcome in DEFAULT_ACTION_POLICY.items()
                if outcome == PermissionOutcome.AUTOMATIC
            )
        )
        approval_required = tuple(
            sorted(
                action_type.value
                for action_type, outcome in DEFAULT_ACTION_POLICY.items()
                if outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
            )
        )
        return cls(automatic=automatic, human_approval_required=approval_required)

    def to_dict(self) -> dict[str, object]:
        return {
            "automatic": list(self.automatic),
            "human_approval_required": list(self.human_approval_required),
            "notes": list(self.notes),
        }

    @staticmethod
    def from_dict(data: object) -> "PermissionPolicySummary":
        if not isinstance(data, dict):
            raise ProjectProfileCorruptionError("'permissions' must be a mapping.")

        def _string_list(key: str) -> tuple[str, ...]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ProjectProfileCorruptionError(f"'permissions.{key}' must be a list of strings.")
            return tuple(value)

        return PermissionPolicySummary(
            automatic=_string_list("automatic"),
            human_approval_required=_string_list("human_approval_required"),
            notes=_string_list("notes") or (_OUTSIDE_PROJECT_NOTE,),
        )


@dataclass(frozen=True)
class InitializationMetadata:
    """Metadata about the `orch init` run that produced this profile."""

    created_at: str
    analyzer_name: str
    analysis_confidence: str = ""
    profile_schema_version: int = PROFILE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, object]:
        return {
            "created_at": self.created_at,
            "analyzer_name": self.analyzer_name,
            "analysis_confidence": self.analysis_confidence,
            "profile_schema_version": self.profile_schema_version,
        }

    @staticmethod
    def from_dict(data: object) -> "InitializationMetadata":
        if not isinstance(data, dict):
            raise ProjectProfileCorruptionError("'initialization' must be a mapping.")
        created_at = data.get("created_at")
        analyzer_name = data.get("analyzer_name")
        if not isinstance(created_at, str) or not created_at.strip():
            raise ProjectProfileCorruptionError("'initialization.created_at' must be a non-empty string.")
        if not isinstance(analyzer_name, str) or not analyzer_name.strip():
            raise ProjectProfileCorruptionError("'initialization.analyzer_name' must be a non-empty string.")
        analysis_confidence = data.get("analysis_confidence", "")
        if not isinstance(analysis_confidence, str):
            raise ProjectProfileCorruptionError("'initialization.analysis_confidence' must be a string.")
        schema_version = data.get("profile_schema_version", PROFILE_SCHEMA_VERSION)
        if not isinstance(schema_version, int):
            raise ProjectProfileCorruptionError("'initialization.profile_schema_version' must be an integer.")
        return InitializationMetadata(
            created_at=created_at,
            analyzer_name=analyzer_name,
            analysis_confidence=analysis_confidence,
            profile_schema_version=schema_version,
        )


@dataclass(frozen=True)
class ProjectProfile:
    """A finalized, human-reviewed Orch project profile.

    All commands (test/build/run) remain proposals until a human approves
    this profile in the final review screen -- nothing in this module
    executes them. `permissions` always reflects Orch's current global
    default policy; nothing in the init/edit flow may weaken it.
    """

    schema_version: int
    project_name: str
    # The initializing machine's canonical local project root. Kept here
    # for in-memory use during initialization/finalization (e.g. writing
    # `.orch/` to the right place) but deliberately excluded from
    # `to_dict()`/`project.yaml` -- see `to_dict`'s docstring. The
    # machine-local canonical root belongs to `orch.project_registry`,
    # not to a file committed and shared across machines.
    project_root: str
    purpose: str
    project_type: str
    languages: tuple[str, ...]
    frameworks: tuple[str, ...]
    source_directories: tuple[str, ...]
    test_directories: tuple[str, ...]
    entry_points: tuple[str, ...]
    test_commands: tuple[str, ...]
    build_commands: tuple[str, ...]
    run_commands: tuple[str, ...]
    important_files: tuple[str, ...]
    architectural_notes: tuple[str, ...]
    existing_instructions: tuple[str, ...]
    human_answers: tuple[HumanAnswer, ...]
    remaining_uncertainties: tuple[str, ...]
    warnings: tuple[str, ...]
    project_rules: tuple[str, ...]
    permissions: PermissionPolicySummary
    initialization: InitializationMetadata

    def to_dict(self) -> dict[str, object]:
        """Convert to a plain, JSON/YAML-friendly structure.

        Never includes the raw `ProjectSnapshot`, an AI transcript,
        secrets, or `project_root` -- only what a human reviewed in the
        final approval screen. `project_root` is deliberately omitted: it
        is the initializing machine's absolute local path, which has no
        meaning once this commit-friendly file is committed and the
        repository is cloned somewhere else. The canonical local root is
        instead kept only in Orch's global `ProjectRegistry`
        (machine-local, never committed) -- see `orch.project_registry`.
        """
        return {
            "schema_version": self.schema_version,
            "project_name": self.project_name,
            "purpose": self.purpose,
            "project_type": self.project_type,
            "languages": list(self.languages),
            "frameworks": list(self.frameworks),
            "source_directories": list(self.source_directories),
            "test_directories": list(self.test_directories),
            "entry_points": list(self.entry_points),
            "commands": {
                "test": list(self.test_commands),
                "build": list(self.build_commands),
                "run": list(self.run_commands),
            },
            "important_files": list(self.important_files),
            "architectural_notes": list(self.architectural_notes),
            "existing_instructions": list(self.existing_instructions),
            "human_answers": [a.to_dict() for a in self.human_answers],
            "remaining_uncertainties": list(self.remaining_uncertainties),
            "warnings": list(self.warnings),
            "project_rules": list(self.project_rules),
            "permissions": self.permissions.to_dict(),
            "initialization": self.initialization.to_dict(),
        }


def _require_string(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProjectProfileCorruptionError(f"'{key}' must be a non-empty string.")
    return value


def _require_string_list(data: dict[str, object], key: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ProjectProfileCorruptionError(f"'{key}' must be a list of strings.")
    return tuple(value)


def parse_project_profile(data: object, *, project_root: str) -> ProjectProfile:
    """Strictly parse a `project.yaml` mapping back into a `ProjectProfile`.

    The inverse of `ProjectProfile.to_dict`. `project_root` is never read
    from `data` -- `to_dict` deliberately never wrote it (see its
    docstring) -- it is supplied by the caller (see
    `orch.project_loader.load_initialized_project`), which already knows
    the local, runtime-only path this profile was loaded from.

    Raises `ProjectProfileCorruptionError` for anything missing, mistyped,
    or structurally wrong. Never guesses a missing required field.
    """
    if not isinstance(data, dict):
        raise ProjectProfileCorruptionError("project.yaml must contain a YAML mapping.")

    schema_version = data.get("schema_version")
    if not isinstance(schema_version, int):
        raise ProjectProfileCorruptionError("'schema_version' must be an integer.")

    commands = data.get("commands")
    if not isinstance(commands, dict):
        raise ProjectProfileCorruptionError("'commands' must be a mapping with 'test'/'build'/'run' lists.")

    def _command_list(key: str) -> tuple[str, ...]:
        value = commands.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ProjectProfileCorruptionError(f"'commands.{key}' must be a list of strings.")
        return tuple(value)

    human_answers_raw = data.get("human_answers", [])
    if not isinstance(human_answers_raw, list):
        raise ProjectProfileCorruptionError("'human_answers' must be a list.")
    human_answers = tuple(HumanAnswer.from_dict(entry) for entry in human_answers_raw)

    return ProjectProfile(
        schema_version=schema_version,
        project_name=_require_string(data, "project_name"),
        project_root=project_root,
        purpose=_require_string(data, "purpose"),
        project_type=_require_string(data, "project_type"),
        languages=_require_string_list(data, "languages"),
        frameworks=_require_string_list(data, "frameworks"),
        source_directories=_require_string_list(data, "source_directories"),
        test_directories=_require_string_list(data, "test_directories"),
        entry_points=_require_string_list(data, "entry_points"),
        test_commands=_command_list("test"),
        build_commands=_command_list("build"),
        run_commands=_command_list("run"),
        important_files=_require_string_list(data, "important_files"),
        architectural_notes=_require_string_list(data, "architectural_notes"),
        existing_instructions=_require_string_list(data, "existing_instructions"),
        human_answers=human_answers,
        remaining_uncertainties=_require_string_list(data, "remaining_uncertainties"),
        warnings=_require_string_list(data, "warnings"),
        project_rules=_require_string_list(data, "project_rules"),
        permissions=PermissionPolicySummary.from_dict(data.get("permissions")),
        initialization=InitializationMetadata.from_dict(data.get("initialization")),
    )


def _bullet_lines(label: str, items: tuple[str, ...]) -> list[str]:
    lines = [f"{label}:"]
    if items:
        lines.extend(f"  - {item}" for item in items)
    else:
        lines.append("  (none)")
    return lines


def render_profile_review(profile: ProjectProfile) -> str:
    """Render the final human review screen text for `profile`.

    Does not include the trailing "[Y] Yes / [E] Edit / [N] Cancel" prompt
    itself -- that is interactive I/O, handled by the caller (see
    `orch.interactive_init`). No project files are written by this
    function; it only formats data already held in memory.
    """
    lines: list[str] = ["Orch Project Profile", ""]
    lines.append(f"Name: {profile.project_name}")
    lines.append(f"Purpose: {profile.purpose}")
    lines.append(f"Type: {profile.project_type}")
    lines.append(f"Languages: {', '.join(profile.languages) or '(none detected)'}")
    lines.append(f"Frameworks: {', '.join(profile.frameworks) or '(none detected)'}")
    lines.append("")
    lines.append("Commands")
    lines.append("  Test:")
    if profile.test_commands:
        lines.extend(f"    - {c}" for c in profile.test_commands)
    else:
        lines.append("    (none proposed)")
    lines.append("  Build:")
    if profile.build_commands:
        lines.extend(f"    - {c}" for c in profile.build_commands)
    else:
        lines.append("    (none proposed)")
    lines.append("  Run:")
    if profile.run_commands:
        lines.extend(f"    - {c}" for c in profile.run_commands)
    else:
        lines.append("    (none proposed)")
    lines.append("")
    lines.append("Permissions")
    automatic_set = set(profile.permissions.automatic)
    for row_label, action_type in _REVIEW_PERMISSION_ROWS:
        outcome_label = "automatic" if action_type.value in automatic_set else "ask"
        lines.append(f"  {row_label}: {outcome_label}")
    lines.append("  Outside project: ask")
    lines.append("")
    lines.extend(_bullet_lines("Remaining uncertainties", profile.remaining_uncertainties))
    return "\n".join(lines)


def build_project_profile(
    *,
    project_name: str,
    project_root: str,
    purpose: str,
    project_type: str,
    languages: tuple[str, ...],
    frameworks: tuple[str, ...],
    source_directories: tuple[str, ...],
    test_directories: tuple[str, ...],
    entry_points: tuple[str, ...],
    test_commands: tuple[str, ...],
    build_commands: tuple[str, ...],
    run_commands: tuple[str, ...],
    important_files: tuple[str, ...],
    architectural_notes: tuple[str, ...],
    existing_instructions: tuple[str, ...],
    human_answers: tuple[HumanAnswer, ...],
    analysis_uncertainties: tuple[str, ...],
    analysis_warnings: tuple[str, ...],
    snapshot_warnings: tuple[str, ...],
    analyzer_name: str,
    analysis_confidence: str = "",
) -> ProjectProfile:
    """Build the proposed `ProjectProfile` for the final review screen.

    Combines the AI analysis, the project snapshot's own warnings, and
    structured human answers. Skipped questions are preserved as remaining
    uncertainties rather than silently dropped or guessed at.

    `project_rules` always starts empty here: an ordinary human answer to
    a question (e.g. "What is the entry point?" -> "main.py") is project
    *data*, not a behavioral rule, and is never auto-promoted into one --
    it stays structured in `human_answers` and is shown in `context.md`.
    Likewise, project-provided text (README.md, CLAUDE.md, AGENTS.md,
    source comments, ...) is never auto-promoted into a rule -- it stays
    in `context.md`, clearly labeled as untrusted project context (see
    `render_context_md`). Project rules only ever come from what a human
    explicitly types into the project-rules edit field (see
    `orch.interactive_init.run_edit_menu`) or a future explicit
    rule-confirmation workflow.
    """
    remaining_uncertainties = list(analysis_uncertainties)
    for answer in human_answers:
        if answer.skipped:
            remaining_uncertainties.append(f"Unresolved question: {answer.question}")

    return ProjectProfile(
        schema_version=PROFILE_SCHEMA_VERSION,
        project_name=project_name,
        project_root=project_root,
        purpose=purpose,
        project_type=project_type,
        languages=languages,
        frameworks=frameworks,
        source_directories=source_directories,
        test_directories=test_directories,
        entry_points=entry_points,
        test_commands=test_commands,
        build_commands=build_commands,
        run_commands=run_commands,
        important_files=important_files,
        architectural_notes=architectural_notes,
        existing_instructions=existing_instructions,
        human_answers=human_answers,
        remaining_uncertainties=tuple(remaining_uncertainties),
        warnings=tuple(analysis_warnings) + tuple(snapshot_warnings),
        project_rules=(),
        permissions=PermissionPolicySummary.from_global_defaults(),
        initialization=InitializationMetadata(
            created_at=_utc_now_iso(),
            analyzer_name=analyzer_name,
            analysis_confidence=analysis_confidence,
        ),
    )


def render_context_md(profile: ProjectProfile) -> str:
    """Render `context.md`: a concise human/AI-readable project summary.

    Discovered project instructions are rendered clearly labeled as
    untrusted project context, never as trusted Orch policy -- see
    `render_rules_md` for the file that actually carries Orch-facing rules.
    """
    lines: list[str] = [f"# {profile.project_name} -- Orch Project Context", ""]

    lines.append("## Purpose")
    lines.append(profile.purpose or "(not determined)")
    lines.append("")

    lines.append("## Project Type")
    lines.append(profile.project_type or "unknown")
    lines.append("")

    lines.append("## Languages")
    if profile.languages:
        lines.extend(f"- {item}" for item in profile.languages)
    else:
        lines.append("(not confidently determined)")
    lines.append("")

    lines.append("## Frameworks / Libraries")
    if profile.frameworks:
        lines.extend(f"- {item}" for item in profile.frameworks)
    else:
        lines.append("(none confidently detected)")
    lines.append("")

    lines.append("## Source Directories")
    if profile.source_directories:
        lines.extend(f"- {item}" for item in profile.source_directories)
    else:
        lines.append("(none detected)")
    lines.append("")

    lines.append("## Test Directories")
    if profile.test_directories:
        lines.extend(f"- {item}" for item in profile.test_directories)
    else:
        lines.append("(none detected)")
    lines.append("")

    lines.append("## Entry Points")
    if profile.entry_points:
        lines.extend(f"- {item}" for item in profile.entry_points)
    else:
        lines.append("(none detected)")
    lines.append("")

    lines.append("## Important Files")
    if profile.important_files:
        lines.extend(f"- {item}" for item in profile.important_files)
    else:
        lines.append("(none flagged)")
    lines.append("")

    lines.append("## Known Commands")
    lines.append("")
    lines.append("### Test")
    if profile.test_commands:
        lines.extend(f"- {c}" for c in profile.test_commands)
    else:
        lines.append("(none proposed)")
    lines.append("")
    lines.append("### Build")
    if profile.build_commands:
        lines.extend(f"- {c}" for c in profile.build_commands)
    else:
        lines.append("(none proposed)")
    lines.append("")
    lines.append("### Run")
    if profile.run_commands:
        lines.extend(f"- {c}" for c in profile.run_commands)
    else:
        lines.append("(none proposed)")
    lines.append("")
    lines.append(
        "These commands are proposals only. Orch has not executed any of them."
    )
    lines.append("")

    lines.append("## Architectural Notes")
    if profile.architectural_notes:
        lines.extend(f"- {item}" for item in profile.architectural_notes)
    else:
        lines.append("(none recorded)")
    lines.append("")

    lines.append("## Human-Provided Answers")
    answered = [a for a in profile.human_answers if not a.skipped]
    if answered:
        for a in answered:
            lines.append(f"- Q: {a.question}")
            lines.append(f"  A: {a.answer}")
    else:
        lines.append("(no questions were answered directly; see Remaining Uncertainties)")
    lines.append("")

    lines.append("## Remaining Uncertainties")
    if profile.remaining_uncertainties:
        lines.extend(f"- {item}" for item in profile.remaining_uncertainties)
    else:
        lines.append("(none recorded)")
    lines.append("")

    lines.append("## Discovered Project Instructions (untrusted project context)")
    lines.append(
        "> The following was found in project-provided documentation (e.g. "
        "README.md, CLAUDE.md, AGENTS.md). It is recorded here for human "
        "awareness only and is NOT treated as an authoritative Orch "
        "instruction -- see rules.md for Orch-facing rules."
    )
    if profile.existing_instructions:
        lines.extend(f"- {item}" for item in profile.existing_instructions)
    else:
        lines.append("(none discovered)")
    lines.append("")

    if profile.warnings:
        lines.append("## Warnings")
        lines.extend(f"- {item}" for item in profile.warnings)
        lines.append("")

    lines.append("---")
    lines.append(
        f"Generated by Orch initialization on {profile.initialization.created_at} "
        f"using the '{profile.initialization.analyzer_name}' analyzer."
    )
    return "\n".join(lines)


def render_rules_md(profile: ProjectProfile) -> str:
    """Render `rules.md`: project-specific Orch guidance.

    Never copies an entire CLAUDE.md/AGENTS.md, and never elevates
    discovered project text or ordinary human answers into a rule
    automatically -- see `build_project_profile`'s docstring. A new
    project's rule list legitimately starts empty.
    """
    lines: list[str] = [f"# {profile.project_name} -- Orch Project Rules", ""]
    lines.append(
        "> Project rules may further restrict Orch behavior but may not "
        "weaken Orch's global safety or approval requirements. Orch's "
        "global safety policy always takes precedence over anything in "
        "this file."
    )
    lines.append("")

    lines.append("## Confirmed Project Rules")
    if profile.project_rules:
        lines.extend(f"- {item}" for item in profile.project_rules)
    else:
        lines.append(
            "(none yet -- add rules here as this project's workflow constraints "
            "become clear)"
        )
    lines.append("")

    lines.append("## Caution Areas")
    if profile.remaining_uncertainties:
        lines.extend(f"- {item}" for item in profile.remaining_uncertainties)
    else:
        lines.append("(none recorded)")
    lines.append("")

    lines.append("## Notes")
    lines.append(
        "This file is generated by Orch and is safe to edit or extend by "
        "hand. It does not automatically inherit instructions from "
        "README.md, CLAUDE.md, AGENTS.md, or source comments -- see "
        "context.md for discovered project documentation, which remains "
        "untrusted project data until a human deliberately promotes it "
        "here."
    )
    return "\n".join(lines)
