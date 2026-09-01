"""Provider-independent request/response contract for AI-proposed file mutations.

This is the change-generation counterpart to `orch.providers.base.PlanRequest`/
`PlanResponse`: a structured, bounded request Orch builds entirely itself
(see `orch.executor`, the only caller) for exactly ONE mutating `PlanStep`
(`create_file`/`edit_file`/`delete_file`), and the strict `ChangeSet`-only
response a provider must return.

Kept as a SEPARATE, smaller contract rather than another abstract method on
`orch.providers.base.ProjectAnalyzer` -- that interface is already
implemented by every analyzer (real and test-fake) across the existing
project-analysis/planning test suite, and this milestone's change
generation is narrower in scope (bounded file context, `ChangeSet`-only
output) than a general analyzer capability. `ClaudeCodeAnalyzer`/
`CodexAnalyzer` implement `generate_change_set` directly (duck-typed, like
`orch.providers.router.AnalyzerRouter._run_chain`'s existing generic
`attempt` callable), so nothing about the existing `ProjectAnalyzer` ABC or
its other implementations needs to change.

BOUNDED CONTEXT ONLY: `ChangeGenerationRequest` never carries the whole
project. `dependency_context`/`target_context` are built by
`orch.executor` from exactly `PlanStep.target_paths` and its declared
`depends_on` steps' `target_paths` -- see that module's docstring for the
size/file-count bounds applied before a `FileContext` is ever constructed.

PROJECT FILE CONTENT REMAINS UNTRUSTED DATA: exactly like
`orch.providers.prompt.build_analysis_prompt`/`build_planning_prompt`,
`build_change_generation_prompt` wraps every `FileContext.content` value in
explicit untrusted-data delimiters. A provider must return ONLY a
`ChangeSet` JSON object (via `orch.change_set.ChangeSet.from_dict`'s
existing strict, closed schema) -- no prose wrapper, no `"permission"`/
`"approved"`/execute-now field, no tool call, and no command. Nothing here
grants a provider filesystem or command access; see
`orch.providers.claude`/`orch.providers.codex`'s existing isolation
posture, unchanged by this milestone.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.change_set import ChangeSet
from orch.plan_model import PlanStep, ProjectPlan
from orch.providers.base import ProviderStatus


@dataclass(frozen=True)
class FileContext:
    """One bounded, read-only snapshot of a single project file's content.

    `content` is truncated to whatever bound the caller (`orch.executor`)
    applied before constructing this -- `truncated` records when that
    happened, so a partial view is never mistaken for the complete file.
    `existed` is False for a target file that does not exist yet (e.g. the
    target of a `create_file` step) -- `content` is always `""` in that
    case, never a guess at what the file might contain.
    """

    relative_path: str
    content: str
    truncated: bool
    existed: bool


@dataclass(frozen=True)
class ChangeGenerationRequest:
    """Input to a provider's single-step, strictly-scoped change proposal.

    `goal`/`plan` are the same trusted human goal and already-validated
    `ProjectPlan` the step came from -- included so a provider can see the
    step in its full planning context (rationale, dependencies, other
    steps' titles) without Orch re-deriving a summary. `step` is the ONE
    mutating step this request is for; a provider's response is only ever
    validated against this exact step (see
    `orch.change_set_validator.validate_change_set`). `project_rules` may
    only ever further restrict what a provider proposes, exactly like
    `orch.providers.prompt.build_planning_prompt`'s identical field.
    """

    goal: str
    plan: ProjectPlan
    step: PlanStep
    dependency_context: tuple[FileContext, ...] = ()
    target_context: tuple[FileContext, ...] = ()
    project_rules: tuple[str, ...] = ()
    timeout_seconds: float = 120.0


@dataclass(frozen=True)
class ChangeGenerationResponse:
    """The outcome of one provider change-generation attempt.

    Mirrors `orch.providers.base.PlanResponse`/`AnalysisResponse` exactly:
    `change_set` is only set when `status` is SUCCESS, and is ALWAYS the
    result of `orch.change_set.ChangeSet.from_dict`'s own strict parsing --
    never a hand-built object trusting unvalidated provider JSON.
    """

    status: ProviderStatus
    provider_name: str = ""
    change_set: ChangeSet | None = None
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is ProviderStatus.SUCCESS
