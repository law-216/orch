"""Normalized orchestration activity -- one shared domain model for both the
per-roadmap Activity tab and the cross-project Global Activity feed.

`stage_activity` is the exact per-stage event-flattening logic the per-roadmap
Activity tab has always used (moved here from `orch.api.schemas._activity` so
it has exactly one implementation); `describe_global_activity` reuses it to
build a bounded, cross-project feed, per the same "reshape existing domain
data, decide nothing new" principle described in `orch.api`'s module
docstring -- this module lives outside `orch.api` precisely so a future
non-web client (desktop, mobile) could use it directly.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.errors import OrchError
from orch.project_loader import load_initialized_project
from orch.project_registry import ProjectRegistry
from orch.roadmap_orchestrator import StageView, describe_roadmap_run
from orch.roadmap_state import get_most_recent_roadmap_run

DEFAULT_ACTIVITY_LIMIT = 100
MAX_ACTIVITY_LIMIT = 200

_ROADMAP_LIFECYCLE_EVENT_TYPE = "roadmap_lifecycle"

# A small, presentation-oriented severity classification -- never a new
# state machine, just a hint for how loud a UI should render an entry.
# Matched against `event_type` first (exact values from
# `orch.orchestration_session.OrchestrationEventType`, plus the synthetic
# `_ROADMAP_LIFECYCLE_EVENT_TYPE`), falling back to substring checks against
# the event type string itself so an event type this table hasn't been
# updated for yet still gets a reasonable classification instead of always
# defaulting to "info".
_ATTENTION_MARKERS = ("fail", "block")
_NEEDS_ATTENTION_MARKERS = ("human", "approval")
_SUCCESS_MARKERS = ("complete",)


def _severity_for(event_type: str) -> str:
    lowered = event_type.lower()
    if any(marker in lowered for marker in _ATTENTION_MARKERS):
        return "attention"
    if any(marker in lowered for marker in _NEEDS_ATTENTION_MARKERS):
        return "needs_attention"
    if any(marker in lowered for marker in _SUCCESS_MARKERS):
        return "success"
    return "info"


@dataclass(frozen=True)
class ActivityEvent:
    """One normalized orchestration event, scoped to a single roadmap run.
    Mirrors `orch.orchestration_session.OrchestrationEvent`'s bounded shape
    (`detail` is a small mapping of reference IDs/short labels, never raw
    provider output) -- this is a plain domain dataclass, not a Pydantic
    schema; `orch.api.schemas.ActivityEntry` wraps it for the API layer.
    """

    stage_id: str
    event_type: str
    at: str
    summary: str
    detail: dict[str, str]


def stage_activity(stages: tuple[StageView, ...]) -> tuple[ActivityEvent, ...]:
    """Flatten every stage's `OrchestrationSession.events` into one
    chronological list. The one and only place this flattening happens --
    see module docstring.
    """
    entries: list[ActivityEvent] = []
    for stage_view in stages:
        for session in stage_view.sessions:
            for event in session.events:
                entries.append(
                    ActivityEvent(
                        stage_id=stage_view.record.stage_id,
                        event_type=event.event_type.value,
                        at=event.at,
                        summary=event.summary,
                        detail=dict(event.detail),
                    )
                )
    return tuple(sorted(entries, key=lambda e: e.at))


@dataclass(frozen=True)
class GlobalActivityEntry:
    """One `ActivityEvent`, tagged with which project/roadmap run it came
    from, for the cross-project Global Activity feed.
    """

    event_id: str
    project_id: str
    project_name: str
    roadmap_run_id: str
    stage_id: str
    event_type: str
    at: str
    summary: str
    detail: dict[str, str]
    severity: str


def describe_global_activity(
    registry: ProjectRegistry,
    *,
    project_id: str | None = None,
    event_type: str | None = None,
    limit: int = DEFAULT_ACTIVITY_LIMIT,
) -> tuple[GlobalActivityEntry, ...]:
    """A bounded, cross-project activity feed, newest first.

    Deliberately considers only the MOST RECENTLY UPDATED roadmap run per
    project, never a project's full run history -- this is a permanent
    product decision, not a Phase-2 performance shortcut: a global feed
    that mixes in events from a superseded/abandoned run (e.g. an old
    `STAGE_FAILED` run a human abandoned by starting a fresh one) is more
    confusing than useful, since the current run's own "roadmap started"
    lifecycle event already carries the "this is a new attempt" signal. A
    caller that genuinely needs one project's full run history already has
    `orch.roadmap_state.list_roadmap_runs` for that.

    Every registered project with no roadmap run yet, or that fails to
    load (uninitialized, corrupted `.orch/project.yaml`, etc.), is skipped
    silently -- this endpoint must never fail because ONE unrelated
    project's state is unusable. `limit` is clamped to `[1,
    MAX_ACTIVITY_LIMIT]`; there is no unbounded mode.
    """
    clamped_limit = max(1, min(limit, MAX_ACTIVITY_LIMIT))

    records = registry.list_projects()
    if project_id is not None:
        records = [r for r in records if r.project_id == project_id]

    entries: list[GlobalActivityEntry] = []
    for record in records:
        try:
            loaded = load_initialized_project(record.root)
        except OrchError:
            continue

        try:
            run_state = get_most_recent_roadmap_run(loaded.orch_dir)
        except OrchError:
            continue
        if run_state is None:
            continue

        try:
            view = describe_roadmap_run(loaded.root, run_state.roadmap_run_id)
        except OrchError:
            continue

        per_run: list[GlobalActivityEntry] = []
        for event in stage_activity(view.stages):
            per_run.append(
                GlobalActivityEntry(
                    event_id="",
                    project_id=record.project_id,
                    project_name=record.name,
                    roadmap_run_id=run_state.roadmap_run_id,
                    stage_id=event.stage_id,
                    event_type=event.event_type,
                    at=event.at,
                    summary=event.summary,
                    detail=event.detail,
                    severity=_severity_for(event.event_type),
                )
            )
        for roadmap_event in run_state.events:
            per_run.append(
                GlobalActivityEntry(
                    event_id="",
                    project_id=record.project_id,
                    project_name=record.name,
                    roadmap_run_id=run_state.roadmap_run_id,
                    stage_id="",
                    event_type=_ROADMAP_LIFECYCLE_EVENT_TYPE,
                    at=roadmap_event.at,
                    summary=roadmap_event.summary,
                    detail=dict(roadmap_event.detail),
                    severity=_severity_for(roadmap_event.summary),
                )
            )
        entries.extend(per_run)

    if event_type is not None:
        entries = [e for e in entries if e.event_type == event_type]

    entries.sort(key=lambda e: e.at, reverse=True)
    entries = entries[:clamped_limit]

    # `event_id` is computed AFTER sorting/truncation so its index
    # component is a stable tiebreaker, never meaningful ordering data.
    return tuple(
        GlobalActivityEntry(
            event_id=f"{e.roadmap_run_id}:{e.stage_id}:{e.at}:{i}",
            project_id=e.project_id,
            project_name=e.project_name,
            roadmap_run_id=e.roadmap_run_id,
            stage_id=e.stage_id,
            event_type=e.event_type,
            at=e.at,
            summary=e.summary,
            detail=e.detail,
            severity=e.severity,
        )
        for i, e in enumerate(entries)
    )
