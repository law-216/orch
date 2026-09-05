"""Deterministic acceptance-criterion verification and durable stage
evidence summaries -- see this milestone's "STAGE EVIDENCE SUMMARY" /
"ACCEPTANCE-CRITERION EVIDENCE".

CRITICAL: a manager's `STAGE_COMPLETE` decision may PROPOSE which
acceptance criteria it believes are satisfied and what evidence backs each
(`AcceptanceCriterionClaim` -- see `orch.stage_decision.StageManagerDecision.acceptance_criteria_evidence`),
but it never gets to just assert "verified" as free text. `evaluate_acceptance_criteria`
below is the ONE place that turns a claim into a `VerificationStatus`, by
checking whether each claimed `evidence_ref` actually resolves against
Orch's own `orch.orchestration_evidence.OrchestrationEvidence` -- a real
run ID, a real changed file path, a real command, or a real test-result
summary line. This mirrors `orch.plan_permissions`'s "AI proposes, Orch
alone decides" posture applied to verification instead of permission.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.errors import OrchestrationStateCorruptionError
from orch.orchestration_evidence import OrchestrationEvidence
from orch.stage_decision import AcceptanceCriterionClaim


class VerificationStatus(str, Enum):
    VERIFIED = "verified"
    PARTIALLY_VERIFIED = "partially_verified"
    UNVERIFIED = "unverified"


_VERIFICATION_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"criterion", "verification_status", "evidence_refs", "summary"}
)


@dataclass(frozen=True)
class AcceptanceCriterionEvidence:
    """Orch's OWN deterministic verdict on one acceptance criterion -- see
    module docstring. `evidence_refs` here is the SAME list the manager
    claimed (kept for audit trail), regardless of how many actually
    resolved -- `verification_status` alone communicates the outcome.
    """

    criterion: str
    verification_status: VerificationStatus
    evidence_refs: tuple[str, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "criterion": self.criterion, "verification_status": self.verification_status.value,
            "evidence_refs": list(self.evidence_refs), "summary": self.summary,
        }

    @staticmethod
    def from_dict(data: object) -> "AcceptanceCriterionEvidence":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed acceptance-criterion evidence: {data!r}")
        unexpected = sorted(set(data.keys()) - _VERIFICATION_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(
                f"Unexpected field(s) in acceptance-criterion evidence: {', '.join(unexpected)}."
            )
        criterion = data.get("criterion")
        if not isinstance(criterion, str) or not criterion:
            raise OrchestrationStateCorruptionError("Acceptance-criterion evidence is missing a non-empty 'criterion'.")
        raw_status = data.get("verification_status")
        if not isinstance(raw_status, str) or raw_status not in {s.value for s in VerificationStatus}:
            raise OrchestrationStateCorruptionError(
                f"Acceptance-criterion evidence has an unrecognized verification_status {raw_status!r}."
            )
        raw_refs = data.get("evidence_refs", [])
        if not isinstance(raw_refs, list) or not all(isinstance(r, str) for r in raw_refs):
            raise OrchestrationStateCorruptionError("Acceptance-criterion evidence field 'evidence_refs' must be a list of strings.")
        summary = data.get("summary", "")
        if not isinstance(summary, str):
            raise OrchestrationStateCorruptionError("Acceptance-criterion evidence field 'summary' must be a string.")
        return AcceptanceCriterionEvidence(
            criterion=criterion, verification_status=VerificationStatus(raw_status),
            evidence_refs=tuple(raw_refs), summary=summary,
        )


def _evidence_ref_pool(evidence: OrchestrationEvidence) -> frozenset[str]:
    """Every string Orch's own evidence can be matched against -- run IDs,
    plan IDs, task IDs, changed file paths, command argv (joined), and test
    summary raw lines. A manager's `evidence_ref` "resolves" iff it exactly
    equals one of these -- deliberately simple/literal (no fuzzy matching)
    so a false "resolved" can never be produced by coincidence-prone
    heuristics.
    """
    pool: set[str] = set()
    for run in evidence.runs:
        pool.add(run.run_id)
        pool.add(run.plan_id)
        pool.add(run.task_id)
        for fc in run.file_changes:
            pool.add(fc.relative_path)
        for cmd in run.commands:
            pool.add(" ".join(cmd.argv))
            if cmd.test_result is not None and cmd.test_result.raw_summary_line:
                pool.add(cmd.test_result.raw_summary_line)
    return frozenset(r for r in pool if r)


def evaluate_acceptance_criteria(
    claims: tuple[AcceptanceCriterionClaim, ...], evidence: OrchestrationEvidence
) -> tuple[AcceptanceCriterionEvidence, ...]:
    """Deterministically verify each manager-proposed claim against
    `evidence` -- see module docstring. Never trusts the claim's own
    wording as proof; a claim with zero evidence_refs is always
    `UNVERIFIED`, regardless of what its `criterion` text says.
    """
    pool = _evidence_ref_pool(evidence)
    results = []
    for claim in claims:
        if not claim.evidence_refs:
            results.append(
                AcceptanceCriterionEvidence(
                    criterion=claim.criterion, verification_status=VerificationStatus.UNVERIFIED,
                    evidence_refs=(), summary="No evidence references were given for this criterion.",
                )
            )
            continue
        resolved = [ref for ref in claim.evidence_refs if ref in pool]
        if len(resolved) == len(claim.evidence_refs):
            status = VerificationStatus.VERIFIED
            summary = f"All {len(claim.evidence_refs)} evidence reference(s) resolved against observed evidence."
        elif resolved:
            status = VerificationStatus.PARTIALLY_VERIFIED
            summary = f"{len(resolved)}/{len(claim.evidence_refs)} evidence reference(s) resolved."
        else:
            status = VerificationStatus.UNVERIFIED
            summary = "None of the claimed evidence references resolved against observed evidence."
        results.append(
            AcceptanceCriterionEvidence(
                criterion=claim.criterion, verification_status=status, evidence_refs=claim.evidence_refs, summary=summary,
            )
        )
    return tuple(results)


_STAGE_EVIDENCE_SUMMARY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "stage_id", "title", "completed_at", "orchestration_ids", "run_ids", "files_changed",
        "no_op_file_operations", "commands_executed", "tests_executed", "human_answers_relied_upon",
        "capability_limitations", "acceptance_criteria_evidence",
    }
)


@dataclass(frozen=True)
class StageEvidenceSummary:
    """A durable, bounded evidence summary attached to a completed roadmap
    stage (`orch.roadmap_state.StageRunRecord.evidence_summary`) -- see
    this milestone's "STAGE EVIDENCE SUMMARY". Built once, at the moment a
    stage transitions to `COMPLETE` (`orch.roadmap_orchestrator._advance_stage`),
    from that stage's final attempt's `OrchestrationEvidence` snapshot.
    """

    stage_id: str
    title: str
    completed_at: str
    orchestration_ids: tuple[str, ...] = ()
    run_ids: tuple[str, ...] = ()
    files_changed: tuple[str, ...] = ()
    no_op_file_operations: tuple[str, ...] = ()
    commands_executed: tuple[str, ...] = ()
    tests_executed: tuple[str, ...] = ()
    human_answers_relied_upon: tuple[str, ...] = ()
    capability_limitations: tuple[str, ...] = ()
    acceptance_criteria_evidence: tuple[AcceptanceCriterionEvidence, ...] = ()

    @property
    def verified_count(self) -> int:
        return sum(1 for c in self.acceptance_criteria_evidence if c.verification_status == VerificationStatus.VERIFIED)

    @property
    def partially_verified_count(self) -> int:
        return sum(1 for c in self.acceptance_criteria_evidence if c.verification_status == VerificationStatus.PARTIALLY_VERIFIED)

    @property
    def unverified_count(self) -> int:
        return sum(1 for c in self.acceptance_criteria_evidence if c.verification_status == VerificationStatus.UNVERIFIED)

    def to_dict(self) -> dict[str, object]:
        return {
            "stage_id": self.stage_id, "title": self.title, "completed_at": self.completed_at,
            "orchestration_ids": list(self.orchestration_ids), "run_ids": list(self.run_ids),
            "files_changed": list(self.files_changed), "no_op_file_operations": list(self.no_op_file_operations),
            "commands_executed": list(self.commands_executed), "tests_executed": list(self.tests_executed),
            "human_answers_relied_upon": list(self.human_answers_relied_upon),
            "capability_limitations": list(self.capability_limitations),
            "acceptance_criteria_evidence": [c.to_dict() for c in self.acceptance_criteria_evidence],
        }

    @staticmethod
    def from_dict(data: object) -> "StageEvidenceSummary":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed stage evidence summary: {data!r}")
        unexpected = sorted(set(data.keys()) - _STAGE_EVIDENCE_SUMMARY_ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(f"Unexpected field(s) in stage evidence summary: {', '.join(unexpected)}.")

        def _string(key: str, *, required: bool = True) -> str:
            value = data.get(key, "")
            if not isinstance(value, str) or (required and not value):
                raise OrchestrationStateCorruptionError(f"Stage evidence summary is missing a non-empty '{key}'.")
            return value

        def _string_tuple(key: str) -> tuple[str, ...]:
            value = data.get(key, [])
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise OrchestrationStateCorruptionError(f"Stage evidence summary field '{key}' must be a list of strings.")
            return tuple(value)

        raw_criteria = data.get("acceptance_criteria_evidence", [])
        if not isinstance(raw_criteria, list):
            raise OrchestrationStateCorruptionError("Stage evidence summary field 'acceptance_criteria_evidence' must be a list.")
        criteria = tuple(AcceptanceCriterionEvidence.from_dict(c) for c in raw_criteria)

        return StageEvidenceSummary(
            stage_id=_string("stage_id"), title=_string("title", required=False),
            completed_at=_string("completed_at", required=False),
            orchestration_ids=_string_tuple("orchestration_ids"), run_ids=_string_tuple("run_ids"),
            files_changed=_string_tuple("files_changed"), no_op_file_operations=_string_tuple("no_op_file_operations"),
            commands_executed=_string_tuple("commands_executed"), tests_executed=_string_tuple("tests_executed"),
            human_answers_relied_upon=_string_tuple("human_answers_relied_upon"),
            capability_limitations=_string_tuple("capability_limitations"),
            acceptance_criteria_evidence=criteria,
        )


def build_stage_evidence_summary(
    *, stage_id: str, title: str, completed_at: str, orchestration_ids: tuple[str, ...],
    evidence: OrchestrationEvidence, acceptance_criteria_evidence: tuple[AcceptanceCriterionEvidence, ...] = (),
) -> StageEvidenceSummary:
    """Build a `StageEvidenceSummary` from one stage's final
    `OrchestrationEvidence` snapshot -- see
    `orch.roadmap_orchestrator._advance_stage`, the only caller.
    """
    files_changed = tuple(
        fc.relative_path for run in evidence.runs for fc in run.file_changes if fc.content_changed
    )
    no_op_file_operations = tuple(
        fc.relative_path for run in evidence.runs for fc in run.file_changes if not fc.content_changed
    )
    commands_executed = tuple(" ".join(cmd.argv) for run in evidence.runs for cmd in run.commands)
    tests_executed = tuple(
        cmd.test_result.raw_summary_line
        for run in evidence.runs
        for cmd in run.commands
        if cmd.test_result is not None and cmd.test_result.raw_summary_line
    )
    human_answers_relied_upon = tuple(a.question for a in evidence.human_answers if not a.skipped)
    capability_limitations = tuple(
        q.text for q in evidence.worker_questions if q.classification.value == "capability_limitation"
    ) + evidence.unsupported_action_types

    return StageEvidenceSummary(
        stage_id=stage_id, title=title, completed_at=completed_at, orchestration_ids=orchestration_ids,
        run_ids=tuple(run.run_id for run in evidence.runs), files_changed=files_changed,
        no_op_file_operations=no_op_file_operations, commands_executed=commands_executed,
        tests_executed=tests_executed, human_answers_relied_upon=human_answers_relied_upon,
        capability_limitations=capability_limitations, acceptance_criteria_evidence=acceptance_criteria_evidence,
    )
