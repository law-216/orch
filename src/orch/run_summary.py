"""Derive a `RunRecord`'s final file-change state, without parsing CLI text.

`orch.executor` already leaves every mutated file's true state on its
`FileChangeRecord`s (`application_status`, `rollback_status` -- see
`orch.run_model`). This module is the ONE place that turns those records
into a small, closed set of outcomes a renderer (CLI today, a future GUI
later) can switch on directly, instead of re-deriving the same logic (or
worse, guessing from human-readable text) at every call site.

The summary is computed purely from `RunRecord.steps[*].file_changes` --
never from `RunRecord.status` -- because a record's own
`application_status`/`rollback_status` is what actually describes whether
a file was written, and whether any later rollback of that write
succeeded. This stays correct even for a hypothetical partial run a future
milestone might introduce (e.g. a run that fails after some steps
succeeded and were deliberately left in place).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from orch.run_model import FileApplicationStatus, RollbackStatus, RunRecord


class FileChangeOutcome(str, Enum):
    """The one true final state of every file this run ever wrote to."""

    NO_CHANGES = "no_changes"
    RETAINED = "retained"
    RESTORED = "restored"
    RESTORATION_INCOMPLETE = "restoration_incomplete"


@dataclass(frozen=True)
class RunFileChangeSummary:
    """The final disposition of every file `orch.file_application` wrote
    during one run, independent of how a caller chooses to render it.

    `changed_paths` is every path that was actually written
    (`application_status == APPLIED`), regardless of outcome -- a renderer
    wanting "what did Orch touch" always reads this. `restored_paths` and
    `manual_attention_paths` are the same set of paths, split by whether
    THIS run's rollback (if any was attempted) actually completed for that
    file -- see `RollbackStatus`. Exactly one of `restored_paths` /
    `manual_attention_paths` is non-empty for any given run (a run either
    never attempts rollback, or attempts it for every file it applied --
    see `orch.executor._rollback_and_merge`), but both are always present
    so a caller never needs an `if hasattr(...)` to be safe.
    """

    outcome: FileChangeOutcome
    changed_paths: tuple[str, ...] = ()
    restored_paths: tuple[str, ...] = ()
    manual_attention_paths: tuple[str, ...] = ()


def summarize_file_changes(run: RunRecord) -> RunFileChangeSummary:
    """Classify `run`'s file changes into exactly one `FileChangeOutcome`.

    - `NO_CHANGES`: nothing this run ever wrote (`application_status`
      never reached `APPLIED` for any file) -- e.g. a refusal before any
      mutation, or a failure on a read-only/command step before the first
      mutating step ran.
    - `RESTORATION_INCOMPLETE`: at least one applied file's rollback
      attempt itself failed (`RollbackStatus.FAILED`) -- never claim a
      clean recovery when this is true, no matter what else happened.
    - `RESTORED`: every applied file's rollback attempt completed
      (`RollbackStatus.COMPLETED`) -- the project is back to how it was
      before this run touched it.
    - `RETAINED`: every applied file was never rolled back at all
      (`RollbackStatus.NOT_APPLICABLE`) -- e.g. a successful run, whose
      changes are the point of running it.
    """
    applied_paths: list[str] = []
    restored_paths: list[str] = []
    manual_attention_paths: list[str] = []
    saw_completed_rollback = False

    for step in run.steps:
        for change in step.file_changes:
            if change.application_status != FileApplicationStatus.APPLIED:
                continue
            applied_paths.append(change.relative_path)
            if change.rollback_status == RollbackStatus.FAILED:
                manual_attention_paths.append(change.relative_path)
            elif change.rollback_status == RollbackStatus.COMPLETED:
                restored_paths.append(change.relative_path)
                saw_completed_rollback = True

    if not applied_paths:
        return RunFileChangeSummary(outcome=FileChangeOutcome.NO_CHANGES)

    if manual_attention_paths:
        return RunFileChangeSummary(
            outcome=FileChangeOutcome.RESTORATION_INCOMPLETE,
            changed_paths=tuple(applied_paths),
            manual_attention_paths=tuple(manual_attention_paths),
        )

    if saw_completed_rollback:
        return RunFileChangeSummary(
            outcome=FileChangeOutcome.RESTORED,
            changed_paths=tuple(applied_paths),
            restored_paths=tuple(restored_paths),
        )

    return RunFileChangeSummary(outcome=FileChangeOutcome.RETAINED, changed_paths=tuple(applied_paths))
