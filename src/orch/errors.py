"""Controlled, user-facing exceptions for Orch.

These are raised for ordinary, expected failure conditions (bad paths,
already-initialized projects, corrupted local state) so that callers such as
the CLI can present a clean message instead of a raw traceback. They are not
meant to cover programming errors -- those should still raise normally.
"""

from __future__ import annotations


class OrchError(Exception):
    """Base class for all controlled Orch errors."""


class ProjectPathNotFoundError(OrchError):
    """The given project path does not exist."""


class ProjectPathNotADirectoryError(OrchError):
    """The given project path exists but is not a directory."""


class ProjectAlreadyInitializedError(OrchError):
    """The target project already has an `.orch/` directory."""


class RegistryCorruptionError(OrchError):
    """The global project registry could not be read as valid Orch data."""


class ProviderError(OrchError):
    """Base class for controlled AI-provider integration errors.

    Ordinary, expected provider conditions (not installed, not
    authenticated, usage-limited, timed out, invalid response) are
    represented as data -- a `ProviderStatus` on an `AnalysisResponse` --
    rather than raised as exceptions. The exceptions below are for
    programmer/config-level problems instead (an unknown provider name, a
    snapshot too large to send, a malformed structured response the caller
    asked to have parsed directly).
    """


class ProviderNotImplementedError(ProviderError):
    """The requested provider/analyzer name has no implementation yet."""


class SnapshotTooLargeForAnalysisError(ProviderError):
    """The serialized project snapshot exceeds the maximum size allowed for AI analysis."""


class InvalidAnalysisResponseError(ProviderError):
    """A provider's structured project-analysis response was missing or malformed fields."""


class ConfigError(OrchError):
    """Orch's runtime configuration (config/global.yaml or an injected override) is invalid."""


class ProjectProfileWriteError(OrchError):
    """Writing a finalized project profile's `.orch/` directory failed.

    Raised only for the write phase itself (see `orch.project_finalize`).
    When this is raised, no `.orch/` directory was left behind and the
    project was not registered.
    """


class ProjectNotInitializedError(OrchError):
    """The target project has no `.orch/project.yaml` to load.

    Raised by `orch.project_loader.load_initialized_project`. Callers must
    tell the user to run `orch init` themselves -- Orch never runs `orch
    init` automatically on a command's behalf.
    """


class ProjectProfileCorruptionError(OrchError):
    """`.orch/project.yaml` exists but is not valid, readable Orch data.

    Covers unreadable files, invalid YAML, a non-mapping document, and a
    mapping missing/mistyping a required `ProjectProfile` field. Never
    guessed around -- see `orch.project_loader` and
    `orch.project_profile.parse_project_profile`.
    """


class UnsupportedProfileSchemaVersionError(OrchError):
    """`.orch/project.yaml`'s `schema_version` is not one this Orch version supports."""


class InvalidPlanResponseError(ProviderError):
    """A provider's structured task-plan response was missing or malformed fields.

    Also raised when a `PlanStep.proposed_action_type` is not a known
    `orch.permissions.ActionType` value, or when `depends_on` references a
    `step_id` that does not exist in the same plan -- an unknown action
    type must never be silently treated as safe, and a plan with a broken
    dependency reference is not well-formed. Mirrors
    `InvalidAnalysisResponseError`'s role for `ProjectAnalysis`.
    """


class PlanStateCorruptionError(OrchError):
    """A saved `.orch/state/plans/<plan_id>.json` is not valid, loadable Orch data.

    Covers unreadable files, invalid JSON, a non-mapping document, an
    unsupported/missing `schema_version`, a missing/mistyped required
    field, or any field outside the closed schema `orch.plan_loader`
    recognizes. Raised instead of a raw traceback so a corrupt plan file
    is reported cleanly and -- critically -- never treated as executable;
    see `orch.plan_loader`.
    """


class PlanNotFoundError(OrchError):
    """No saved plan with the requested ID exists under `.orch/state/plans/`."""


class RunStateCorruptionError(OrchError):
    """A saved `.orch/state/runs/<run_id>.json` is not valid, loadable Orch data.

    Mirrors `PlanStateCorruptionError` for run records; see
    `orch.run_loader`.
    """


class RunNotFoundError(OrchError):
    """No saved run with the requested ID exists under `.orch/state/runs/`."""


class RunStateWriteError(OrchError):
    """Saving a run's local state file failed."""


class RunNotEligibleError(OrchError):
    """A `RunRecord` could not be created because `ExecutionPreflight` was not eligible.

    Raised by `orch.run_creation.create_run_from_plan` -- see
    `orch.execution_preflight.ExecutionPreflight.blocking_reasons` for why.
    A `RunRecord` must never be fabricated for an ineligible plan.
    """


class InvalidRunTransitionError(OrchError):
    """An attempted `RunStatus`/`StepStatus` transition is not allowed.

    See `orch.run_model`'s transition tables -- e.g. `succeeded -> running`
    or `cancelled -> succeeded` are never valid, regardless of caller.
    """


