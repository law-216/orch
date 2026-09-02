"""Durable, atomic, one-active-execution-per-project lock.

`orch start` must never run two executions against the same project at
once -- a second, concurrent execution could TOCTOU-race the first one's
own fingerprint checks, apply conflicting file changes, or interleave two
independent durable journals under the same `.orch/state/run-artifacts/`
tree. This module is the single, project-local mechanism that prevents
that: exactly one `.orch/state/locks/execution.json` file may exist at a
time (see `execution_lock_path`), and its mere existence on disk IS the
lock -- there is no separate "is it locked" flag to fall out of sync with
reality.

ATOMICITY: `acquire_execution_lock` creates the lock file with
`os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)` -- an OS-level
exclusive-create primitive, not a "check if it exists, then write"
sequence a second process could interleave with. Either this call creates
the file (and this caller now holds the lock), or it fails with
`FileExistsError` because some other call already created it first; there
is no window in between where two callers could both believe they
succeeded. This is supported identically on POSIX and Windows by Python's
`os.open`.

OWNERSHIP: `release_execution_lock` only ever removes the lock file after
confirming its persisted `run_id` matches the caller's own -- never a bare
`os.remove` of "whatever lock happens to be there" (see
`ExecutionLockOwnershipError`). A lock file that cannot be parsed at all
raises `ExecutionLockCorruptionError` rather than being guessed at or
silently unlinked; recovery of a corrupted lock is a manual, out-of-band
concern this module does not invent a policy for.

STALENESS: nothing here ever decides a lock is "stale" merely because it
is old -- `acquired_at` is informational (for a future GUI to display),
never consulted by `acquire_execution_lock`/`release_execution_lock` to
decide whether to steal or ignore an existing lock. The only code
permitted to reconcile a lock left behind by a crashed process is
`orch.crash_recovery` (`orch recover`), and even that only after
confirming the lock's owning run is either fully recovered or was already
terminal -- see that module.

NO SECRETS: the lock's metadata (`run_id`, `plan_id`, timestamps, process
ID, hostname) is deliberately limited to what a future GUI needs to show
"another execution is in progress" -- never anything from the plan's
content, project data, or provider credentials.
"""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.errors import OrchError

LOCKS_SUBDIR = "locks"
EXECUTION_LOCK_FILENAME = "execution.json"
EXECUTION_LOCK_SCHEMA_VERSION = 1

_EXECUTION_LOCK_KEYS: frozenset[str] = frozenset(
    {"schema_version", "run_id", "plan_id", "acquired_at", "process_id", "host"}
)

# How many times `acquire_execution_lock` will retry the atomic create after
# observing the extremely narrow race where a lock existed at the moment of
# our `FileExistsError` but was removed (by its owner's own release) before
# we could read it back to report who held it -- see that function.
_ACQUIRE_RACE_RETRY_ATTEMPTS = 3


class ExecutionLockCorruptionError(OrchError):
    """`.orch/state/locks/execution.json` exists but is not valid Orch lock data.

    Never guessed around -- see module docstring "OWNERSHIP". A corrupt
    lock is reported as data callers must handle explicitly (typically:
    refuse to start, and leave manual inspection of the lock file to a
    human), never silently treated as absent or as belonging to any
    particular run.
    """


class ExecutionLockHeldError(OrchError):
    """Another run already holds this project's execution lock.

    `lock` is the existing lock's own parsed metadata (never fabricated --
    see `acquire_execution_lock`), so a caller (see `orch.executor.start_run`)
    can report exactly which run_id currently owns it.
    """

    def __init__(self, lock: "ExecutionLock") -> None:
        self.lock = lock
        super().__init__(
            f"Project execution lock is already held by run '{lock.run_id}' "
            f"(plan '{lock.plan_id}', acquired {lock.acquired_at})."
        )


class ExecutionLockOwnershipError(OrchError):
    """A release (or other lock-owning operation) was attempted by a run_id
    that does not match the lock's actual owner.

    Raised instead of ever removing "whatever lock happens to be on disk"
    -- see module docstring "OWNERSHIP".
    """


