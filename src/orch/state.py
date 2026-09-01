"""Local, gitignored plan-state persistence for `orch plan`.

A successful `orch plan` run is saved under
`<project_root>/.orch/state/plans/<plan_id>.json` -- the same `.orch/state/`
subdirectory `orch.project_finalize` already creates and gitignores via
`.orch/.gitignore` (`state/`), so plan files never end up committed. This
is the only place `orch plan` writes anything to a target project.

`PersistedPlan` carries enough metadata for a future `orch start` (not
implemented yet) to reason about whether a saved plan is still safe to act
on -- in particular `fingerprint` (see `orch.snapshot_fingerprint`), so a
fresh snapshot can later be compared against the one this plan was built
from. `fingerprint` is stored as the full `SnapshotFingerprint` (digests
AND coverage/limitations), not a bare digest string: a future `orch start`
must be able to see a saved plan's coverage was incomplete even without
recomputing anything, per `orch.snapshot_fingerprint`'s fail-closed
comparison model. Nothing here executes anything; this module only reads
and writes JSON files.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.errors import OrchError
from orch.plan_model import ProjectPlan
from orch.plan_permissions import PlanStepPermission
from orch.snapshot_fingerprint import SnapshotFingerprint

PLAN_STATE_SCHEMA_VERSION = 1
PLANS_SUBDIR = "plans"


class PlanStateWriteError(OrchError):
    """Saving a plan's local state file failed."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_plan_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class PersistedPlan:
    """A durable record of one successful `orch plan` run.

    `project_root` is a lightweight, machine-local reference (like
    `orch.pending_analysis.PendingAnalysis.project_root`) -- not a claim
    that this file is portable across machines; it lives inside that same
    project's own `.orch/state/`, so it never needs to travel anywhere.
    """

    plan_id: str
    schema_version: int
    project_name: str
    project_root: str
    goal: str
    created_at: str
    provider_used: str
    plan: ProjectPlan
    permissions: tuple[PlanStepPermission, ...]
    fingerprint: SnapshotFingerprint
    # The project's `project_rules` (from `.orch/project.yaml`) exactly as
    # they stood at planning time -- see `orch.plan_permissions`'s "HONESTY
    # REQUIREMENT": these were given to the planner as guidance only and
    # are NOT reflected in `permissions` above (PermissionEngine has no
    # concept of them). Recorded here so a future execution engine has the
    # exact rules that were in effect, rather than needing to re-derive
    # them from a possibly-since-edited `project.yaml`.
    project_rules: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "schema_version": self.schema_version,
            "project_name": self.project_name,
            "project_root": self.project_root,
            "goal": self.goal,
            "created_at": self.created_at,
            "provider_used": self.provider_used,
            "plan": self.plan.to_dict(),
            "permissions": [p.to_dict() for p in self.permissions],
            "fingerprint": self.fingerprint.to_dict(),
            "project_rules": list(self.project_rules),
        }


def build_persisted_plan(
    *,
    project_name: str,
    project_root: str,
    goal: str,
    provider_used: str,
    plan: ProjectPlan,
    permissions: tuple[PlanStepPermission, ...],
    fingerprint: SnapshotFingerprint,
    project_rules: tuple[str, ...] = (),
    plan_id: str | None = None,
) -> PersistedPlan:
    """Build the durable record for a successful plan, ready to save."""
    return PersistedPlan(
        plan_id=plan_id or new_plan_id(),
        schema_version=PLAN_STATE_SCHEMA_VERSION,
        project_name=project_name,
        project_root=project_root,
        goal=goal,
        created_at=_utc_now_iso(),
        provider_used=provider_used,
        plan=plan,
        permissions=permissions,
        fingerprint=fingerprint,
        project_rules=project_rules,
    )


def plans_dir(orch_dir: Path | str) -> Path:
    """Return `<orch_dir>/state/plans` -- never creates it."""
    return Path(orch_dir) / "state" / PLANS_SUBDIR


def save_plan(orch_dir: Path | str, persisted: PersistedPlan) -> Path:
    """Write `persisted` under `<orch_dir>/state/plans/<plan_id>.json`.

    Never touches anything outside `.orch/state/` in the target project.
    Raises `PlanStateWriteError` (a controlled `OrchError`) on failure --
    plan persistence failing must never look like a raw traceback, and
    must never be mistaken for the plan itself having failed (see
    `orch.project_planning`, which calls this only after a successful
    `RoutedPlanResult`).
    """
    directory = plans_dir(orch_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{persisted.plan_id}.json"
        tmp_path = path.with_name(path.name + ".tmp")
        tmp_path.write_text(json.dumps(persisted.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError as exc:
        raise PlanStateWriteError(f"Could not save plan state under '{directory}': {exc}") from exc
    return path
