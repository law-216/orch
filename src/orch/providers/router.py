"""Generic, provider-agnostic analyzer selection/failover.

`AnalyzerRouter` runs a project-analysis `AnalysisRequest` (via `run`) or a
second-pass `ReconciliationRequest` (via `run_reconciliation`) through an
ordered list of `ProjectAnalyzer`s (primary first, then fallbacks),
applying a small, generic `RetryPolicy` to each provider before moving on
to the next. Both entry points share one internal chain-walking
implementation (`_run_chain`) -- reconciliation gets the exact same
selection/failover policy as first-pass analysis, not a second,
independently maintained copy of it. This module knows nothing about
Claude, Codex, or any other specific provider name, or about any project
type -- it only reasons about the generic `ProviderStatus` values each
provider returns. Which analyzer instances make up the chain, and in what
order, is decided by callers (typically built from
`orch.config.load_config` + `orch.providers.PROVIDERS` -- see
`orch.project_init`), not by this module.

Orch's current policy (see `config/global.yaml` and this phase's design
notes), expressed generically here rather than hard-coded:
  - If a provider succeeds, use its result; no further providers run.
  - If a provider returns a status in `RetryPolicy.retryable_statuses`
    (by default just `INVALID_RESPONSE`), retry that same provider up to
    `RetryPolicy.max_retries_per_provider` times (default 1) before giving
    up on it.
  - Any other failure status moves on to the next provider immediately,
    with no retry.
  - If every provider in the chain fails, a `PendingAnalysis` is built
    (see `orch.pending_analysis`) so a future resume system has enough
    information to try again later -- this module never sleeps, schedules,
    or retries across process runs itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from collections.abc import Callable

from orch.change_set import ChangeSet
from orch.pending_analysis import PendingAnalysis
from orch.plan_model import ProjectPlan
from orch.project_analysis import ProjectAnalysis
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    PlanRequest,
    PlanResponse,
    ProjectAnalyzer,
    ProviderStatus,
    ReconciliationRequest,
)
from orch.providers.change_generation import ChangeGenerationRequest, ChangeGenerationResponse

DEFAULT_RETRYABLE_STATUSES: frozenset[ProviderStatus] = frozenset({ProviderStatus.INVALID_RESPONSE})


@dataclass(frozen=True)
class RetryPolicy:
    """How many times, and for which statuses, a single provider is retried
    before `AnalyzerRouter` moves on to the next provider in the chain.
    """

    retryable_statuses: frozenset[ProviderStatus] = DEFAULT_RETRYABLE_STATUSES
    max_retries_per_provider: int = 1


@dataclass(frozen=True)
class ProviderAttempt:
    """A single, in-memory record of one provider analysis attempt."""

    provider_name: str
    attempt_number: int
    status: ProviderStatus
    message: str
    diagnostic: str = ""
    at: str = ""


@dataclass(frozen=True)
class RoutedAnalysisResult:
    """The outcome of running an `AnalysisRequest` through an `AnalyzerRouter`.

    `attempts` records every provider attempt made, in order, so a caller
    (e.g. the CLI) can show what was tried and why it fell back, without
    this module knowing anything about how that should be presented.
    """

    success: bool
    provider_name: str | None
    analysis: ProjectAnalysis | None
    attempts: tuple[ProviderAttempt, ...]
    pending: PendingAnalysis | None
    message: str = ""

    @property
    def status(self) -> ProviderStatus:
        if self.success:
            return ProviderStatus.SUCCESS
        return self.attempts[-1].status if self.attempts else ProviderStatus.FAILED


@dataclass(frozen=True)
class RoutedPlanResult:
    """The outcome of running a `PlanRequest` through an `AnalyzerRouter`.

    Mirrors `RoutedAnalysisResult` exactly, but for `ProjectPlan`. A
    provider failure here must never be treated as a successful plan --
    callers (see `orch.project_planning`) check `success` before doing
    anything with `plan`.
    """

    success: bool
    provider_name: str | None
    plan: ProjectPlan | None
    attempts: tuple[ProviderAttempt, ...]
    pending: PendingAnalysis | None
    message: str = ""

    @property
    def status(self) -> ProviderStatus:
        if self.success:
            return ProviderStatus.SUCCESS
        return self.attempts[-1].status if self.attempts else ProviderStatus.FAILED


@dataclass(frozen=True)
class RoutedChangeGenerationResult:
    """The outcome of running a `ChangeGenerationRequest` through an `AnalyzerRouter`.

    Mirrors `RoutedPlanResult` exactly, but for `ChangeSet`. A provider
    failure here must never be treated as a usable change -- callers (see
    `orch.executor`) check `success` before ever calling
    `orch.change_set_validator.validate_change_set`/
    `orch.file_application.apply_change_set` with `.change_set`.
    """

    success: bool
    provider_name: str | None
    change_set: ChangeSet | None
    attempts: tuple[ProviderAttempt, ...]
    pending: PendingAnalysis | None
    message: str = ""

    @property
    def status(self) -> ProviderStatus:
        if self.success:
            return ProviderStatus.SUCCESS
        return self.attempts[-1].status if self.attempts else ProviderStatus.FAILED


@dataclass(frozen=True)
class _ChainOutcome:
    """Internal, response-type-agnostic result of walking the analyzer chain once.

    `run`/`run_reconciliation`/`run_planning` each convert this into their
    own typed, public result (`RoutedAnalysisResult`/`RoutedPlanResult`) by
    pulling the one field that differs (`.analysis` vs `.plan`) off
    `response`. This is what lets all three request kinds share one
    retry/fallback implementation (`_run_chain`) instead of three
    near-identical copies of it.
    """

    success: bool
    provider_name: str | None
    response: AnalysisResponse | PlanResponse | ChangeGenerationResponse | None
    attempts: tuple[ProviderAttempt, ...]
    pending: PendingAnalysis | None
    message: str


class AnalyzerRouter:
    """Runs an `AnalysisRequest` through an ordered chain of `ProjectAnalyzer`s."""

    def __init__(
        self,
        analyzers: list[ProjectAnalyzer],
        *,
        retry_policy: RetryPolicy | None = None,
        on_usage_limit_policy: str = "wait_and_resume",
    ) -> None:
        if not analyzers:
            raise ValueError("AnalyzerRouter requires at least one analyzer.")
        self._analyzers = list(analyzers)
        self._retry_policy = retry_policy or RetryPolicy()
        self._on_usage_limit_policy = on_usage_limit_policy

    def run(self, request: AnalysisRequest) -> RoutedAnalysisResult:
        """Run a first-pass `AnalysisRequest` through the configured chain."""
        outcome = self._run_chain(
            project_root=request.snapshot.project_root,
            project_name=request.snapshot.project_name,
            work_type="project_analysis",
            attempt=lambda analyzer: analyzer.analyze(request),
            failure_message="All configured analyzers failed to produce a project analysis.",
        )
        return RoutedAnalysisResult(
            success=outcome.success,
            provider_name=outcome.provider_name,
            analysis=outcome.response.analysis if outcome.response is not None else None,
            attempts=outcome.attempts,
            pending=outcome.pending,
            message=outcome.message,
        )

    def run_reconciliation(self, request: ReconciliationRequest) -> RoutedAnalysisResult:
        """Run a `ReconciliationRequest` through the same chain/retry/fallback logic.

        Generic reuse of `run`'s selection/failover policy for the second,
        reconciliation pass -- this module still knows nothing about
        Claude, Codex, or any specific provider; only `analyzer.reconcile`
        is called instead of `analyzer.analyze`. Callers must never fall
        back to `request.original_analysis` when this returns
        `success=False` -- a failed reconciliation must block finalization,
        not silently reuse the stale, unreconciled analysis.
        """
        outcome = self._run_chain(
            project_root=request.snapshot.project_root,
            project_name=request.snapshot.project_name,
            work_type="project_analysis_reconciliation",
            attempt=lambda analyzer: analyzer.reconcile(request),
            failure_message="All configured analyzers failed to reconcile human answers.",
        )
        return RoutedAnalysisResult(
            success=outcome.success,
            provider_name=outcome.provider_name,
            analysis=outcome.response.analysis if outcome.response is not None else None,
            attempts=outcome.attempts,
            pending=outcome.pending,
            message=outcome.message,
        )

    def run_planning(self, request: PlanRequest) -> RoutedPlanResult:
        """Run a `PlanRequest` through the same chain/retry/fallback logic.

        Generic reuse of `run`'s selection/failover policy for read-only
        task planning -- only `analyzer.plan` is called instead of
        `analyzer.analyze`/`analyzer.reconcile`. A failed/exhausted chain
        never fabricates a plan: callers (see `orch.project_planning`)
        must check `RoutedPlanResult.success` before using `.plan`.
        """
        outcome = self._run_chain(
            project_root=request.snapshot.project_root,
            project_name=request.snapshot.project_name,
            work_type="task_planning",
            attempt=lambda analyzer: analyzer.plan(request),
            failure_message="All configured analyzers failed to produce a task plan.",
        )
        return RoutedPlanResult(
            success=outcome.success,
            provider_name=outcome.provider_name,
            plan=outcome.response.plan if outcome.response is not None else None,
            attempts=outcome.attempts,
            pending=outcome.pending,
            message=outcome.message,
        )

    def run_change_generation(self, request: ChangeGenerationRequest) -> RoutedChangeGenerationResult:
        """Run a `ChangeGenerationRequest` through the same chain/retry/fallback logic.

        Generic reuse of `run`'s selection/failover policy for a single
        mutating plan step's change proposal -- only
        `analyzer.generate_change_set` is called instead of
        `analyzer.analyze`/`.plan`. Analyzers passed to this router for
        change generation must implement `generate_change_set` (see
        `orch.providers.change_generation`); this is checked only by
        duck-typing at call time, exactly like every other `_run_chain`
        caller. A failed/exhausted chain never fabricates a change set:
        callers (see `orch.executor`) must check
        `RoutedChangeGenerationResult.success` before using `.change_set`.
        """
        outcome = self._run_chain(
            project_root="",
            project_name="",
            work_type="change_generation",
            attempt=lambda analyzer: analyzer.generate_change_set(request),
            failure_message="All configured analyzers failed to generate a change set.",
        )
        return RoutedChangeGenerationResult(
            success=outcome.success,
            provider_name=outcome.provider_name,
            change_set=outcome.response.change_set if outcome.response is not None else None,
            attempts=outcome.attempts,
            pending=outcome.pending,
            message=outcome.message,
        )

    def _run_chain(
        self,
        *,
        project_root: str,
        project_name: str,
        work_type: str,
        attempt: Callable[[ProjectAnalyzer], AnalysisResponse | PlanResponse | ChangeGenerationResponse],
        failure_message: str,
    ) -> _ChainOutcome:
        attempts: list[ProviderAttempt] = []

        for analyzer in self._analyzers:
            response = attempt(analyzer)
            attempts.append(self._record(analyzer.name, 1, response))
            if response.is_success:
                return _ChainOutcome(
                    success=True,
                    provider_name=analyzer.name,
                    response=response,
                    attempts=tuple(attempts),
                    pending=None,
                    message=response.message,
                )

            retries_used = 0
            while (
                response.status in self._retry_policy.retryable_statuses
                and retries_used < self._retry_policy.max_retries_per_provider
            ):
                retries_used += 1
                response = attempt(analyzer)
                attempts.append(self._record(analyzer.name, 1 + retries_used, response))
                if response.is_success:
                    return _ChainOutcome(
                        success=True,
                        provider_name=analyzer.name,
                        response=response,
                        attempts=tuple(attempts),
                        pending=None,
                        message=response.message,
                    )
            # Any other failure status (or exhausted retries): fall through
            # to the next analyzer in the chain, if any.

        pending = PendingAnalysis.from_attempts(
            project_root=project_root,
            project_name=project_name,
            attempts=attempts,
            work_type=work_type,
            on_usage_limit_policy=self._on_usage_limit_policy,
        )
        return _ChainOutcome(
            success=False,
            provider_name=None,
            response=None,
            attempts=tuple(attempts),
            pending=pending,
            message=failure_message,
        )

    @staticmethod
    def _record(provider_name: str, attempt_number: int, response) -> ProviderAttempt:
        return ProviderAttempt(
            provider_name=provider_name,
            attempt_number=attempt_number,
            status=response.status,
            message=response.message,
            diagnostic=response.diagnostic,
            at=datetime.now(timezone.utc).isoformat(),
        )
