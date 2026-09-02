"""Structured, provider-independent outcome of one worker task attempt.

`WorkerResult` is what `orch.orchestrator` records after asking a worker
provider to act on a `orch.worker_task.WorkerTask`. See that module's
"WORKER RESULT CONTRACT": a worker never mutates the managed project
directly (see `orch.orchestrator`'s "WORKER REUSES EXISTING PLANNING/
EXECUTION") -- a successful `PROPOSED_PLAN` result only ever REFERENCES an
already-persisted `orch.state.PersistedPlan` (`plan_id`), never embeds the
plan inline, so `WorkerResult` stays a small, GUI-cheap record rather than
duplicating potentially large plan data.

This milestone's worker integration (`orch.orchestrator`) only ever reuses
the existing task-planning pipeline (`orch.project_planning`), so
`worker_result_from_plan_response` is the one function that builds a
`WorkerResult` for real -- see its docstring for the `ProviderStatus` ->
`WorkerResultKind` mapping. `CANNOT_COMPLETE`/`NEEDS_MORE_CONTEXT` exist in
the schema for a FUTURE worker capability that can return them explicitly
(e.g. a worker asked to only analyze/report, not necessarily propose a
plan) -- see this milestone's known-limitations notes; nothing in this
milestone's reused planning pipeline distinguishes those from an ordinary
provider failure today.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.diagnostic_text import bounded_diagnostic
from orch.errors import OrchestrationStateCorruptionError
from orch.providers.base import ProviderStatus
from orch.providers.router import RoutedPlanResult

_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "task_id",
        "kind",
        "provider_name",
        "plan_id",
        "message",
        "diagnostic",
        "provider_attempts",
        "fallback_reason",
    }
)


class WorkerResultKind(str, Enum):
    """What a worker's attempt at a `WorkerTask` produced. See module docstring."""

    PROPOSED_PLAN = "proposed_plan"
    CANNOT_COMPLETE = "cannot_complete"
    NEEDS_MORE_CONTEXT = "needs_more_context"
    PROVIDER_FAILURE = "provider_failure"


@dataclass(frozen=True)
class WorkerResult:
    """One worker task attempt's outcome.

    `plan_id` is set exactly when `kind` is `PROPOSED_PLAN` -- a reference
    into `.orch/state/plans/`, resolvable via `orch.plan_loader.load_plan`;
    never the plan embedded inline (see module docstring).

    `provider_attempts` is the ORDERED list of provider names actually
    attempted for this ONE worker call (e.g. `("claude", "codex")` if
    Claude failed with a provider-level status and Codex was tried next as
    fallback, or just `("claude",)` if Claude succeeded immediately) --
    see `orch.providers.router.AnalyzerRouter`'s existing selection/
    failover policy, never re-implemented here, only surfaced. A GUI can
    render "Worker: Claude" when this has one entry, or "Claude usage
    unavailable -> Codex fallback -> Codex used successfully" when it has
    more than one, without parsing any CLI/process log. `fallback_reason`
    is a short, bounded summary of why an EARLIER attempt in
    `provider_attempts` was skipped (its `ProviderStatus`) -- empty when
    there was only one attempt.
    """

    task_id: str
    kind: WorkerResultKind
    provider_name: str = ""
    plan_id: str | None = None
    message: str = ""
    diagnostic: str = ""
    provider_attempts: tuple[str, ...] = ()
    fallback_reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "kind": self.kind.value,
            "provider_name": self.provider_name,
            "plan_id": self.plan_id,
            "message": self.message,
            "diagnostic": self.diagnostic,
            "provider_attempts": list(self.provider_attempts),
            "fallback_reason": self.fallback_reason,
        }

    @staticmethod
    def from_dict(data: object) -> "WorkerResult":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed worker result entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in worker result: {', '.join(unexpected)}.")

        task_id = data.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise OrchestrationStateCorruptionError("Worker result is missing a non-empty 'task_id'.")

        raw_kind = data.get("kind")
        if not isinstance(raw_kind, str) or raw_kind not in {k.value for k in WorkerResultKind}:
            raise OrchestrationStateCorruptionError(f"Worker result has an unrecognized kind {raw_kind!r}.")

        provider_name = data.get("provider_name", "")
        if not isinstance(provider_name, str):
            raise OrchestrationStateCorruptionError("Worker result field 'provider_name' must be a string.")

        plan_id = data.get("plan_id")
        if plan_id is not None and not isinstance(plan_id, str):
            raise OrchestrationStateCorruptionError("Worker result field 'plan_id' must be a string or null.")

        message = data.get("message", "")
        if not isinstance(message, str):
            raise OrchestrationStateCorruptionError("Worker result field 'message' must be a string.")
        diagnostic = data.get("diagnostic", "")
        if not isinstance(diagnostic, str):
            raise OrchestrationStateCorruptionError("Worker result field 'diagnostic' must be a string.")

        raw_attempts = data.get("provider_attempts", [])
        if not isinstance(raw_attempts, list) or not all(isinstance(item, str) for item in raw_attempts):
            raise OrchestrationStateCorruptionError("Worker result field 'provider_attempts' must be a list of strings.")

        fallback_reason = data.get("fallback_reason", "")
        if not isinstance(fallback_reason, str):
            raise OrchestrationStateCorruptionError("Worker result field 'fallback_reason' must be a string.")

        return WorkerResult(
            task_id=task_id,
            kind=WorkerResultKind(raw_kind),
            provider_name=provider_name,
            plan_id=plan_id,
            message=message,
            diagnostic=diagnostic,
            provider_attempts=tuple(raw_attempts),
            fallback_reason=fallback_reason,
        )


