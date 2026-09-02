"""Durable, atomic, one-active-recovery-per-project mutex.

Sequential idempotence (see `orch.crash_recovery`'s "IDEMPOTENCE") is not
enough on its own: two terminals running `orch recover` against the same
project at the same time could both read the same `PREPARED`/`APPLIED`
`FileChangeRecord`s, both decide the same file needs restoring, and race
each other writing it -- corrupting the very journal recovery exists to
trust. This module is the second, independent exclusive-create primitive
(alongside `orch.execution_lock`) that serializes recovery ITSELF: exactly
one `.orch/state/locks/recovery.json` may exist at a time, and its mere
existence on disk IS the claim, created with the identical `O_CREAT |
O_EXCL` atomic primitive `orch.execution_lock` uses -- never a "check,
then write" a second process could race.

DELIBERATELY INDEPENDENT OF `orch.execution_lock`: this module does not
import or share code with that one, even though the shape is nearly
identical. This mirrors the rest of Orch's safety-critical modules (see
e.g. `orch.file_application`'s module docstring on re-validating rather
than trusting an earlier check) -- a small amount of duplication here
keeps each lock file's on-disk format and failure modes independently
auditable, rather than coupling two different safety invariants ("one
active execution" and "one active recovery attempt") to a single shared
implementation that could develop a bug affecting both at once.

OWNERSHIP: `release_recovery_claim` only ever removes the claim file after
confirming its persisted `process_id` matches the caller's own -- this
claim is per-ATTEMPT (a specific `orch recover` invocation), not
per-run, since two different `orch recover` invocations could legitimately
target the SAME run_id one after another (the second retrying after the
first's incomplete/refused attempt) and must never be confused for one
another by identity.

RECLAIMING A CRASHED RECOVERY ATTEMPT: unlike `orch.execution_lock`
(which is reconciled only by the separate `orch recover` command), this
module exposes `clear_dead_recovery_claim`, used by `orch.crash_recovery`
ONLY after independently proving (via `orch.process_liveness`) that the
existing claim's owning process is `DEAD` -- never merely because the
claim looks old (see `orch.crash_recovery`'s "RECOVERY-CLAIM CRASH").
`clear_dead_recovery_claim` re-reads the claim and requires it to still
match EXACTLY what was inspected before removing it, closing the window
where a legitimate new claim could appear between the liveness check and
the removal.

REUSED AS A GENERAL PROJECT-OPERATION CLAIM: `orch.executor` also
acquires this SAME claim (via `acquire_recovery_claim`/
`clear_dead_recovery_claim`/`release_recovery_claim`, unchanged) to
serialize `orch approve`/`orch resume`/`orch reject` against each other
and against `orch recover` -- see `orch.executor`'s "CONCURRENCY". The
type/field/exception names here stayed "recovery"-scoped deliberately
(this module predates that reuse, and a rename would touch every
importer for naming aesthetics alone); callers that acquire this claim
for a non-recovery operation are responsible for phrasing their own
user-facing refusal messages generally, since `RecoveryClaimHeldError`'s
own default message still describes the holder as "recovering" a run.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.errors import OrchError

LOCKS_SUBDIR = "locks"
RECOVERY_CLAIM_FILENAME = "recovery.json"
RECOVERY_CLAIM_SCHEMA_VERSION = 1

_RECOVERY_CLAIM_KEYS: frozenset[str] = frozenset(
    {"schema_version", "run_id", "acquired_at", "process_id", "host"}
)

_ACQUIRE_RACE_RETRY_ATTEMPTS = 3


class RecoveryClaimCorruptionError(OrchError):
    """`.orch/state/locks/recovery.json` exists but is not valid Orch data.

    Never guessed around -- a corrupt claim is reported as data callers
    must handle explicitly, never silently treated as absent.
    """


class RecoveryClaimHeldError(OrchError):
    """Another recovery attempt already holds this project's recovery claim.

    `claim` is the existing claim's own parsed metadata (never
    fabricated), so a caller (see `orch.crash_recovery`) can inspect its
    `process_id`/`host` to decide whether that attempt is still alive.
    """

    def __init__(self, claim: "RecoveryClaim") -> None:
        self.claim = claim
        super().__init__(
            f"Project recovery claim is already held (recovering run '{claim.run_id}', "
            f"process {claim.process_id}, acquired {claim.acquired_at})."
        )


class RecoveryClaimOwnershipError(OrchError):
    """A release (or reclaim) was attempted without matching the claim's actual owner."""


