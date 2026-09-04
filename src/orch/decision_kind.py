"""Shared, schema-agnostic normalization of "what kind of decision is this".

`orch.orchestrator`'s `_drive` state machine needs to branch on "does this
decision delegate work, declare completion, ask a human, or give up" for
BOTH the freeform manager-decision schema (`orch.manager_decision.ManagerDecision`)
and the stage-scoped manager-decision schema
(`orch.stage_decision.StageManagerDecision`) -- see that module's docstring
for why these are two deliberately DISTINCT closed schemas (a stage-mode
manager has no vocabulary to declare the whole project complete) rather
than one shared type.

`DecisionKind` is the SHARED, NORMALIZED shape `_drive` actually branches
on, so its control-flow logic (worker task creation, run reservation,
execution, approval/provider-wait handling, iteration budget, duplicate
detection, capability blocking) is written exactly ONCE and reused by both
modes -- see `orch.orchestrator`'s module docstring "SHARED DRIVE, DISTINCT
DECISION SCHEMAS". Each concrete decision type maps its own closed
`decision_type` vocabulary onto this shared enum via a `.kind` property;
neither `_drive` nor `orch.worker_task.build_worker_task_from_decision`
needs to know which concrete schema produced the decision it is looking
at, only what `.kind` says.
"""

from __future__ import annotations

from enum import Enum
from typing import Protocol, runtime_checkable


class DecisionKind(str, Enum):
    """Normalized shape of a manager decision, shared across schemas."""

    DELEGATE = "delegate"
    COMPLETE = "complete"
    NEEDS_HUMAN_INPUT = "needs_human_input"
    CANNOT_PROCEED = "cannot_proceed"


@runtime_checkable
class ManagerDecisionLike(Protocol):
    """Structural shape both `ManagerDecision` and `StageManagerDecision`
    satisfy -- see module docstring. Consumed by
    `orch.worker_task.build_worker_task_from_decision` and
    `orch.orchestrator`'s shared `_drive` internals; never used to
    construct anything (both concrete types remain the only things ever
    instantiated and persisted).
    """

    kind: DecisionKind
    summary: str
    task_id: str
    objective: str
    instructions: str
    expected_outcome: str
    verification_expectations: tuple[str, ...]
    relevant_constraints: tuple[str, ...]
    questions: tuple[str, ...]
    reason: str
