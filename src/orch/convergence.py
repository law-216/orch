"""Evidence fingerprinting, delta tracking, and no-progress (convergence)
detection for one orchestration session's bounded iteration loop.

WHY THIS EXISTS: the first live stage-driven roadmap smoke showed a Final
Verification stage delegate variations of the same "inspect files, run
tests, produce evidence matrix" work across all 7 bounded attempts without
Orch ever noticing nothing new was being learned. This module gives
`orch.orchestrator` a deterministic, provider-independent way to detect
that: a stable hash of an iteration's MATERIAL evidence state (never IDs or
timestamps, which change every iteration regardless of real progress), and
a stable hash of what the manager delegated (normalized so trivial wording
changes don't defeat detection).

SAFETY INVARIANT: this module only ever computes facts and a boolean
recommendation (`should_force_convergence_evaluation`) -- it never itself
decides a session is complete. `orch.orchestrator` alone still requires an
actual `STAGE_COMPLETE`/`GOAL_ALREADY_COMPLETE`-kind manager decision before
a session's status can become one of the `*_COMPLETE` statuses; see that
module's "CONVERGENCE ENFORCEMENT, NOT INFERENCE".
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import Enum

from orch.errors import OrchestrationStateCorruptionError

# Small and intentional -- see this milestone's design notes "NO-PROGRESS
# THRESHOLD". Do not wait for a full stage-attempt iteration budget before
# recognizing repeated equivalent work.
NO_PROGRESS_THRESHOLD = 3

_WHITESPACE_RE = re.compile(r"\s+")
_PUNCTUATION_RE = re.compile(r"[^\w\s]")


def _stable_hash(payload: object) -> str:
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def evidence_fingerprint(payload: dict) -> str:
    """A stable SHA-256 hex digest of `payload`.

    `payload` must already be normalized by the caller (see
    `orch.orchestration_evidence.OrchestrationEvidence.to_fingerprint_payload`)
    to exclude run IDs, plan IDs, and timestamps -- a new run ID alone must
    never change this fingerprint, only genuinely new material evidence
    (a file hash, a test outcome, a resolved question, a human answer, an
    acceptance-criterion verification status, ...).
    """
    return _stable_hash(payload)


def objective_fingerprint(objective: str, instructions: str = "") -> str:
    """A stable SHA-256 hex digest of a manager-delegated objective,
    normalized (case-folded, punctuation-stripped, whitespace-collapsed) so
    a trivially reworded but substantively identical objective still
    produces the SAME fingerprint -- see this milestone's design notes
    "OBJECTIVE FINGERPRINT" for why a real provider call is not used here
    (deterministic, offline, no billing exposure).
    """
    combined = f"{objective}\n{instructions}"
    normalized = _PUNCTUATION_RE.sub("", combined.lower())
    normalized = _WHITESPACE_RE.sub(" ", normalized).strip()
    return _stable_hash(normalized)


class ConvergenceEvidenceProgress(str, Enum):
    """A coarse, GUI-renderable summary of the most recent convergence
    check -- see `orch.roadmap_orchestrator.StageView` for where this is
    surfaced.
    """

    NEW_EVIDENCE = "new_evidence"
    NO_PROGRESS = "no_progress"
    CONVERGENCE_WARNING = "convergence_warning"
    CONVERGENCE_BLOCKED = "convergence_blocked"


_CONVERGENCE_RECORD_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "iteration",
        "objective_fingerprint",
        "evidence_fingerprint_before",
        "evidence_fingerprint_after",
        "material_delta",
        "manager_decision_kind",
    }
)


@dataclass(frozen=True)
class ConvergenceRecord:
    """One iteration's convergence bookkeeping -- durable, appended to
    `orch.orchestration_session.OrchestrationSession.convergence_log`, one
    entry per manager evaluation. `material_delta` is the single fact
    `evaluate_no_progress` below reads; everything else is evidence for a
    human/GUI to understand WHY a no-progress determination was made.
    """

    iteration: int
    objective_fingerprint: str
    evidence_fingerprint_before: str
    evidence_fingerprint_after: str
    material_delta: bool
    manager_decision_kind: str

    def to_dict(self) -> dict[str, object]:
        return {
            "iteration": self.iteration,
            "objective_fingerprint": self.objective_fingerprint,
            "evidence_fingerprint_before": self.evidence_fingerprint_before,
            "evidence_fingerprint_after": self.evidence_fingerprint_after,
            "material_delta": self.material_delta,
            "manager_decision_kind": self.manager_decision_kind,
        }

    @staticmethod
    def from_dict(data: object) -> "ConvergenceRecord":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed convergence record: {data!r}")
        unexpected = sorted(set(data.keys()) - _CONVERGENCE_RECORD_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in convergence record: {', '.join(unexpected)}.")

        iteration = data.get("iteration")
        if not isinstance(iteration, int) or isinstance(iteration, bool):
            raise OrchestrationStateCorruptionError("Convergence record field 'iteration' must be an integer.")

        def _string(key: str) -> str:
            value = data.get(key)
            if not isinstance(value, str):
                raise OrchestrationStateCorruptionError(f"Convergence record field '{key}' must be a string.")
            return value

        material_delta = data.get("material_delta")
        if not isinstance(material_delta, bool):
            raise OrchestrationStateCorruptionError("Convergence record field 'material_delta' must be a boolean.")

        return ConvergenceRecord(
            iteration=iteration,
            objective_fingerprint=_string("objective_fingerprint"),
            evidence_fingerprint_before=_string("evidence_fingerprint_before"),
            evidence_fingerprint_after=_string("evidence_fingerprint_after"),
            material_delta=material_delta,
            manager_decision_kind=_string("manager_decision_kind"),
        )


def build_convergence_record(
    *,
    iteration: int,
    objective: str,
    instructions: str,
    evidence_payload_before: dict,
    evidence_payload_after: dict,
    manager_decision_kind: str,
) -> ConvergenceRecord:
    fp_before = evidence_fingerprint(evidence_payload_before)
    fp_after = evidence_fingerprint(evidence_payload_after)
    return ConvergenceRecord(
        iteration=iteration,
        objective_fingerprint=objective_fingerprint(objective, instructions),
        evidence_fingerprint_before=fp_before,
        evidence_fingerprint_after=fp_after,
        material_delta=fp_before != fp_after,
        manager_decision_kind=manager_decision_kind,
    )


def should_force_convergence_evaluation(convergence_log: tuple[ConvergenceRecord, ...]) -> bool:
    """True when the last `NO_PROGRESS_THRESHOLD` records share the same
    `objective_fingerprint` AND none of them recorded a material evidence
    delta -- see module docstring. Never itself stops anything; the caller
    (`orch.orchestrator`) decides what a forced evaluation means.
    """
    if len(convergence_log) < NO_PROGRESS_THRESHOLD:
        return False
    recent = convergence_log[-NO_PROGRESS_THRESHOLD:]
    same_objective = len({r.objective_fingerprint for r in recent}) == 1
    no_progress = all(not r.material_delta for r in recent)
    return same_objective and no_progress


def is_equivalent_objective(objective: str, instructions: str, convergence_log: tuple[ConvergenceRecord, ...]) -> bool:
    """True when `(objective, instructions)`'s fingerprint matches the most
    recent `NO_PROGRESS_THRESHOLD` records' shared objective fingerprint --
    used to detect a manager's forced-convergence-evaluation decision that
    is STILL an equivalent re-delegation (see this milestone's design notes
    "FORCED CONVERGENCE EVALUATION" / "CONVERGENCE BLOCK"). Returns `False`
    (never equivalent) if there is no such repeated-objective run yet.
    """
    if len(convergence_log) < NO_PROGRESS_THRESHOLD:
        return False
    recent = convergence_log[-NO_PROGRESS_THRESHOLD:]
    fingerprints = {r.objective_fingerprint for r in recent}
    if len(fingerprints) != 1:
        return False
    return objective_fingerprint(objective, instructions) == next(iter(fingerprints))