def recovery_claim_path(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/locks/recovery.json` -- never creates it."""
    return Path(orch_dir) / "state" / LOCKS_SUBDIR / RECOVERY_CLAIM_FILENAME


@dataclass(frozen=True)
class RecoveryClaim:
    """One in-progress `orch recover` attempt's exclusive claim.

    `run_id` is which run this attempt is recovering -- informational
    only (see module docstring "OWNERSHIP": ownership for release/reclaim
    purposes is `process_id`, not `run_id`).
    """

    schema_version: int
    run_id: str
    acquired_at: str
    process_id: int
    host: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "acquired_at": self.acquired_at,
            "process_id": self.process_id,
            "host": self.host,
        }

    @staticmethod
    def from_dict(data: object) -> "RecoveryClaim":
        if not isinstance(data, dict):
            raise RecoveryClaimCorruptionError(
                f"Recovery claim must be a JSON object, got {type(data).__name__}."
            )
        unexpected = sorted(set(data.keys()) - _RECOVERY_CLAIM_KEYS)
        if unexpected:
            raise RecoveryClaimCorruptionError(
                f"Unexpected field(s) in recovery claim: {', '.join(unexpected)}."
            )

        schema_version = data.get("schema_version")
        if schema_version != RECOVERY_CLAIM_SCHEMA_VERSION:
            raise RecoveryClaimCorruptionError(
                f"Recovery claim has schema_version {schema_version!r}, but this Orch version only "
                f"understands schema_version {RECOVERY_CLAIM_SCHEMA_VERSION}."
            )
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise RecoveryClaimCorruptionError("Recovery claim is missing a non-empty 'run_id'.")
        acquired_at = data.get("acquired_at")
        if not isinstance(acquired_at, str) or not acquired_at:
            raise RecoveryClaimCorruptionError("Recovery claim is missing a non-empty 'acquired_at'.")
        process_id = data.get("process_id")
        if not isinstance(process_id, int) or isinstance(process_id, bool):
            raise RecoveryClaimCorruptionError("Recovery claim field 'process_id' must be an integer.")
        host = data.get("host")
        if host is not None and not isinstance(host, str):
            raise RecoveryClaimCorruptionError("Recovery claim field 'host' must be a string or null.")

        return RecoveryClaim(
            schema_version=schema_version, run_id=run_id, acquired_at=acquired_at, process_id=process_id, host=host
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_recovery_claim(orch_dir: Path | str) -> RecoveryClaim | None:
    """Return the project's current recovery claim, or `None` if unclaimed.

    Raises `RecoveryClaimCorruptionError` if a claim file exists but
    cannot be parsed -- never silently treated as absent.
    """
    path = recovery_claim_path(orch_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecoveryClaimCorruptionError(f"Could not read recovery claim '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RecoveryClaimCorruptionError(f"Recovery claim '{path}' is not valid JSON: {exc}") from exc
    return RecoveryClaim.from_dict(data)


def acquire_recovery_claim(orch_dir: Path | str, *, run_id: str, host: str | None) -> RecoveryClaim:
    """Atomically create the project's recovery claim for THIS process.

    Raises `RecoveryClaimHeldError` (carrying the existing claim's own
    metadata) if a claim already exists -- see module docstring for why
    this can never be split into a separate check and a separate write.
    Raises `RecoveryClaimCorruptionError` if a claim file exists but
    cannot be parsed (fails closed).
    """
    directory = recovery_claim_path(orch_dir).parent
    directory.mkdir(parents=True, exist_ok=True)
    path = recovery_claim_path(orch_dir)

    claim = RecoveryClaim(
        schema_version=RECOVERY_CLAIM_SCHEMA_VERSION,
        run_id=run_id,
        acquired_at=_utc_now_iso(),
        process_id=os.getpid(),
        host=host,
    )
    payload = json.dumps(claim.to_dict(), indent=2).encode("utf-8")

    for _ in range(_ACQUIRE_RACE_RETRY_ATTEMPTS):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            existing = read_recovery_claim(orch_dir)
            if existing is not None:
                raise RecoveryClaimHeldError(existing)
            continue  # existed at O_EXCL time, gone by the time we read it back -- retry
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
            return claim

    raise RecoveryClaimCorruptionError(
        f"Could not determine recovery claim state under '{path}' after repeated attempts."
    )


def release_recovery_claim(orch_dir: Path | str, *, process_id: int) -> None:
    """Release the project's recovery claim, but ONLY if `process_id` owns it.

    A no-op if no claim file exists. Raises `RecoveryClaimOwnershipError`
    if the persisted claim belongs to a different process -- never
    removed without confirming ownership. Raises
    `RecoveryClaimCorruptionError` if the claim exists but cannot be
    parsed.
    """
    existing = read_recovery_claim(orch_dir)
    if existing is None:
        return
    if existing.process_id != process_id:
        raise RecoveryClaimOwnershipError(
            f"Refusing to release recovery claim: it is owned by process {existing.process_id}, "
            f"not {process_id}."
        )
    path = recovery_claim_path(orch_dir)
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def clear_dead_recovery_claim(orch_dir: Path | str, expected_claim: RecoveryClaim) -> None:
    """Forcibly remove a recovery claim whose owner has ALREADY been proven
    `DEAD` (by the caller, via `orch.process_liveness` -- never decided
    here). Re-reads the claim first: if it is already absent, the desired
    end state (no claim) already holds, and this is a no-op -- NOT an
    error (someone else, e.g. a concurrent reclaimer, may have already
    cleared it). If a claim IS present, it must still match
    `expected_claim` EXACTLY before being removed -- closes the window
    where a legitimate NEW claim could have appeared between the caller's
    liveness check and this call; raises `RecoveryClaimOwnershipError` in
    that case (nothing removed).
    """
    path = recovery_claim_path(orch_dir)
    current = read_recovery_claim(orch_dir)
    if current is None:
        return
    if current != expected_claim:
        raise RecoveryClaimOwnershipError(
            "Recovery claim changed since it was last inspected; refusing to clear it."
        )
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
