"""Structured, exactly-bound approval-request state for human-in-the-loop pauses.

`ApprovalRequest` is pure state -- creating one never causes anything to
execute. It exists so a future GUI has a stable, provider-independent
shape to render an "approve this step" card from, and so `orch.executor`
has a durable record of exactly what was asked and how a human answered,
embedded on the `RunRecord` that requested it (see
`orch.run_model.RunRecord.approval_requests`).

APPROVAL IS NOT PERMISSION ESCALATION -- EXACT BINDING ONLY: an approval
may satisfy `HUMAN_APPROVAL_REQUIRED` for the EXACT step it was requested
for, and nothing else. `run_id`/`plan_id`/`step_id`/`action_type`/`targets`
(and `command_spec`, for a command-bearing step) together are the
approval's full binding identity -- see `orch.executor._find_valid_approval`,
the only place an `ApprovalRequest` is ever matched against a live
`PlanStep` before being trusted. A field changing in ANY way (a different
step, a changed target set, a changed command) makes a previously-recorded
approval no longer match -- there is no fuzzy or partial-credit matching.
`targets` is stored as a `tuple[str, ...]` in the step's own declared
order, exactly mirroring `PlanStep.target_paths` (never sorted/deduplicated
here -- comparing tuples directly is simplest and already exact for the
values Orch itself produces from `PlanStep.target_paths`, which is itself
never sorted/deduplicated by `orch.plan_model`).

AI/PROVIDER OUTPUT IS NEVER AUTHORITATIVE FOR APPROVAL STATE: nothing here
is ever constructed from an AI response. `status` only ever transitions via
`orch.run_model.decide_approval`, called exclusively from
`orch.approval_service` in response to an EXPLICIT `orch approve`/
`orch reject` CLI invocation -- never inferred from a provider's output,
free text, or any other implicit signal.

IMMUTABLE ONCE DECIDED: `PENDING -> APPROVED` and `PENDING -> REJECTED` are
the only legal transitions (see `decide_approval`); once `APPROVED` or
`REJECTED`, a decision is final -- there is no revocation or flip-flop path
in this milestone (see `orch.approval_service`'s idempotence handling for
what a repeated `orch approve`/`orch reject` call does instead).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum

from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError, RunStateCorruptionError

_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "approval_id",
        "run_id",
        "plan_id",
        "step_id",
        "action_type",
        "targets",
        "command_spec",
        "reason",
        "requested_at",
        "status",
        "decided_at",
        "decision_note",
    }
)


class ApprovalStatus(str, Enum):
    """The lifecycle of a single `ApprovalRequest`. See module docstring
    "IMMUTABLE ONCE DECIDED" -- `APPROVED`/`REJECTED` are both terminal.
    """

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


def new_approval_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class ApprovalRequest:
    """A single human-approval request for one EXACT step of one EXACT run.

    `plan_id`/`targets`/`command_spec` (together with `run_id`/`step_id`/
    `action_type`) are this request's full binding identity -- see module
    docstring. `targets` is always `PlanStep.target_paths` verbatim, never
    re-derived or normalized differently at approve/resume time.
    `decided_at`/`decision_note` are `None` exactly when `status` is
    `PENDING`; `decision_note` is always optional human-supplied free text
    even once decided (an approval/rejection needs no note to be valid).
    """

    approval_id: str
    run_id: str
    plan_id: str
    step_id: str
    action_type: str
    targets: tuple[str, ...]
    command_spec: CommandSpec | None
    reason: str
    requested_at: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_at: str | None = None
    decision_note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "approval_id": self.approval_id,
            "run_id": self.run_id,
            "plan_id": self.plan_id,
            "step_id": self.step_id,
            "action_type": self.action_type,
            "targets": list(self.targets),
            "command_spec": self.command_spec.to_dict() if self.command_spec is not None else None,
            "reason": self.reason,
            "requested_at": self.requested_at,
            "status": self.status.value,
            "decided_at": self.decided_at,
            "decision_note": self.decision_note,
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

        def _optional_string(key: str) -> str | None:
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                raise RunStateCorruptionError(f"Approval request field '{key}' must be a string or null.")
            return value

        raw_targets = data.get("targets")
        if not isinstance(raw_targets, list) or not all(isinstance(t, str) for t in raw_targets):
            raise RunStateCorruptionError("Approval request field 'targets' must be a list of strings.")

        raw_command_spec = data.get("command_spec")
        command_spec: CommandSpec | None = None
        if raw_command_spec is not None:
            try:
                command_spec = CommandSpec.from_dict(raw_command_spec)
            except InvalidCommandSpecError as exc:
                raise RunStateCorruptionError(f"Approval request has a malformed command_spec: {exc}") from exc

        raw_status = data.get("status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in ApprovalStatus}:
            raise RunStateCorruptionError(f"Approval request has an unrecognized status {raw_status!r}.")

        return ApprovalRequest(
            approval_id=_string("approval_id"),
            run_id=_string("run_id"),
            plan_id=_string("plan_id"),
            step_id=_string("step_id"),
            action_type=_string("action_type"),
            targets=tuple(raw_targets),
            command_spec=command_spec,
            reason=_string("reason"),
            requested_at=_string("requested_at"),
            status=ApprovalStatus(raw_status),
            decided_at=_optional_string("decided_at"),
            decision_note=_optional_string("decision_note"),
        )
