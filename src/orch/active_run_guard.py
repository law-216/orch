"""Global "is a genuinely active orchestration observing configuration
right now" check for Phase 4A M6's provider/credential/billing mutation
routes.

Provider/billing configuration is GLOBAL (see `orch.config`), not scoped to
any one project, while `orch.execution_lock` is per-project. This module
answers the global question those mutation routes need -- "does ANY
registered project currently have a live orchestration that could observe
a mid-run configuration change" -- by scanning every registered project's
own execution lock.

LIVE VS. STALE (the reason this module exists rather than treating "a lock
file exists" as sufficient): a lock file surviving on disk is exactly what
BOTH a healthy, currently-running `orch start` AND a hard-crashed one look
like -- see `orch.crash_recovery`'s "RECOVERY MUST NOT ATTACK A LIVE ORCH
RUN" for why THAT module never trusts a lock's mere existence either. This
module reuses the SAME authoritative signal `orch.crash_recovery` already
established as correct -- `orch.process_liveness.check_process_liveness`,
gated on the lock's recorded `host` matching this machine's own hostname
(a lock recorded on a different host, or with `host=None`, can never be
resolved by a local PID check -- see `orch.process_liveness`'s own "FAIL
CLOSED" and `orch.crash_recovery`'s identical host-matching gate) -- rather
than importing that module's private helper directly. This is a small,
deliberate duplication, not an oversight: this codebase's other paired
safety-critical lock modules (see `orch.recovery_claim`'s own docstring on
why it does not share code with `orch.execution_lock`) make the same
choice, so each lock-inspecting module's failure modes stay independently
auditable.

READ-ONLY, ALWAYS: nothing here ever acquires, releases, repairs, or deletes
a lock, or touches `orch.recovery_claim`. A stale (`DEAD`-owner) lock is
reported as NOT active -- it never permanently blocks provider/billing
settings -- but this module never clears it either; that remains exclusively
`orch recover`'s job.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from orch.execution_lock import ExecutionLockCorruptionError, read_execution_lock
from orch.process_liveness import ProcessLiveness, check_process_liveness, current_host
from orch.project_finalize import ORCH_DIRNAME
from orch.project_registry import ProjectRegistry

_ORCH_DIR_NAME = ORCH_DIRNAME


class ActiveRunGuardState(str, Enum):
    """The one question every provider/credential/billing mutation route
    gates on. `IDLE` is the only state that permits the mutation."""

    IDLE = "idle"
    ACTIVE = "active"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class ActiveRunGuardResult:
    """`state`, plus (when not `IDLE`) a truthful, user-facing `reason` --
    never a generic "something is running" message that can't distinguish
    a genuinely live run from an unreadable lock file (see module
    docstring)."""

    state: ActiveRunGuardState
    reason: str | None = None
    project_root: str | None = None


def _resolve_lock_liveness(host: str | None, process_id: int) -> ProcessLiveness:
    """Mirrors `orch.crash_recovery`'s own host-matching liveness gate --
    see module docstring for why this is a deliberate, independent
    duplication rather than a shared import."""
    if host is None or host != current_host():
        return ProcessLiveness.UNKNOWN
    return check_process_liveness(process_id)


def _project_execution_state(root: Path) -> ActiveRunGuardResult:
    orch_dir = root / _ORCH_DIR_NAME
    try:
        lock = read_execution_lock(orch_dir)
    except ExecutionLockCorruptionError:
        return ActiveRunGuardResult(
            state=ActiveRunGuardState.AMBIGUOUS,
            reason=(
                f"Could not confirm whether project '{root}' has an active orchestration "
                "(its execution lock could not be read). Resolve this with 'orch recover' "
                "before changing provider settings."
            ),
            project_root=str(root),
        )
    if lock is None:
        return ActiveRunGuardResult(state=ActiveRunGuardState.IDLE)

    liveness = _resolve_lock_liveness(lock.host, lock.process_id)
    if liveness == ProcessLiveness.DEAD:
        # A crashed/stale lock -- see module docstring "LIVE VS. STALE".
        # Never treated as active, and never touched here.
        return ActiveRunGuardResult(state=ActiveRunGuardState.IDLE)

    return ActiveRunGuardResult(
        state=ActiveRunGuardState.ACTIVE,
        reason=(
            f"An orchestration is currently running for project '{root}' (run '{lock.run_id}'). "
            "Provider, credential, and billing settings cannot be changed until it finishes."
        ),
        project_root=str(root),
    )


def check_active_run_guard(registry: ProjectRegistry | None = None) -> ActiveRunGuardResult:
    """Scan every registered project's execution lock and return the first
    non-`IDLE` result found (an `ACTIVE` result always takes priority over
    an `AMBIGUOUS` one from a different project, so a genuinely live run
    is never masked by an unrelated unreadable lock). All-`IDLE` (including
    "no projects registered at all") is the only case that returns `IDLE`.

    Purely read-only -- see module docstring. A registered project whose
    root no longer exists on disk is simply treated as having no lock
    (`read_execution_lock` returns `None` for a missing directory), never
    as an error this check should propagate.
    """
    registry = registry if registry is not None else ProjectRegistry()
    ambiguous: ActiveRunGuardResult | None = None
    for project in registry.list_projects():
        result = _project_execution_state(Path(project.root))
        if result.state == ActiveRunGuardState.ACTIVE:
            return result
        if result.state == ActiveRunGuardState.AMBIGUOUS and ambiguous is None:
            ambiguous = result
    if ambiguous is not None:
        return ambiguous
    return ActiveRunGuardResult(state=ActiveRunGuardState.IDLE)