def _distinct_provider_sequence(attempts) -> tuple[str, ...]:
    """The ORDERED sequence of DISTINCT provider names in `attempts`,
    collapsing consecutive same-provider retries into one entry -- e.g.
    two `claude` retries followed by one `codex` attempt becomes
    `("claude", "codex")`, never `("claude", "claude", "codex")`.
    """
    sequence: list[str] = []
    for attempt in attempts:
        if not sequence or sequence[-1] != attempt.provider_name:
            sequence.append(attempt.provider_name)
    return tuple(sequence)


def _bounded_attempts_diagnostic(attempts) -> str:
    """Bounded, durable-safe diagnostic summary for a failed worker call:
    every attempt's `provider: status` label (a GUI-cheap, always-present
    audit trail), plus the LAST attempt's own raw diagnostic text (the
    actual CLI/parser error, if the provider captured one) -- routed
    through `bounded_diagnostic` (see `orch.diagnostic_text`) so neither
    piece can grow unbounded or leak an obvious secret into durable
    storage. Earlier attempts' own diagnostic text is intentionally
    omitted (their status label is already recorded) to keep this bounded
    to roughly one screen's worth of text.
    """
    labels = "; ".join(f"{a.provider_name}: {a.status.value}" for a in attempts)
    last_diagnostic = attempts[-1].diagnostic if attempts else ""
    if last_diagnostic:
        combined = f"{labels} | {last_diagnostic}" if labels else last_diagnostic
    else:
        combined = labels
    return bounded_diagnostic(combined)


def _fallback_reason(attempts, *, final_provider: str) -> str:
    """Bounded summary of why any provider(s) BEFORE `final_provider` in
    `attempts` were skipped -- empty when `final_provider` was the only
    (or the first) provider attempted, i.e. no fallback happened.
    """
    if not any(a.provider_name != final_provider for a in attempts):
        return ""
    return "; ".join(f"{a.provider_name}: {a.status.value}" for a in attempts if a.provider_name != final_provider)


def worker_result_from_plan_response(task_id: str, routed: RoutedPlanResult, *, plan_id: str | None) -> WorkerResult:
    """Build a `WorkerResult` from a `orch.project_planning.run_planning_with_fallback`
    outcome -- see module docstring for why this is the only real builder
    this milestone needs.

    `plan_id` must be given (and `routed.success` must be True) exactly
    when the caller has already persisted the resulting `ProjectPlan` via
    `orch.state.save_plan` -- this function never persists anything
    itself. Every non-success `ProviderStatus` becomes `PROVIDER_FAILURE`;
    see module docstring for why `CANNOT_COMPLETE`/`NEEDS_MORE_CONTEXT` are
    not reachable from this particular builder.

    `provider_attempts`/`fallback_reason` surface `orch.providers.router.AnalyzerRouter`'s
    ALREADY-existing selection/failover decision (see that module) -- this
    function never re-derives or second-guesses which provider was tried
    or why; it only reads `routed.attempts`, the router's own record.
    """
    if routed.success and routed.plan is not None:
        assert plan_id is not None
        winner = routed.provider_name or ""
        return WorkerResult(
            task_id=task_id,
            kind=WorkerResultKind.PROPOSED_PLAN,
            provider_name=winner,
            plan_id=plan_id,
            message=routed.message,
            provider_attempts=_distinct_provider_sequence(routed.attempts),
            fallback_reason=_fallback_reason(routed.attempts, final_provider=winner),
        )

    last_status = routed.status
    diagnostic = _bounded_attempts_diagnostic(routed.attempts)
    final_provider = routed.attempts[-1].provider_name if routed.attempts else ""
    return WorkerResult(
        task_id=task_id,
        kind=WorkerResultKind.PROVIDER_FAILURE,
        provider_name=final_provider,
        plan_id=None,
        message=routed.message or f"Worker planning failed ({last_status.value}).",
        diagnostic=diagnostic,
        provider_attempts=_distinct_provider_sequence(routed.attempts),
        fallback_reason=_fallback_reason(routed.attempts, final_provider=final_provider),
    )
