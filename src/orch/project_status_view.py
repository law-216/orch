"""Pure derivation of a Projects-list row's single status badge.

Reuses `orch.roadmap_state.RoadmapStatus`/`.blocker` -- already Phase 2's
single source of truth for roadmap run status and blocker text -- rather
than inventing a second status vocabulary. This module only picks one
small, list-friendly badge from data Orch already computes.
"""

from __future__ import annotations

from enum import Enum

from orch.roadmap_state import RoadmapRunState, RoadmapStatus

# Statuses that mean "this run needs a human to intervene before it can
# make further progress" from a Projects-list glance -- distinct from
# `RoadmapStatus.blocker`, which deliberately treats
# `TOTAL_ITERATION_LIMIT_REACHED` as "not really blocked" (resumable with
# a raised budget) for run-detail purposes. A list row has no room for
# that nuance, so it is grouped here too.
_FAILED_BLOCKED_STATUSES: frozenset[RoadmapStatus] = frozenset(
    {
        RoadmapStatus.STAGE_FAILED,
        RoadmapStatus.STAGE_BLOCKED,
        RoadmapStatus.STAGE_BLOCKED_CONVERGENCE,
        RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED,
    }
)


class ProjectListStatus(str, Enum):
    """The single status badge a Projects-list row shows for one project."""

    NO_ROADMAP = "no_roadmap"
    ROADMAP_READY = "roadmap_ready"
    RUNNING = "running"
    NEEDS_ATTENTION = "needs_attention"
    COMPLETE = "complete"
    FAILED_BLOCKED = "failed_blocked"


def derive_project_list_status(
    *, has_roadmap_yaml: bool, latest_run: RoadmapRunState | None
) -> ProjectListStatus:
    """Pick the Projects-list status badge for one project.

    A saved-but-not-yet-started roadmap (`has_roadmap_yaml` true, no run
    yet) is always `ROADMAP_READY`, NEVER `RUNNING` -- a project must never
    be mislabeled as running before a human has actually started it.
    """
    if latest_run is None:
        return ProjectListStatus.ROADMAP_READY if has_roadmap_yaml else ProjectListStatus.NO_ROADMAP

    if latest_run.status == RoadmapStatus.PROJECT_COMPLETE:
        return ProjectListStatus.COMPLETE
    if latest_run.status in _FAILED_BLOCKED_STATUSES:
        return ProjectListStatus.FAILED_BLOCKED
    if latest_run.status.blocker is not None:
        return ProjectListStatus.NEEDS_ATTENTION
    return ProjectListStatus.RUNNING