def execution_lock_path(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/locks/execution.json` -- never creates it."""
    return Path(orch_dir) / "state" / LOCKS_SUBDIR / EXECUTION_LOCK_FILENAME


@dataclass(frozen=True)
class ExecutionLock:
    """One project's active-execution lock, exactly as persisted on disk.

    `process_id`/`host` are best-effort diagnostic metadata for a future
    GUI ("this is still running on machine X, process Y") -- never
    consulted by this module to decide liveness or staleness (see module
    docstring "STALENESS"). `host` is `None` when the hostname could not
    be determined; this is never treated as a validation failure.
    """

    schema_version: int
    run_id: str
    plan_id: str
    acquired_at: str
    process_id: int
    host: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "plan_id": self.plan_id,
            "acquired_at": self.acquired_at,
            "process_id": self.process_id,
            "host": self.host,
        }

    @staticmethod
    def from_dict(data: object) -> "ExecutionLock":
        """Strictly parse a persisted execution lock.

        Raises `ExecutionLockCorruptionError` for anything missing,
        mistyped, of an unsupported `schema_version`, or outside the
        closed schema -- never guessed around, exactly like every other
        Orch persisted-state model.
        """
        if not isinstance(data, dict):
            raise ExecutionLockCorruptionError(
                f"Execution lock must be a JSON object, got {type(data).__name__}."
            )
        unexpected = sorted(set(data.keys()) - _EXECUTION_LOCK_KEYS)
        if unexpected:
            raise ExecutionLockCorruptionError(
                f"Unexpected field(s) in execution lock: {', '.join(unexpected)}."
            )

        schema_version = data.get("schema_version")
        if schema_version != EXECUTION_LOCK_SCHEMA_VERSION:
            raise ExecutionLockCorruptionError(
                f"Execution lock has schema_version {schema_version!r}, but this Orch version only "
                f"understands schema_version {EXECUTION_LOCK_SCHEMA_VERSION}."
            )

        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ExecutionLockCorruptionError("Execution lock is missing a non-empty 'run_id'.")
        plan_id = data.get("plan_id")
        if not isinstance(plan_id, str) or not plan_id:
            raise ExecutionLockCorruptionError("Execution lock is missing a non-empty 'plan_id'.")
        acquired_at = data.get("acquired_at")
        if not isinstance(acquired_at, str) or not acquired_at:
            raise ExecutionLockCorruptionError("Execution lock is missing a non-empty 'acquired_at'.")
        process_id = data.get("process_id")
        if not isinstance(process_id, int) or isinstance(process_id, bool):
            raise ExecutionLockCorruptionError("Execution lock field 'process_id' must be an integer.")
        host = data.get("host")
        if host is not None and not isinstance(host, str):
            raise ExecutionLockCorruptionError("Execution lock field 'host' must be a string or null.")

        return ExecutionLock(
            schema_version=schema_version,
            run_id=run_id,
            plan_id=plan_id,
            acquired_at=acquired_at,
            process_id=process_id,
            host=host,
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _current_host() -> str | None:
    try:
        return socket.gethostname()
    except OSError:
        return None


def read_execution_lock(orch_dir: Path | str) -> ExecutionLock | None:
    """Return the project's current execution lock, or `None` if unlocked.

    Raises `ExecutionLockCorruptionError` if a lock file exists but cannot
    be parsed -- this is deliberately NOT treated the same as "no lock"
    (see module docstring "OWNERSHIP"); a caller must decide explicitly
    how to handle a lock it cannot trust.
    """
    path = execution_lock_path(orch_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ExecutionLockCorruptionError(f"Could not read execution lock '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ExecutionLockCorruptionError(f"Execution lock '{path}' is not valid JSON: {exc}") from exc
    return ExecutionLock.from_dict(data)


def acquire_execution_lock(orch_dir: Path | str, *, run_id: str, plan_id: str) -> ExecutionLock:
    """Atomically create the project's execution lock for `run_id`.

    Raises `ExecutionLockHeldError` (carrying the existing lock's own
    metadata) if a lock already exists -- see module docstring
    "ATOMICITY" for why this can never be split into a separate check and
    a separate write. Raises `ExecutionLockCorruptionError` if a lock file
    exists but cannot be parsed (fails closed: an unreadable lock is never
    treated as "no lock" and silently overwritten).
    """
    directory = execution_lock_path(orch_dir).parent
    directory.mkdir(parents=True, exist_ok=True)
    path = execution_lock_path(orch_dir)

    lock = ExecutionLock(
        schema_version=EXECUTION_LOCK_SCHEMA_VERSION,
        run_id=run_id,
        plan_id=plan_id,
        acquired_at=_utc_now_iso(),
        process_id=os.getpid(),
        host=_current_host(),
    )
    payload = json.dumps(lock.to_dict(), indent=2).encode("utf-8")

    for _ in range(_ACQUIRE_RACE_RETRY_ATTEMPTS):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            existing = read_execution_lock(orch_dir)  # may itself raise ExecutionLockCorruptionError
            if existing is not None:
                raise ExecutionLockHeldError(existing)
            # The lock existed at the moment of our O_EXCL failure but was
            # removed (by its owner's own release) before this read -- an
            # extremely narrow window, not a "steal a stale lock" decision.
            # Retry the atomic create itself; nothing has been reported to
            # any caller yet, so this is safe to just try again.
            continue
        else:
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
            except OSError:
                try:
                    os.remove(path)
                except OSError:
                    pass
                raise
            return lock

    raise ExecutionLockCorruptionError(
        f"Could not determine execution lock state under '{path}' after repeated attempts."
    )


def reacquire_execution_lock_for_resume(orch_dir: Path | str, *, run_id: str, plan_id: str) -> ExecutionLock:
    """Atomically REFRESH process ownership of an EXISTING execution lock
    for `run_id`/`plan_id` -- used by `orch.executor.resume_run` when a
    paused run's original process has exited (see that module's
    "EXECUTION LOCK HANDOFF ON RESUME").

    This is NOT a fresh acquisition: it never creates a lock from nothing
    and never changes which run/plan the lock identifies -- only
    `process_id`/`host`/`acquired_at` are refreshed to the CALLING
    process. Raises `ExecutionLockOwnershipError` if no lock exists, or if
    the existing lock's `run_id`/`plan_id` do not match exactly (never
    silently claims a lock for a different run).

    CONCURRENCY: unlike `acquire_execution_lock`, this does NOT use
    `O_CREAT | O_EXCL` -- it reads, verifies, then atomically replaces (a
    tmp-file-then-`os.replace`, exactly like `orch.run_state.save_run`).
    This is safe ONLY because the caller MUST already hold this project's
    exclusive resume/recovery claim (see `orch.recovery_claim`) before
    ever calling this -- that claim, not an `O_EXCL` primitive here, is
    what serializes concurrent resume attempts and makes a plain
    read-verify-replace race-free.
    """
    existing = read_execution_lock(orch_dir)
    if existing is None:
        raise ExecutionLockOwnershipError(f"No execution lock exists for run '{run_id}' to resume.")
    if existing.run_id != run_id or existing.plan_id != plan_id:
        raise ExecutionLockOwnershipError(
            f"Execution lock belongs to run '{existing.run_id}' (plan '{existing.plan_id}'), not "
            f"run '{run_id}' (plan '{plan_id}')."
        )

    refreshed = ExecutionLock(
        schema_version=EXECUTION_LOCK_SCHEMA_VERSION,
        run_id=run_id,
        plan_id=plan_id,
        acquired_at=_utc_now_iso(),
        process_id=os.getpid(),
        host=_current_host(),
    )
    path = execution_lock_path(orch_dir)
    tmp_path = path.with_name(f"{path.name}.resume-tmp-{os.getpid()}")
    tmp_path.write_bytes(json.dumps(refreshed.to_dict(), indent=2).encode("utf-8"))
    os.replace(tmp_path, path)
    return refreshed


def release_execution_lock(orch_dir: Path | str, *, run_id: str) -> None:
    """Release the project's execution lock, but ONLY if `run_id` owns it.

    A no-op if no lock file exists (already released). Raises
    `ExecutionLockOwnershipError` if the persisted lock belongs to a
    DIFFERENT run_id -- this run must never remove another's lock (see
    module docstring "OWNERSHIP"). Raises `ExecutionLockCorruptionError`
    if the lock file exists but cannot be parsed -- never removed without
    first confirming ownership.
    """
    existing = read_execution_lock(orch_dir)
    if existing is None:
        return
    if existing.run_id != run_id:
        raise ExecutionLockOwnershipError(
            f"Refusing to release execution lock: it is owned by run '{existing.run_id}', not '{run_id}'."
        )
    path = execution_lock_path(orch_dir)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