class InvalidCommandSpecError(OrchError):
    """A `CommandSpec` (or its raw JSON) is malformed or unsafe.

    Covers an empty `argv`, a non-string `argv` entry, an absolute or
    `..`-escaping `cwd`, or an unrecognized field. See
    `orch.command_spec`.
    """


class InvalidManagerDecisionError(ProviderError):
    """A manager provider's structured `ManagerDecision` response was
    missing or malformed fields, or used an unrecognized `decision_type`.

    Also raised when a `DELEGATE_TASK` decision is missing a required
    field (`task_id`/`objective`/`instructions`), a `NEEDS_HUMAN_INPUT`
    decision has no questions, or a `CANNOT_PROCEED` decision has no
    reason -- an incomplete decision of a given type is exactly as unsafe
    to act on as a missing field, and must never be guessed around. See
    `orch.manager_decision`.
    """


class OrchestrationNotFoundError(OrchError):
    """No saved orchestration session with the requested ID exists under
    `.orch/state/orchestrations/`."""


class OrchestrationStateCorruptionError(OrchError):
    """A saved `.orch/state/orchestrations/<orchestration_id>.json` is not
    valid, loadable Orch data.

    Mirrors `RunStateCorruptionError`/`PlanStateCorruptionError` for
    orchestration sessions; see `orch.orchestration_session`.
    """


class OrchestrationStateWriteError(OrchError):
    """Saving an orchestration session's local state file failed."""


class OrchestrationClaimHeldError(OrchError):
    """A brand-new `orch orchestrate` could not acquire the project-wide
    operation claim (some other `orch recover`/`approve`/`reject`/`resume`/
    `orchestrate-resume`/`orchestrate-answer`/`orchestrate` already holds
    it).

    Raised BEFORE any `OrchestrationSession` is created -- see
    `orch.orchestrator.run_orchestration_cycle`'s "ORCHESTRATION-SESSION
    CONCURRENCY CLAIM": a fresh orchestration attempt must never persist a
    session claiming `RUNNING` when no driver actually acquired ownership
    or did any work. A caller should tell the user to retry shortly.
    """


class InvalidStageManagerDecisionError(ProviderError):
    """A manager provider's structured `StageManagerDecision` response was
    missing or malformed fields, or used an unrecognized `decision_type`.

    Mirrors `InvalidManagerDecisionError` exactly, for the stage-scoped
    decision schema -- see `orch.stage_decision`. Critically, this is also
    what is raised if a provider tries to respond with `"goal_complete"`
    or `"project_complete"`: neither is a recognized `decision_type` in
    this schema.
    """


class RoadmapNotFoundError(OrchError):
    """The target project has no `.orch/roadmap.yaml` to load.

    Raised by `orch.roadmap_loader.load_roadmap_definition`. Orch never
    generates this file itself -- a human must author/commit it before any
    `orch roadmap *` command can run.
    """


class InvalidRoadmapDefinitionError(OrchError):
    """`.orch/roadmap.yaml` exists but is not valid, strictly-schemed roadmap data.

    Covers unreadable files, invalid YAML, a non-mapping document, a
    missing/mistyped required field, an out-of-bounds text/list field, a
    duplicate or malformed `stage_id`, an empty stage list, or any field
    outside the closed schema. See `orch.roadmap_model`.
    """


class RoadmapStateCorruptionError(OrchError):
    """A saved `.orch/state/roadmaps/<roadmap_run_id>.json` is not valid,
    loadable Orch data.

    Mirrors `OrchestrationStateCorruptionError` for roadmap run state; see
    `orch.roadmap_state`.
    """


class RoadmapStateWriteError(OrchError):
    """Saving a roadmap run's local state file failed."""


class RoadmapRunNotFoundError(OrchError):
    """No saved roadmap run with the requested ID exists under
    `.orch/state/roadmaps/`."""


class RoadmapFingerprintMismatchError(OrchError):
    """`.orch/roadmap.yaml` has changed since this roadmap run started.

    Raised by `orch.roadmap_orchestrator.resume_roadmap_run` -- see
    `orch.roadmap_model.roadmap_fingerprint`. A roadmap run's stage
    indices/ids are only ever meaningful relative to the EXACT roadmap
    definition it started with; Orch never silently reinterprets them
    against an edited roadmap. A human must either revert the edit or
    start a new roadmap run.
    """


class RoadmapClaimHeldError(OrchError):
    """A brand-new `orch roadmap start`/`resume` could not acquire the
    project-wide operation claim (some other `orch recover`/`approve`/
    `reject`/`resume`/`orchestrate*`/`roadmap start`/`roadmap resume`
    already holds it).

    Mirrors `OrchestrationClaimHeldError` exactly, at roadmap granularity
    -- see `orch.roadmap_orchestrator`'s claim-ownership design.
    """


class InvalidProjectLocationError(OrchError):
    """A requested "New Empty Project" parent location or project name is unsafe.

    Covers a missing/non-directory parent, an empty/unsafe project name
    (path separators, `..`, a reserved Windows device name, control
    characters), a resulting path that would escape the parent, or a
    resulting path that resolves onto a denylisted system location. Raised
    by `orch.project_directory_service.validate_new_project_location`
    before anything touches disk -- see that module's docstring.
    """


