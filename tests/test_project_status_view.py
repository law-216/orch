from __future__ import annotations

import dataclasses

import pytest

from orch.project_status_view import ProjectListStatus, derive_project_list_status
from orch.roadmap_state import RoadmapStatus, new_roadmap_run_state


def _run(status: RoadmapStatus):
    state = new_roadmap_run_state(
        project_name="myproject",
        project_root="C:/fake/root",
        roadmap_name="Roadmap",
        roadmap_fingerprint_value="deadbeef",
        original_goal="goal",
        stage_ids_and_titles=(("stage-one", "Stage One"),),
    )
    return dataclasses.replace(state, status=status)


def test_no_roadmap_when_no_yaml_and_no_run():
    assert derive_project_list_status(has_roadmap_yaml=False, latest_run=None) == ProjectListStatus.NO_ROADMAP


def test_roadmap_ready_when_yaml_exists_and_no_run_started():
    result = derive_project_list_status(has_roadmap_yaml=True, latest_run=None)
    assert result == ProjectListStatus.ROADMAP_READY
    assert result != ProjectListStatus.RUNNING


def test_complete_maps_from_project_complete_status():
    run = _run(RoadmapStatus.PROJECT_COMPLETE)
    assert derive_project_list_status(has_roadmap_yaml=True, latest_run=run) == ProjectListStatus.COMPLETE


@pytest.mark.parametrize(
    "status",
    [
        RoadmapStatus.STAGE_FAILED,
        RoadmapStatus.STAGE_BLOCKED,
        RoadmapStatus.STAGE_BLOCKED_CONVERGENCE,
        RoadmapStatus.TOTAL_ITERATION_LIMIT_REACHED,
    ],
)
def test_failed_blocked_statuses(status: RoadmapStatus):
    run = _run(status)
    assert derive_project_list_status(has_roadmap_yaml=True, latest_run=run) == ProjectListStatus.FAILED_BLOCKED


@pytest.mark.parametrize(
    "status",
    [RoadmapStatus.AWAITING_HUMAN_INPUT, RoadmapStatus.WAITING_FOR_APPROVAL, RoadmapStatus.WAITING_FOR_PROVIDER],
)
def test_needs_attention_when_blocker_present(status: RoadmapStatus):
    run = _run(status)
    assert derive_project_list_status(has_roadmap_yaml=True, latest_run=run) == ProjectListStatus.NEEDS_ATTENTION


def test_running_when_no_blocker():
    run = _run(RoadmapStatus.RUNNING)
    assert derive_project_list_status(has_roadmap_yaml=True, latest_run=run) == ProjectListStatus.RUNNING
