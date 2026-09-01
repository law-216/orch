"""Structured approval-request state for a future human-in-the-loop GUI.

`ApprovalRequest` is pure state -- creating one never causes anything to
execute, and nothing in this milestone ever creates one automatically (no
executor exists yet; see `orch.run_model`/`orch.run_creation`). It exists
so a future GUI has a stable, provider-independent shape to render an
"approve this step" card from, and so a future executor has a durable
record of what was asked and how a human answered, embedded on the
`RunRecord` that requested it (see `orch.run_model.RunRecord.approval_requests`).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.errors import RunStateCorruptionError

_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"approval_id", "run_id", "step_id", "action_type", "reason", "requested_at", "status", "decided_at"}
)


class ApprovalStatus(str, Enum):
    """The lifecycle of a single `ApprovalRequest`."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass(frozen=True)
class ApprovalRequest:
    """A single human-approval request for one step of one run.

    `decided_at` is `None` exactly when `status` is `PENDING`, and set
    exactly when it is `APPROVED`/`REJECTED` -- see
    `orch.run_model.decide_approval`, the only function that transitions
    one of these once created.
    """

    approval_id: str
    run_id: str
    step_id: str
    action_type: str
    reason: str
    requested_at: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "approval_id": self.approval_id,
            "run_id": self.run_id,
            "step_id": self.step_id,
            "action_type": self.action_type,
            "reason": self.reason,
            "requested_at": self.requested_at,
            "status": self.status.value,
            "decided_at": self.decided_at,
        }

    @staticmethod
    def from_dict(data: object) -> "ApprovalRequest":
        if not isinstance(data, dict):
            raise RunStateCorruptionError(f"Malformed approval request entry: {data!r}")
        unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unexpected:
            raise RunStateCorruptionError(f"Unexpected field(s) in approval request: {', '.join(unexpected)}.")

        def _string(key: str) -> str:
            value = data.get(key)
            if not isinstance(value, str) or not value:
                raise RunStateCorruptionError(f"Approval request is missing a non-empty '{key}'.")
            return value

        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in ApprovalStatus}:
            raise RunStateCorruptionError(f"Approval request has an unrecognized status {raw_status!r}.")
        decided_at = data.get("decided_at")
        if decided_at is not None and not isinstance(decided_at, str):
            raise RunStateCorruptionError("Approval request field 'decided_at' must be a string or null.")

        return ApprovalRequest(
            approval_id=_string("approval_id"),
            run_id=_string("run_id"),
            step_id=_string("step_id"),
            action_type=_string("action_type"),
            reason=_string("reason"),
            requested_at=_string("requested_at"),
            status=ApprovalStatus(raw_status),
            decided_at=decided_at,
        )