class ProjectDirectoryConflictError(OrchError):
    """A "New Empty Project" target directory already exists and is not usable.

    Raised when the target path exists but is not a directory, or is a
    non-empty directory -- Orch never writes into a location that might
    already hold unrelated user content. See
    `orch.project_directory_service.create_project_directory`.
    """


class BrowseLocationNotFoundError(OrchError):
    """A requested filesystem-browser `location_id` is not one of the
    safe, logical roots currently on offer.

    See `orch.project_location_service.list_locations` -- the GUI's
    directory browser only ever exposes a few named locations (Home,
    Projects, Desktop, Documents), never an arbitrary absolute path.
    """


class BrowseOutOfBoundsError(OrchError):
    """A requested filesystem-browser `relative_path` is unsafe.

    Covers an absolute-looking path, a `..` segment, or a resolved target
    that (via a symlink or any other means) would land outside its
    location's root. Fails closed -- see
    `orch.filesystem_browse_service.browse`.
    """


class InitSessionNotFoundError(OrchError):
    """No saved GUI project-initialization session with the requested ID
    exists under `<get_orch_home()>/state/init_sessions/`.

    See `orch.init_session_state`/`orch.project_init_session`.
    """


class InitSessionCorruptionError(OrchError):
    """A saved GUI project-initialization session is not valid, loadable data.

    Mirrors `OrchestrationStateCorruptionError` for `InitSession` records;
    see `orch.init_session_state`.
    """


class InitSessionStateWriteError(OrchError):
    """Saving a GUI project-initialization session's local state file failed."""


class InitStageConflictError(OrchError):
    """A GUI project-initialization request does not match the session's
    current stage (e.g. answering a question while the session is still
    `analyzing`, or finalizing before profile review).

    See `orch.project_init_session_service` -- every stage transition is
    validated explicitly rather than assumed from request order, since a
    GUI client may retry, refresh, or race a request against itself.
    """


class RoadmapWriteError(OrchError):
    """Writing a human-authored `.orch/roadmap.yaml` failed.

    Raised only for the write phase itself (see
    `orch.roadmap_write_service`). When this is raised, no roadmap.yaml
    was left behind.
    """


class RoadmapAlreadyExistsError(OrchError):
    """A GUI roadmap-save request targets a project that already has
    `.orch/roadmap.yaml`.

    Orch never silently overwrites an existing, human-authored roadmap --
    see `orch.roadmap_write_service.save_roadmap_definition`.
    """


class RoadmapRunAlreadyExistsError(OrchError):
    """A GUI roadmap-save request targets a project that already has a
    saved roadmap run (of any status).

    Mirrors `orch.roadmap_orchestrator.can_start_new_roadmap_run`'s
    "any run of any status" check -- see
    `orch.roadmap_write_service.save_roadmap_definition`.
    """


class CredentialError(OrchError):
    """Base class for controlled local credential-storage errors.

    See `orch.credentials`. Every subclass here carries a FIXED,
    non-secret-bearing message (optionally naming a `provider_ref`
    connection id, never a credential value) -- never raw text from an
    underlying OS credential backend/`keyring` exception, which could in
    principle echo sensitive material. Callers raise these with `from
    None` specifically to suppress Python's exception-chaining traceback
    (`__cause__`/`__context__`), so an unsanitized backend exception can
    never surface through a later, unrelated traceback print either.
    """


class CredentialStoreUnavailableError(CredentialError):
    """The secure OS credential backend is not installed, not configured,
    or currently unlockable on this machine.

    Orch NEVER falls back to a less-secure storage mechanism (plaintext
    file, YAML/JSON, `.env`, base64, or any other reversible obfuscation)
    when this is raised -- see `orch.credentials`' module docstring.
    """


class CredentialWriteError(CredentialError):
    """A credential could not be written to the secure backend.

    Distinct from `CredentialStoreUnavailableError`: the backend itself is
    reachable, but this specific write failed.
    """


class CredentialReadError(CredentialError):
    """A credential could not be read from the secure backend.

    Distinct from `CredentialStoreUnavailableError`: the backend itself is
    reachable, but this specific read failed. Never raised for a simply
    absent credential -- see `orch.credentials.CredentialStore.get`, which
    returns `None` for "not found" rather than raising.
    """


class CredentialClearError(CredentialError):
    """A credential could not be removed from the secure backend.

    Never raised merely because the credential was already absent --
    clearing an absent credential is an idempotent no-op; see
    `orch.credentials.CredentialStore.clear`.
    """


class InvalidChangeSetError(OrchError):
    """A `ChangeSet`/`FileChange` (or its raw JSON) is malformed.

    Covers an unrecognized operation, an absolute or `..`-escaping path, a
    `delete` carrying content, a `create`/`edit` missing content, an
    unrecognized field, or any other structural violation of the closed
    schema. See `orch.change_set`. This is distinct from
    `orch.change_set_validator`'s per-step safety validation, which
    assumes a structurally well-formed `ChangeSet` already parsed without
    raising this error and instead reports violations as data (see
    `ChangeSetValidationResult`) rather than raising.
    """
