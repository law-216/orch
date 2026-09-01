from __future__ import annotations

import json
from pathlib import Path

import pytest

from orch.errors import RunStateWriteError
from orch.run_model import RunRecord, RunStatus, RunStepState
from orch.run_state import RUNS_SUBDIR, runs_dir, save_run
from orch.snapshot_fingerprint import SnapshotFingerprint


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    (root / ".orch").mkdir()
    return root


def _fingerprint() -> SnapshotFingerprint:
    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run() -> RunRecord:
    return RunRecord(
        run_id="r1",
        schema_version=1,
        plan_id="p1",
        project_name="myproject",
        project_root="/tmp/myproject",
        goal="Do the thing.",
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        completed_at=None,
        status=RunStatus.READY,
        steps=(RunStepState(step_id="s1"),),
        current_step_id=None,
        fingerprint_at_start=_fingerprint(),
    )


def test_runs_dir_helper(project_root: Path):
    orch_dir = project_root / ".orch"
    assert runs_dir(orch_dir) == orch_dir / "state" / RUNS_SUBDIR


def test_save_run_writes_under_orch_state_runs(project_root: Path):
    orch_dir = project_root / ".orch"
    run = _run()

    path = save_run(orch_dir, run)

    assert path == orch_dir / "state" / RUNS_SUBDIR / f"{run.run_id}.json"
    assert path.is_file()
    assert path.is_relative_to(orch_dir / "state")


def test_saved_run_round_trips_expected_content(project_root: Path):
    orch_dir = project_root / ".orch"
    run = _run()
    path = save_run(orch_dir, run)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["run_id"] == "r1"
    assert data["status"] == "ready"
    assert data["steps"][0]["step_id"] == "s1"


def test_save_run_does_not_touch_project_source_files(project_root: Path):
    orch_dir = project_root / ".orch"
    before = sorted(p.relative_to(project_root) for p in project_root.rglob("*") if ".orch" not in p.parts)

    save_run(orch_dir, _run())

    after = sorted(p.relative_to(project_root) for p in project_root.rglob("*") if ".orch" not in p.parts)
    assert before == after


def test_save_run_is_atomic_no_tmp_file_left_behind(project_root: Path):
    orch_dir = project_root / ".orch"
    save_run(orch_dir, _run())
    leftover_tmp = list(runs_dir(orch_dir).glob("*.tmp"))
    assert leftover_tmp == []


def test_save_run_overwrites_existing_file_for_same_run_id(project_root: Path):
    orch_dir = project_root / ".orch"
    run = _run()
    save_run(orch_dir, run)

    import dataclasses

    updated = dataclasses.replace(run, status=RunStatus.RUNNING, started_at="2026-01-01T01:00:00+00:00")
    path = save_run(orch_dir, updated)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "running"


def test_save_run_failure_is_a_controlled_error(project_root: Path, monkeypatch):
    orch_dir = project_root / ".orch"

    def _boom(*args, **kwargs):
        raise OSError("disk full")

    import orch.run_state as module

    monkeypatch.setattr(module.os, "replace", _boom)

    with pytest.raises(RunStateWriteError):
        save_run(orch_dir, _run())
