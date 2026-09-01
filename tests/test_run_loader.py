from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from orch.errors import RunNotFoundError, RunStateCorruptionError
from orch.run_loader import get_most_recent_run, list_runs, load_run
from orch.run_model import RunRecord, RunStatus, RunStepState
from orch.run_state import runs_dir, save_run
from orch.snapshot_fingerprint import SnapshotFingerprint


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    (root / ".orch").mkdir()
    return root


def _fingerprint() -> SnapshotFingerprint:
    return SnapshotFingerprint(tree_digest="a" * 64, profile_digest="b" * 64, coverage_complete=True)


def _run(run_id: str = "r1", created_at: str = "2026-01-01T00:00:00+00:00") -> RunRecord:
    return RunRecord(
        run_id=run_id,
        schema_version=1,
        plan_id="p1",
        project_name="myproject",
        project_root="/tmp/myproject",
        goal="Do the thing.",
        created_at=created_at,
        started_at=None,
        completed_at=None,
        status=RunStatus.READY,
        steps=(RunStepState(step_id="s1"),),
        current_step_id=None,
        fingerprint_at_start=_fingerprint(),
    )


# ---------------------------------------------------------------------------
# load_run
# ---------------------------------------------------------------------------


def test_load_run_round_trips(project_root: Path):
    orch_dir = project_root / ".orch"
    run = _run()
    save_run(orch_dir, run)

    loaded = load_run(orch_dir, run.run_id)
    assert loaded == run


def test_load_run_not_found(project_root: Path):
    orch_dir = project_root / ".orch"
    with pytest.raises(RunNotFoundError):
        load_run(orch_dir, "does-not-exist")


@pytest.mark.parametrize("bad_id", ["../escape", "..\\escape", "a/b", "a\\b", "..", ".", ""])
def test_load_run_rejects_path_escaping_ids(project_root: Path, bad_id: str):
    orch_dir = project_root / ".orch"
    with pytest.raises(RunNotFoundError):
        load_run(orch_dir, bad_id)


def test_load_run_corrupt_json_rejected(project_root: Path):
    orch_dir = project_root / ".orch"
    directory = runs_dir(orch_dir)
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("{not valid", encoding="utf-8")

    with pytest.raises(RunStateCorruptionError):
        load_run(orch_dir, "bad")


def test_load_run_non_object_json_rejected(project_root: Path):
    orch_dir = project_root / ".orch"
    directory = runs_dir(orch_dir)
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("[1, 2]", encoding="utf-8")

    with pytest.raises(RunStateCorruptionError):
        load_run(orch_dir, "bad")


def test_state_is_only_ever_written_under_orch_state_runs(project_root: Path):
    orch_dir = project_root / ".orch"
    run = _run()
    path = save_run(orch_dir, run)
    assert path.is_relative_to(orch_dir / "state" / "runs")
    assert not (project_root / "src").exists()


# ---------------------------------------------------------------------------
# Deterministic listing / recent lookup
# ---------------------------------------------------------------------------


def test_list_runs_empty_when_no_runs_dir(project_root: Path):
    orch_dir = project_root / ".orch"
    assert list_runs(orch_dir) == ()
    assert get_most_recent_run(orch_dir) is None


def test_list_runs_returns_oldest_first(project_root: Path):
    orch_dir = project_root / ".orch"
    r1 = _run("r1", "2026-01-01T00:00:00+00:00")
    r2 = _run("r2", "2026-01-02T00:00:00+00:00")
    save_run(orch_dir, r2)
    save_run(orch_dir, r1)

    runs = list_runs(orch_dir)
    assert [r.run_id for r in runs] == ["r1", "r2"]


def test_get_most_recent_run_returns_latest(project_root: Path):
    orch_dir = project_root / ".orch"
    save_run(orch_dir, _run("r1", "2026-01-01T00:00:00+00:00"))
    save_run(orch_dir, _run("r2", "2026-01-02T00:00:00+00:00"))

    recent = get_most_recent_run(orch_dir)
    assert recent is not None
    assert recent.run_id == "r2"


def test_list_runs_skips_tmp_files(project_root: Path):
    orch_dir = project_root / ".orch"
    save_run(orch_dir, _run())
    (runs_dir(orch_dir) / "stray.json.tmp").write_text("garbage", encoding="utf-8")

    runs = list_runs(orch_dir)
    assert len(runs) == 1


def test_list_runs_raises_on_corrupt_file_among_valid_ones(project_root: Path):
    orch_dir = project_root / ".orch"
    save_run(orch_dir, _run())
    (runs_dir(orch_dir) / "corrupt.json").write_text("{not valid", encoding="utf-8")

    with pytest.raises(RunStateCorruptionError):
        list_runs(orch_dir)
