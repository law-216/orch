"""Durable, atomic, one-live-Orch-UI-process-at-a-time singleton lock
(Phase 4B M7).

Mirrors `orch.execution_lock`/`orch.recovery_claim`'s exact atomic-create
(`O_CREAT | O_EXCL`), ownership-checked-release, and liveness-checked
stale-reclaim discipline -- deliberately NOT sharing code with either
(see `orch.recovery_claim`'s own docstring on why this codebase keeps each
lock-inspecting module's on-disk format/failure modes independently
auditable) -- just at a different, GLOBAL scope: `orch.execution_lock`
answers "is THIS PROJECT mid-run"; this module answers "is an Orch UI
backend already running ANYWHERE on this machine", which `orch.cli
._cmd_ui` needs so a second `orch ui`/`OrchLauncher.exe` launch reuses the
first instance instead of racing it for a port.

RACE-SAFE STALE RECLAMATION (the reason this module exists rather than
"read the lock, if the pid looks dead just delete it"): a lock file
surviving on disk could belong to a genuinely live process OR one that
crashed without releasing it. `acquire_or_find_running_instance` never
trusts a bare "looks old" heuristic -- it uses the SAME authoritative
`orch.process_liveness.check_process_liveness` signal (host-matched
exactly like `orch.crash_recovery`/`orch.active_run_guard` already do)
before ever clearing anything, and even then only clears a lock that
STILL matches what was just inspected (see `_clear_dead_instance_lock`,
identical to `orch.recovery_claim.clear_dead_recovery_claim`'s own
re-read-and-compare guard) -- closing the window where a legitimate new
lock could appear between the liveness check and the removal. Two
processes racing to launch converge to exactly one acquiring the lock;
the other observes that fresh, definitely-alive lock and reuses it,
never re-clearing it.

CONTROL ID: `control_id` is a random, unpredictable, user-local token
(`secrets.token_urlsafe`) generated fresh on every acquire -- see
`orch.api.routes.system`'s shutdown route, which requires a caller to
present this exact value before it will set Uvicorn's `should_exit`.
It is NOT a provider credential and is never sent anywhere but a loopback
request on this same machine; it exists purely so an unrelated process
(or a malicious website, even one that somehow got a loopback request
through) cannot shut Orch down without also knowing this instance's own
locally-generated secret.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from orch.errors import OrchError
from orch.process_liveness import ProcessLiveness, check_process_liveness, current_host
from orch.user_dirs import get_orch_home

# Mirrors `orch.crash_recovery.LivenessChecker` -- an independent,
# identically-shaped alias rather than a shared import (see module
# docstring on why this codebase's paired lock modules stay decoupled).
LivenessChecker = Callable[[int], ProcessLiveness]

INSTANCE_LOCK_FILENAME = "instance.json"
INSTANCE_LOCK_SCHEMA_VERSION = 1

_INSTANCE_LOCK_KEYS: frozenset[str] = frozenset(
    {"schema_version", "process_id", "machine_host", "bind_host", "port", "control_id", "acquired_at"}
)

_ACQUIRE_RACE_RETRY_ATTEMPTS = 2  # one direct attempt, one retry after a successful reclaim


class InstanceLockCorruptionError(OrchError):
    """`<ORCH_HOME>/instance.json` exists but is not valid Orch lock data.

    Never guessed around -- see `orch.execution_lock`'s identical
    "OWNERSHIP" policy.
    """


class InstanceLockOwnershipError(OrchError):
    """A release/reclaim was attempted without matching the lock's actual
    current content -- never removed/replaced without confirming that."""


def default_instance_lock_path() -> Path:
    return get_orch_home() / INSTANCE_LOCK_FILENAME


@dataclass(frozen=True)
class InstanceLock:
    """One running Orch UI backend's singleton claim, exactly as persisted."""

    schema_version: int
    process_id: int
    machine_host: str | None
    bind_host: str
    port: int
    control_id: str
    acquired_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "process_id": self.process_id,
            "machine_host": self.machine_host,
            "bind_host": self.bind_host,
            "port": self.port,
            "control_id": self.control_id,
            "acquired_at": self.acquired_at,
        }

    @staticmethod
    def from_dict(data: object) -> "InstanceLock":
        if not isinstance(data, dict):
            raise InstanceLockCorruptionError(f"Instance lock must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _INSTANCE_LOCK_KEYS)
        if unexpected:
            raise InstanceLockCorruptionError(f"Unexpected field(s) in instance lock: {', '.join(unexpected)}.")

        schema_version = data.get("schema_version")
        if schema_version != INSTANCE_LOCK_SCHEMA_VERSION:
            raise InstanceLockCorruptionError(
                f"Instance lock has schema_version {schema_version!r}, but this Orch version only "
                f"understands schema_version {INSTANCE_LOCK_SCHEMA_VERSION}."
            )
        process_id = data.get("process_id")
        if not isinstance(process_id, int) or isinstance(process_id, bool):
            raise InstanceLockCorruptionError("Instance lock field 'process_id' must be an integer.")
        machine_host = data.get("machine_host")
        if machine_host is not None and not isinstance(machine_host, str):
            raise InstanceLockCorruptionError("Instance lock field 'machine_host' must be a string or null.")
        bind_host = data.get("bind_host")
        if not isinstance(bind_host, str) or not bind_host:
            raise InstanceLockCorruptionError("Instance lock is missing a non-empty 'bind_host'.")
        port = data.get("port")
        if not isinstance(port, int) or isinstance(port, bool):
            raise InstanceLockCorruptionError("Instance lock field 'port' must be an integer.")
        control_id = data.get("control_id")
        if not isinstance(control_id, str) or not control_id:
            raise InstanceLockCorruptionError("Instance lock is missing a non-empty 'control_id'.")
        acquired_at = data.get("acquired_at")
        if not isinstance(acquired_at, str) or not acquired_at:
            raise InstanceLockCorruptionError("Instance lock is missing a non-empty 'acquired_at'.")

        return InstanceLock(
            schema_version=schema_version, process_id=process_id, machine_host=machine_host,
            bind_host=bind_host, port=port, control_id=control_id, acquired_at=acquired_at,
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_instance_lock(path: Path | str | None = None) -> InstanceLock | None:
    """Return the current instance lock, or `None` if none exists.

    Raises `InstanceLockCorruptionError` if a lock file exists but cannot
    be parsed -- never silently treated as absent (see module docstring).
    """
    resolved = Path(path) if path is not None else default_instance_lock_path()
    try:
        raw = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise InstanceLockCorruptionError(f"Could not read instance lock '{resolved}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InstanceLockCorruptionError(f"Instance lock '{resolved}' is not valid JSON: {exc}") from exc
    return InstanceLock.from_dict(data)


class _InstanceLockHeldError(OrchError):
    """Internal: raised by `_acquire_once` -- never escapes this module."""

    def __init__(self, lock: InstanceLock) -> None:
        self.lock = lock
        super().__init__(f"Instance lock already held by process {lock.process_id}.")


def _acquire_once(path: Path, *, bind_host: str, port: int) -> InstanceLock:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = InstanceLock(
        schema_version=INSTANCE_LOCK_SCHEMA_VERSION,
        process_id=os.getpid(),
        machine_host=current_host(),
        bind_host=bind_host,
        port=port,
        control_id=secrets.token_urlsafe(32),
        acquired_at=_utc_now_iso(),
    )
    payload = json.dumps(lock.to_dict(), indent=2).encode("utf-8")
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        existing = read_instance_lock(path)  # may itself raise InstanceLockCorruptionError
        if existing is not None:
            raise _InstanceLockHeldError(existing)
        # Existed at O_EXCL time, gone by the time we read it back -- an
        # extremely narrow window (its owner released it), not evidence
        # either way about a NEW acquire; caller retries.
        raise _InstanceLockHeldError(lock) from None  # placeholder never surfaced -- caller retries acquire directly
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


def _clear_dead_instance_lock(path: Path, expected: InstanceLock) -> None:
    """Mirrors `orch.recovery_claim.clear_dead_recovery_claim` exactly --
    re-reads first (absent is a no-op, not an error -- a concurrent
    reclaimer may have already cleared it), and only removes a lock that
    STILL matches `expected` exactly, raising `InstanceLockOwnershipError`
    otherwise (nothing removed) -- see module docstring "RACE-SAFE STALE
    RECLAMATION".
    """
    current = read_instance_lock(path)
    if current is None:
        return
    if current != expected:
        raise InstanceLockOwnershipError("Instance lock changed since it was last inspected; refusing to clear it.")
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _resolve_liveness(machine_host: str | None, process_id: int, checker: LivenessChecker) -> ProcessLiveness:
    """Mirrors `orch.crash_recovery`/`orch.active_run_guard`'s identical
    host-matching liveness gate -- see either module's docstring for why
    a host mismatch (or `None`) can never be resolved by a local PID
    check."""
    if machine_host is None or machine_host != current_host():
        return ProcessLiveness.UNKNOWN
    return checker(process_id)


@dataclass(frozen=True)
class InstanceLockOutcome:
    """Result of `acquire_or_find_running_instance` -- exactly one of
    `status`'s three meanings ever applies:

      - `"acquired"`: THIS process now owns the lock (`lock` is its own
        fresh claim) -- proceed to bind `lock.bind_host`/`lock.port`.
      - `"already_running"`: a DIFFERENT, live process already owns it
        (`lock` is ITS claim) -- reuse `lock.bind_host`/`lock.port`,
        never start a second backend.
      - `"corrupt"`: the lock file exists but could not be parsed, and a
        stale-vs-live determination is therefore impossible -- fails
        closed (`lock` is `None`; `error` carries a truthful message).
    """

    status: Literal["acquired", "already_running", "corrupt"]
    lock: InstanceLock | None
    error: str | None = None


def acquire_or_find_running_instance(
    *,
    bind_host: str,
    port: int,
    path: Path | str | None = None,
    liveness_checker: LivenessChecker = check_process_liveness,
) -> InstanceLockOutcome:
    """The one entry point `orch.cli._cmd_ui` uses. See module docstring
    "RACE-SAFE STALE RECLAMATION" for the concurrency guarantee this
    provides.
    """
    resolved_path = Path(path) if path is not None else default_instance_lock_path()

    for _ in range(_ACQUIRE_RACE_RETRY_ATTEMPTS):
        try:
            existing = read_instance_lock(resolved_path)
        except InstanceLockCorruptionError as exc:
            return InstanceLockOutcome(status="corrupt", lock=None, error=str(exc))

        if existing is None:
            try:
                lock = _acquire_once(resolved_path, bind_host=bind_host, port=port)
            except _InstanceLockHeldError:
                continue  # someone else won the create between our read and our acquire -- loop and re-inspect
            return InstanceLockOutcome(status="acquired", lock=lock)

        liveness = _resolve_liveness(existing.machine_host, existing.process_id, liveness_checker)
        if liveness != ProcessLiveness.DEAD:
            # ALIVE or UNKNOWN -- fail closed toward "already running";
            # never guess a stale lock is safe to steal.
            return InstanceLockOutcome(status="already_running", lock=existing)

        try:
            _clear_dead_instance_lock(resolved_path, existing)
        except InstanceLockOwnershipError:
            pass  # someone else already reclaimed/replaced it -- retry the read+acquire below
        continue

    return InstanceLockOutcome(
        status="corrupt", lock=None,
        error=f"Could not determine instance lock state under '{resolved_path}' after repeated attempts.",
    )


def release_instance_lock(lock: InstanceLock, *, path: Path | str | None = None) -> None:
    """Release the instance lock, but ONLY if `lock.process_id` still
    matches what is currently persisted -- mirrors
    `orch.execution_lock.release_execution_lock`'s ownership discipline
    exactly. A no-op if no lock file exists (already released).
    """
    resolved_path = Path(path) if path is not None else default_instance_lock_path()
    current = read_instance_lock(resolved_path)
    if current is None:
        return
    if current.process_id != lock.process_id:
        raise InstanceLockOwnershipError(
            f"Refusing to release instance lock: it is owned by process {current.process_id}, "
            f"not {lock.process_id}."
        )
    try:
        os.remove(resolved_path)
    except FileNotFoundError:
        pass
