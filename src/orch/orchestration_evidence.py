"""A computed, bounded, provider-independent view of everything Orch
already knows about ONE orchestration session -- assembled fresh from
already-durable state (`OrchestrationSession`, the `RunRecord`s it
references), never itself persisted.

WHY COMPUTED, NOT PERSISTED: mirrors `orch.roadmap_orchestrator.describe_roadmap_run`'s
"references, not duplication" posture -- `OrchestrationSession`/`RunRecord`
already are the durable, crash-safe sources of truth (see their own module
docstrings). Re-deriving `OrchestrationEvidence` on every manager call
avoids inventing a second persistence format (and its own crash-safety
burden) for data that is only ever a VIEW over records that already exist.

WHY THIS EXISTS: the first live stage-driven roadmap smoke showed the
manager repeatedly asking the human to relay facts Orch already had on
disk -- worker questions, human answers, rollback completeness, file
hashes, test output. This module is the single place all of that gets
assembled into one bounded object that every manager prompt can include
(see `orch.providers.roadmap_prompt`/`orch.providers.manager_prompt`'s
`_render_orchestration_evidence`), so the manager never has to ask for it.

BOUNDEDNESS: every field here is already a bounded, structured record
(`CommandResult`'s truncated stdout/stderr, `PersistedPlanQuestion`,
`HumanAnswer`) -- this module only assembles and re-bounds
(`_MAX_TEXT_SUMMARY_CHARS`) what already exists; it never dumps a raw file,
an entire snapshot, or an unbounded log.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from orch.orchestration_session import OrchestrationSession, PersistedPlanQuestion
from orch.project_profile import HumanAnswer
from orch.run_model import FileApplicationStatus, RollbackStatus, RunRecord
from orch.test_result_extraction import TestResultSummary, extract_test_summary

_MAX_TEXT_SUMMARY_CHARS = 2000


def _bound(text: str) -> str:
    if len(text) <= _MAX_TEXT_SUMMARY_CHARS:
        return text
    return text[:_MAX_TEXT_SUMMARY_CHARS] + f"... [truncated, {len(text)} chars total]"


def _human_answer_dict(a: HumanAnswer) -> dict:
    return {"question": a.question, "answer": a.answer, "skipped": a.skipped}


def _plan_question_dict(q: PersistedPlanQuestion) -> dict:
    return {
        "text": q.text, "classification": q.classification.value, "resolved": q.resolved,
        "resolution_source": q.resolution_source, "resolution_text": q.resolution_text,
    }


@dataclass(frozen=True)
class FileChangeEvidence:
    relative_path: str
    operation: str
    pre_change_hash: str | None
    after_hash: str | None
    content_changed: bool
    application_status: str
    rollback_status: str
    backup_location: str | None = None

    def render_line(self) -> str:
        """A one-line, human-legible rendering that explicitly distinguishes
        a no-op edit from a real content change -- see this milestone's
        "NO-CONTENT-CHANGE REPRESENTATION": never says "changed" when
        `content_changed` is `False`.
        """
        if self.application_status != FileApplicationStatus.APPLIED.value:
            return f"{self.relative_path}: {self.operation} ({self.application_status}, not applied)"
        if not self.content_changed:
            return f"{self.relative_path}: {self.operation} (applied, NO substantive content change)"
        rollback_note = f", rollback={self.rollback_status}" if self.rollback_status != RollbackStatus.NOT_APPLICABLE.value else ""
        return f"{self.relative_path}: {self.operation} (applied, content changed{rollback_note})"


@dataclass(frozen=True)
class DirectoryChangeEvidence:
    relative_path: str
    existed_before: bool
    application_status: str
    rollback_status: str


@dataclass(frozen=True)
class CommandEvidence:
    argv: tuple[str, ...]
    cwd: str
    return_code: int | None
    timed_out: bool
    stdout_summary: str
    stderr_summary: str
    test_result: TestResultSummary | None = None

    def render_line(self) -> str:
        outcome = "timed out" if self.timed_out else f"exit {self.return_code}"
        test_note = ""
        if self.test_result is not None:
            t = self.test_result
            test_note = f" [{t.passed} passed, {t.failed} failed, {t.skipped} skipped]"
        return f"{' '.join(self.argv)} ({outcome}){test_note}"


@dataclass(frozen=True)
class RunEvidence:
    run_id: str
    plan_id: str
    task_id: str
    status: str
    file_changes: tuple[FileChangeEvidence, ...] = ()
    directory_changes: tuple[DirectoryChangeEvidence, ...] = ()
    commands: tuple[CommandEvidence, ...] = ()


@dataclass(frozen=True)
class RollbackSummary:
    complete: bool
    affected_paths: tuple[str, ...] = ()
    failure_reason: str = ""


@dataclass(frozen=True)
class OrchestrationEvidence:
    """See module docstring. Every field is a bounded, already-durable
    record -- there is no field here that requires re-reading arbitrary
    project state.
    """

    worker_questions: tuple[PersistedPlanQuestion, ...] = ()
    human_answers: tuple[HumanAnswer, ...] = ()
    manager_decision_summaries: tuple[str, ...] = ()
    runs: tuple[RunEvidence, ...] = ()
    rollback: RollbackSummary = field(default_factory=lambda: RollbackSummary(complete=True))
    execution_refusals: tuple[str, ...] = ()
    unsupported_action_types: tuple[str, ...] = ()
    test_results: tuple[TestResultSummary, ...] = ()

    @property
    def is_empty(self) -> bool:
        """True for a session's very first goal call, before anything has
        happened yet -- lets a prompt builder omit the whole block rather
        than rendering an empty, noisy shell (mirrors how `human_answers`/
        the manager-delegation block are only rendered when non-empty).
        """
        return not (
            self.worker_questions or self.human_answers or self.manager_decision_summaries
            or self.runs or not self.rollback.complete or self.execution_refusals or self.unsupported_action_types
        )

    def to_dict(self) -> dict:
        """A complete, bounded rendering for a manager prompt -- unlike
        `to_fingerprint_payload`, this INCLUDES run/plan/task IDs and
        command stdout/stderr summaries, since a manager needs those to
        cite concrete `evidence_refs` (see `orch.stage_evidence`) and to
        actually read what happened, not just detect that something did.
        """
        return {
            "worker_questions": [_plan_question_dict(q) for q in self.worker_questions],
            "human_answers": [_human_answer_dict(a) for a in self.human_answers],
            "manager_decision_history": list(self.manager_decision_summaries),
            "runs": [
                {
                    "run_id": run.run_id, "plan_id": run.plan_id, "task_id": run.task_id, "status": run.status,
                    "file_changes": [
                        {
                            "relative_path": fc.relative_path, "operation": fc.operation,
                            "pre_change_hash": fc.pre_change_hash, "after_hash": fc.after_hash,
                            "content_changed": fc.content_changed, "application_status": fc.application_status,
                            "rollback_status": fc.rollback_status, "summary": fc.render_line(),
                        }
                        for fc in run.file_changes
                    ],
                    "directory_changes": [
                        {
                            "relative_path": dc.relative_path, "existed_before": dc.existed_before,
                            "application_status": dc.application_status, "rollback_status": dc.rollback_status,
                        }
                        for dc in run.directory_changes
                    ],
                    "commands": [
                        {
                            "argv": list(cmd.argv), "cwd": cmd.cwd, "return_code": cmd.return_code,
                            "timed_out": cmd.timed_out, "stdout_summary": cmd.stdout_summary,
                            "stderr_summary": cmd.stderr_summary,
                            "test_result": cmd.test_result.to_dict() if cmd.test_result is not None else None,
                        }
                        for cmd in run.commands
                    ],
                }
                for run in self.runs
            ],
            "rollback": {
                "complete": self.rollback.complete, "affected_paths": list(self.rollback.affected_paths),
                "failure_reason": self.rollback.failure_reason,
            },
            "execution_refusals": list(self.execution_refusals),
            "unsupported_action_types": list(self.unsupported_action_types),
            "test_results": [t.to_dict() for t in self.test_results],
        }

    def to_fingerprint_payload(self) -> dict:
        """A normalized dict for `orch.convergence.evidence_fingerprint` --
        deliberately EXCLUDES `run_id`/`plan_id`/`task_id` (a new run ID
        alone must never change the fingerprint) and any timestamp. Only
        material facts: resolved question text+classification+resolution,
        human answers, file hashes+content_changed+rollback_status, command
        argv+return_code+timed_out, test outcome counts.
        """
        return {
            "worker_questions": sorted(
                [
                    {
                        "text": q.text, "classification": q.classification.value,
                        "resolved": q.resolved, "resolution_source": q.resolution_source,
                    }
                    for q in self.worker_questions
                ],
                key=lambda d: (d["text"], d["classification"]),
            ),
            "human_answers": sorted(
                [{"question": a.question, "answer": a.answer, "skipped": a.skipped} for a in self.human_answers],
                key=lambda d: d["question"],
            ),
            "file_changes": sorted(
                [
                    {
                        "relative_path": fc.relative_path, "operation": fc.operation,
                        "after_hash": fc.after_hash, "content_changed": fc.content_changed,
                        "application_status": fc.application_status, "rollback_status": fc.rollback_status,
                    }
                    for run in self.runs
                    for fc in run.file_changes
                ],
                key=lambda d: (d["relative_path"], d["after_hash"] or ""),
            ),
            "commands": sorted(
                [
                    {
                        "argv": list(cmd.argv), "return_code": cmd.return_code, "timed_out": cmd.timed_out,
                        "test_result": cmd.test_result.to_dict() if cmd.test_result is not None else None,
                    }
                    for run in self.runs
                    for cmd in run.commands
                ],
                key=lambda d: (d["argv"], d["return_code"] if d["return_code"] is not None else -1),
            ),
            "rollback_complete": self.rollback.complete,
            "execution_refusals": sorted(self.execution_refusals),
            "unsupported_action_types": sorted(self.unsupported_action_types),
        }


def _file_change_evidence(fc) -> FileChangeEvidence:
    return FileChangeEvidence(
        relative_path=fc.relative_path, operation=fc.operation, pre_change_hash=fc.pre_change_hash,
        after_hash=fc.after_hash, content_changed=fc.content_changed, application_status=fc.application_status.value,
        rollback_status=fc.rollback_status.value, backup_location=fc.backup_location,
    )


def _directory_change_evidence(dc) -> DirectoryChangeEvidence:
    return DirectoryChangeEvidence(
        relative_path=dc.relative_path, existed_before=dc.existed_before,
        application_status=dc.application_status.value, rollback_status=dc.rollback_status.value,
    )


def _command_evidence(cr) -> CommandEvidence:
    return CommandEvidence(
        argv=cr.argv, cwd=cr.cwd, return_code=cr.return_code, timed_out=cr.timed_out,
        stdout_summary=_bound(cr.stdout), stderr_summary=_bound(cr.stderr), test_result=extract_test_summary(cr),
    )


def build_orchestration_evidence(
    session: OrchestrationSession, runs: dict[str, RunRecord]
) -> OrchestrationEvidence:
    """Assemble `OrchestrationEvidence` fresh from `session` and `runs`
    (every `RunRecord` `session.iterations` references, keyed by `run_id`
    -- a caller loads them via `orch.run_loader.load_run`; missing entries
    are silently skipped rather than raised, since an iteration whose run
    hasn't concluded yet has nothing to show).
    """
    run_evidences: list[RunEvidence] = []
    rollback_failed_paths: list[str] = []
    test_results: list[TestResultSummary] = []

    for iteration in session.iterations:
        if iteration.run_id is None:
            continue
        run = runs.get(iteration.run_id)
        if run is None:
            continue
        file_changes: list[FileChangeEvidence] = []
        directory_changes: list[DirectoryChangeEvidence] = []
        commands: list[CommandEvidence] = []
        for step in run.steps:
            for fc in step.file_changes:
                evidence = _file_change_evidence(fc)
                file_changes.append(evidence)
                if fc.application_status == FileApplicationStatus.APPLIED and fc.rollback_status == RollbackStatus.FAILED:
                    rollback_failed_paths.append(fc.relative_path)
            for dc in step.directory_changes:
                directory_changes.append(_directory_change_evidence(dc))
            if step.command_result is not None:
                cmd_evidence = _command_evidence(step.command_result)
                commands.append(cmd_evidence)
                if cmd_evidence.test_result is not None:
                    test_results.append(cmd_evidence.test_result)
        run_evidences.append(
            RunEvidence(
                run_id=run.run_id, plan_id=run.plan_id, task_id=iteration.task_id, status=run.status.value,
                file_changes=tuple(file_changes), directory_changes=tuple(directory_changes), commands=tuple(commands),
            )
        )

    refusals: list[str] = []
    unsupported: list[str] = []
    for iteration in session.iterations:
        if iteration.execution_refusal_reasons:
            refusals.extend(iteration.execution_refusal_reasons)
        if iteration.unsupported_action_types:
            unsupported.extend(iteration.unsupported_action_types)

    rollback = RollbackSummary(
        complete=not rollback_failed_paths,
        affected_paths=tuple(dict.fromkeys(rollback_failed_paths)),
        failure_reason=(
            f"Rollback did not complete for: {', '.join(dict.fromkeys(rollback_failed_paths))}."
            if rollback_failed_paths else ""
        ),
    )

    manager_decision_summaries = tuple(f"{d.decision_type.value}: {d.summary}" for d in session.manager_decisions)

    return OrchestrationEvidence(
        worker_questions=session.plan_questions,
        human_answers=session.human_answers,
        manager_decision_summaries=manager_decision_summaries,
        runs=tuple(run_evidences),
        rollback=rollback,
        execution_refusals=tuple(dict.fromkeys(refusals)),
        unsupported_action_types=tuple(sorted(set(unsupported))),
        test_results=tuple(test_results),
    )
