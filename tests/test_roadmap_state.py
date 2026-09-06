from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orch.errors import RoadmapRunNotFoundError, RoadmapStateCorruptionError
from orch.roadmap_state import (
    MAX_STAGE_ITERATIONS_HARD_CAP,
    MAX_TOTAL_ITERATIONS_HARD_CAP,
    MANAGER_CANNOT_PROCEED_BLOCKER,
    VERIFICATION_BLOCKER,
    RoadmapStatus,
    StageAttempt,
    StageStatus,
    classify_stage_failure_blocker,
    get_most_recent_roadmap_run,
    list_roadmap_runs,
    load_roadmap_run,
    new_roadmap_run_state,
    save_roadmap_run,
)


def _state(**overrides):
    state = new_roadmap_run_state(
        project_name="myproject", project_root="/tmp/myproject", roadmap_name="TaskFlow",
        roadmap_fingerprint_value="fp1", original_goal="Build it.",
        stage_ids_and_titles=(("foundation", "Foundation"), ("core-model", "Core Model")),
    )
    if overrides:
        state = dataclasses.replace(state, **overrides)
    return state


def test_new_state_has_every_stage_pending():
    state = _state()
    assert all(s.status == StageStatus.PENDING for s in state.stages)
    assert state.current_stage_index == 0
    assert state.status == RoadmapStatus.RUNNING


def test_max_iterations_clamped_to_hard_caps():
    state = new_roadmap_run_state(
        project_name="p", project_root="/r", roadmap_name="R", roadmap_fingerprint_value="fp",
        original_goal="g", stage_ids_and_titles=(("only", "Only"),),
        max_stage_iterations=10_000, max_total_iterations=10_000,
    )
    assert state.max_stage_iterations == MAX_STAGE_ITERATIONS_HARD_CAP
    assert state.max_total_iterations == MAX_TOTAL_ITERATIONS_HARD_CAP


def test_max_iterations_clamped_to_minimum_one():
    state = new_roadmap_run_state(
        project_name="p", project_root="/r", roadmap_name="R", roadmap_fingerprint_value="fp",
        original_goal="g", stage_ids_and_titles=(("only", "Only"),),
        max_stage_iterations=0, max_total_iterations=-5,
    )
    assert state.max_stage_iterations == 1
    assert state.max_total_iterations == 1


def test_explicit_roadmap_run_id_used_verbatim():
    state = new_roadmap_run_state(
        roadmap_run_id="explicit-id", project_name="p", project_root="/r", roadmap_name="R",
        roadmap_fingerprint_value="fp", original_goal="g", stage_ids_and_titles=(("only", "Only"),),
    )
    assert state.roadmap_run_id == "explicit-id"


def test_computed_total_iterations_used_sums_every_attempt():
    stage0 = _state().stages[0]
    stage0 = dataclasses.replace(
        stage0,
        attempts=(
            StageAttempt(orchestration_id="a1", attempt_number=1, started_at="t", iterations_used=3),
            StageAttempt(orchestration_id="a2", attempt_number=2, started_at="t", iterations_used=2),
        ),
    )
    stage1 = _state().stages[1]
    stage1 = dataclasses.replace(
        stage1, attempts=(StageAttempt(orchestration_id="a3", attempt_number=1, started_at="t", iterations_used=4),)
    )
    state = dataclasses.replace(_state(), stages=(stage0, stage1))
    assert state.computed_total_iterations_used == 9


def test_current_stage_property():
    state = _state(current_stage_index=1)
    assert state.current_stage.stage_id == "core-model"


# ---------------------------------------------------------------------------
# Persistence round-trip.
# ---------------------------------------------------------------------------


