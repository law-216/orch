"""Phase 4B M8 -- durable update install state machine persistence.

STATES: `IDLE -> CHECKING -> UPDATE_AVAILABLE -> DOWNLOADING -> VERIFYING ->
READY_TO_INSTALL -> INSTALLING -> RESTART_PENDING`, plus `FAILED` (reachable
from any state). This module is PURE PERSISTENCE -- it does not decide when
a transition is valid; `orch.updater.service` (and, for the final
`INSTALLING -> RESTART_PENDING` step, `orch.updater.helper`) are the only
callers that ever construct a new `UpdateStateRecord` and call
`save_state`.

NEVER INFER SUCCESS FROM A FILE'S EXISTENCE: a persisted `READY_TO_INSTALL`/
`DOWNLOADING`/`VERIFYING` record is a CLAIM, not proof -- `orch.updater
.service`'s own startup path re-verifies the staged artifact referenced by
`staged_path`/`staged_sha256` before ever trusting that claim again (a
process could have crashed, or the file could have been tampered with,
between when this was written and when it is next read). This module itself
never re-validates the artifact; it only stores whatever the caller most
recently proved to be true.

ATOMIC WRITES, CLOSED SCHEMA, FAILS SAFE ON CORRUPTION: same conventions as
every other persisted-state module in this codebase (see
`orch.updater.preferences`'s identical docstring section) -- but a corrupt
STATE file is treated by `read_state` as `IDLE` (never as
`READY_TO_INSTALL`/`INSTALLING`), because assuming "no update in progress"
is the safe direction here, unlike preferences (see `read_state`).
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from orch.errors import OrchError
from orch.user_dirs import get_orch_home

STATE_SCHEMA_VERSION = 1
_STATE_FILENAME = "update-state.json"
_STATE_KEYS = frozenset(
    {
        "schema_version",
        "status",
        "channel",
        "target_version",
        "staged_path",
        "staged_sha256",
        "staged_size",
        "release_notes_url",
        "failure_reason",
        "updated_at",
    }
)


class UpdateStatus(str, Enum):
    IDLE = "idle"
    CHECKING = "checking"
    UPDATE_AVAILABLE = "update_available"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    READY_TO_INSTALL = "ready_to_install"
    INSTALLING = "installing"
    RESTART_PENDING = "restart_pending"
    FAILED = "failed"


class UpdateStateCorruptionError(OrchError):
    """`<ORCH_HOME>/update-state.json` exists but could not be read as
    valid JSON at all (an OS-level read failure, e.g. a permissions
    problem) -- distinct from a merely-malformed-but-readable file, which
    `read_state` instead treats as `IDLE` (see module docstring)."""


def default_state_path(*, orch_home: Path | None = None) -> Path:
    return (orch_home if orch_home is not None else get_orch_home()) / _STATE_FILENAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class UpdateStateRecord:
    schema_version: int
    status: UpdateStatus
    channel: str | None
    target_version: str | None
    staged_path: str | None
    staged_sha256: str | None
    staged_size: int | None
    release_notes_url: str | None
    failure_reason: str | None
    updated_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "status": self.status.value,
            "channel": self.channel,
            "target_version": self.target_version,
            "staged_path": self.staged_path,
            "staged_sha256": self.staged_sha256,
            "staged_size": self.staged_size,
            "release_notes_url": self.release_notes_url,
            "failure_reason": self.failure_reason,
            "updated_at": self.updated_at,
        }

    @staticmethod
    def from_dict(data: object) -> "UpdateStateRecord":
        if not isinstance(data, dict):
            raise ValueError(f"Update state must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _STATE_KEYS)
        if unexpected:
            raise ValueError(f"Unexpected field(s) in update state: {', '.join(unexpected)}.")
        missing = sorted(_STATE_KEYS - set(data.keys()))
        if missing:
            raise ValueError(f"Update state is missing field(s): {', '.join(missing)}.")

        schema_version = data["schema_version"]
        if schema_version != STATE_SCHEMA_VERSION:
            raise ValueError(f"Update state has unsupported schema_version {schema_version!r}.")
        status_raw = data["status"]
        if not isinstance(status_raw, str):
            raise ValueError("Update state field 'status' must be a string.")
        try:
            status = UpdateStatus(status_raw)
        except ValueError:
            raise ValueError(f"Update state 'status' {status_raw!r} is not recognized.") from None

        for field in (
            "channel", "target_version", "staged_path", "staged_sha256", "release_notes_url", "failure_reason",
        ):
            if data[field] is not None and not isinstance(data[field], str):
                raise ValueError(f"Update state field {field!r} must be a string or null.")
        staged_size = data["staged_size"]
        if staged_size is not None and (not isinstance(staged_size, int) or isinstance(staged_size, bool)):
            raise ValueError("Update state field 'staged_size' must be an integer or null.")
        updated_at = data["updated_at"]
        if not isinstance(updated_at, str) or not updated_at:
            raise ValueError("Update state is missing a non-empty 'updated_at'.")

        return UpdateStateRecord(
            schema_version=schema_version,
            status=status,
            channel=data["channel"],
            target_version=data["target_version"],
            staged_path=data["staged_path"],
            staged_sha256=data["staged_sha256"],
            staged_size=staged_size,
            release_notes_url=data["release_notes_url"],
            failure_reason=data["failure_reason"],
            updated_at=updated_at,
        )


def idle_state() -> UpdateStateRecord:
    return UpdateStateRecord(
        schema_version=STATE_SCHEMA_VERSION,
        status=UpdateStatus.IDLE,
        channel=None,
        target_version=None,
        staged_path=None,
        staged_sha256=None,
        staged_size=None,
        release_notes_url=None,
        failure_reason=None,
        updated_at=_utc_now_iso(),
    )


def read_state(path: Path | str | None = None) -> UpdateStateRecord:
    """Return the current update state.

    A MISSING file returns `idle_state()`. A file that exists but is not
    valid JSON, or an OS-level read failure, raises
    `UpdateStateCorruptionError`. A file that IS valid JSON but does not
    match the expected schema (a genuinely malformed/tampered record) is
    treated as `idle_state()` rather than raised -- see module docstring:
    "assuming no update is in progress" is the safe direction for this
    particular file, unlike `orch.updater.preferences`'s corruption
    handling, because the worst consequence of wrongly assuming `IDLE` is
    an extra check/download, never an unverified install.
    """
    resolved = Path(path) if path is not None else default_state_path()
    try:
        raw = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return idle_state()
    except OSError as exc:
        raise UpdateStateCorruptionError(f"Could not read update state '{resolved}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return idle_state()
    try:
        return UpdateStateRecord.from_dict(data)
    except ValueError:
        return idle_state()


def save_state(record: UpdateStateRecord, *, path: Path | str | None = None) -> None:
    """Atomically persist `record` -- same tmp-file + `os.replace` pattern
    used throughout this codebase's other persisted state."""
    resolved = Path(path) if path is not None else default_state_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = record.to_dict()

    tmp_path = resolved.with_name(resolved.name + f".tmp-{uuid.uuid4().hex}")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, resolved)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
