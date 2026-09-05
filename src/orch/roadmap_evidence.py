"""A read-only fold of every COMPLETED roadmap stage's
`orch.stage_evidence.StageEvidenceSummary` into one structured matrix -- see
this milestone's "ROADMAP/FINAL VERIFICATION EVIDENCE MATRIX".

WHY THIS EXISTS: a verification-oriented final stage should never need to
rediscover the entire project from scratch on every iteration -- every
completed prior stage already has a durable, bounded evidence summary
(`orch.roadmap_state.StageRunRecord.evidence_summary`). This module folds
those into one object a stage-manager prompt (or a future GUI) can consume
directly, generic over any roadmap -- nothing here is project-specific.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.roadmap_state import RoadmapRunState, StageStatus


@dataclass(frozen=True)
class StageEvidenceMatrixEntry:
    """One completed stage's evidence, folded to the counts/lists a manager
    needs to decide whether a criterion is already covered -- never the
    full `StageEvidenceSummary` verbatim (that stays available via
    `orch.roadmap_state.StageRunRecord.evidence_summary` for anything
    needing more detail).
    """

    stage_id: str
    title: str
    status: str
    verified_count: int = 0
    partially_verified_count: int = 0
    unverified_count: int = 0
    files_changed: tuple[str, ...] = ()
    tests_executed: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()

    def render_line(self) -> str:
        criteria_note = (
            f"{self.verified_count} VERIFIED / {self.partially_verified_count} PARTIAL / "
            f"{self.unverified_count} UNVERIFIED acceptance criteria"
            if (self.verified_count or self.partially_verified_count or self.unverified_count)
            else "no acceptance-criterion evidence recorded"
        )
        files_note = f"; files changed: {', '.join(self.files_changed)}" if self.files_changed else ""
        tests_note = f"; tests: {', '.join(self.tests_executed)}" if self.tests_executed else ""
        return f"Stage '{self.stage_id}' ({self.title}) [{self.status}]: {criteria_note}{files_note}{tests_note}"


@dataclass(frozen=True)
class RoadmapEvidenceMatrix:
    """The complete, ordered evidence matrix for a roadmap run -- one entry
    per stage that has reached `COMPLETE` and has a recorded
    `evidence_summary`. A stage with no evidence summary yet (e.g. still
    running, or completed before this milestone's schema addition) is
    simply absent -- never fabricated.
    """

    entries: tuple[StageEvidenceMatrixEntry, ...] = ()

    @property
    def total_verified(self) -> int:
        return sum(e.verified_count for e in self.entries)

    @property
    def total_unverified(self) -> int:
        return sum(e.unverified_count for e in self.entries)

    def render_lines(self) -> tuple[str, ...]:
        return tuple(e.render_line() for e in self.entries)


def build_roadmap_evidence_matrix(state: RoadmapRunState) -> RoadmapEvidenceMatrix:
    entries = []
    for stage in state.stages:
        if stage.status != StageStatus.COMPLETE or stage.evidence_summary is None:
            continue
        summary = stage.evidence_summary
        entries.append(
            StageEvidenceMatrixEntry(
                stage_id=stage.stage_id, title=stage.title, status=stage.status.value,
                verified_count=summary.verified_count, partially_verified_count=summary.partially_verified_count,
                unverified_count=summary.unverified_count, files_changed=summary.files_changed,
                tests_executed=summary.tests_executed,
                acceptance_criteria=tuple(c.criterion for c in summary.acceptance_criteria_evidence),
            )
        )
    return RoadmapEvidenceMatrix(entries=tuple(entries))