def test_save_and_load_round_trip(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    state = _state()
    save_roadmap_run(orch_dir, state)
    loaded = load_roadmap_run(orch_dir, state.roadmap_run_id)
    assert loaded == state


def test_load_missing_run_raises(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    with pytest.raises(RoadmapRunNotFoundError):
        load_roadmap_run(orch_dir, "missing")


def test_load_rejects_unsafe_id(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    with pytest.raises(RoadmapRunNotFoundError):
        load_roadmap_run(orch_dir, "../escape")


# ---------------------------------------------------------------------------
# list_roadmap_runs / get_most_recent_roadmap_run
# ---------------------------------------------------------------------------


def test_list_roadmap_runs_empty_when_no_directory(tmp_path: Path):
    assert list_roadmap_runs(tmp_path / ".orch") == ()


def test_list_roadmap_runs_returns_every_saved_run_sorted_by_updated_at(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    older = dataclasses.replace(_state(roadmap_run_id="run-a"), updated_at="2026-01-01T00:00:00+00:00")
    newer = dataclasses.replace(_state(roadmap_run_id="run-b"), updated_at="2026-01-02T00:00:00+00:00")
    save_roadmap_run(orch_dir, newer)
    save_roadmap_run(orch_dir, older)

    runs = list_roadmap_runs(orch_dir)

    assert [r.roadmap_run_id for r in runs] == ["run-a", "run-b"]


def test_list_roadmap_runs_skips_tmp_files(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    save_roadmap_run(orch_dir, _state(roadmap_run_id="run-a"))
    (orch_dir / "state" / "roadmaps" / "stray.json.tmp").write_text("not json at all", encoding="utf-8")

    runs = list_roadmap_runs(orch_dir)

    assert [r.roadmap_run_id for r in runs] == ["run-a"]


def test_get_most_recent_roadmap_run_returns_none_when_empty(tmp_path: Path):
    assert get_most_recent_roadmap_run(tmp_path / ".orch") is None


def test_get_most_recent_roadmap_run_returns_latest(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    older = dataclasses.replace(_state(roadmap_run_id="run-a"), updated_at="2026-01-01T00:00:00+00:00")
    newer = dataclasses.replace(_state(roadmap_run_id="run-b"), updated_at="2026-01-02T00:00:00+00:00")
    save_roadmap_run(orch_dir, older)
    save_roadmap_run(orch_dir, newer)

    latest = get_most_recent_roadmap_run(orch_dir)

    assert latest is not None
    assert latest.roadmap_run_id == "run-b"


def test_corrupt_json_raises_corruption_error(tmp_path: Path):
    orch_dir = tmp_path / ".orch"
    directory = orch_dir / "state" / "roadmaps"
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("not json", encoding="utf-8")
    with pytest.raises(RoadmapStateCorruptionError):
        load_roadmap_run(orch_dir, "bad")


def test_unexpected_field_rejected():
    data = _state().to_dict()
    data["extra_field"] = "x"
    from orch.roadmap_state import RoadmapRunState

    with pytest.raises(RoadmapStateCorruptionError):
        RoadmapRunState.from_dict(data)


def test_out_of_range_current_stage_index_rejected():
    data = _state().to_dict()
    data["current_stage_index"] = 5
    from orch.roadmap_state import RoadmapRunState

    with pytest.raises(RoadmapStateCorruptionError):
        RoadmapRunState.from_dict(data)


def test_stage_attempt_round_trip():
    attempt = StageAttempt(
        orchestration_id="a1", attempt_number=1, started_at="t1", ended_at="t2",
        ended_status="stage_cycle_complete", outcome_note="note", iterations_used=3,
    )
    from orch.roadmap_state import StageAttempt as SA

    assert SA.from_dict(attempt.to_dict()) == attempt


# ---------------------------------------------------------------------------
# STAGE_FAILED blocker sub-classification -- see `classify_stage_failure_blocker`.
# A generic `cannot_proceed` must NEVER be classified "provider"; the
# specific "verification" label requires actual structured evidence
# (`verification_gap=True`), never inferred merely from the status string.
# ---------------------------------------------------------------------------


def test_manager_provider_failed_classifies_as_provider():
    assert classify_stage_failure_blocker("manager_provider_failed") == "provider"


def test_worker_provider_failed_classifies_as_provider():
    assert classify_stage_failure_blocker("worker_provider_failed") == "provider"


def test_execution_failed_classifies_as_execution():
    assert classify_stage_failure_blocker("execution_failed") == "execution"


def test_rollback_incomplete_classifies_as_rollback():
    assert classify_stage_failure_blocker("rollback_incomplete") == "rollback"


def test_generic_cannot_proceed_without_verification_gap_is_not_provider():
    """A generic manager `cannot_proceed` result, with no structured
    evidence of a specific cause, must NEVER be labeled "provider" -- it
    was not a provider failure.
    """
    blocker = classify_stage_failure_blocker("cannot_proceed")
    assert blocker != "provider"
    assert blocker == MANAGER_CANNOT_PROCEED_BLOCKER


def test_cannot_proceed_defaults_to_generic_without_verification_gap_evidence():
    """`verification_gap` defaults to `False` -- a caller that never
    checked evidence (e.g. only has the bare `RoadmapRunState`) never
    falsely claims "verification".
    """
    assert classify_stage_failure_blocker("cannot_proceed", verification_gap=False) == MANAGER_CANNOT_PROCEED_BLOCKER


def test_cannot_proceed_with_verification_gap_classifies_as_verification():
    assert classify_stage_failure_blocker("cannot_proceed", verification_gap=True) == VERIFICATION_BLOCKER


def test_manager_decision_invalid_and_duplicate_task_detected_are_generic_not_provider():
    """Neither has its own dedicated bucket (see this milestone's exact
    8-category list) -- both fall to the generic, provider-independent
    label, never "provider".
    """
    assert classify_stage_failure_blocker("manager_decision_invalid") != "provider"
    assert classify_stage_failure_blocker("duplicate_task_detected") != "provider"
