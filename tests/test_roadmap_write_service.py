from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from orch.errors import RoadmapAlreadyExistsError, RoadmapClaimHeldError, RoadmapRunAlreadyExistsError
from orch.project_finalize import finalize_project_initialization
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
from orch.recovery_claim import acquire_recovery_claim, release_recovery_claim
from orch.roadmap_loader import roadmap_yaml_path
from orch.roadmap_state import new_roadmap_run_state, save_roadmap_run
from orch.roadmap_write_service import save_roadmap_definition


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def initialized_project(tmp_path: Path, registry: ProjectRegistry) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(root),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=(),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="fake",
        analysis_confidence="high",
    )
    finalize_project_initialization(root, profile, registry=registry)
    return root


def _valid_roadmap() -> dict:
    return {
        "schema_version": 1,
        "name": "My Roadmap",
        "goal": "Ship the thing.",
        "stages": [
            {"id": "foundation", "title": "Foundation", "objective": "Set up the project."},
        ],
    }


def test_save_roadmap_definition_writes_atomically(initialized_project: Path):
    result = save_roadmap_definition(initialized_project, _valid_roadmap())

    assert result.ok is True
    path = roadmap_yaml_path(initialized_project)
    assert path.is_file()
    on_disk = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert on_disk["name"] == "My Roadmap"

    tmp_files = list(path.parent.glob("*.tmp-*"))
    assert tmp_files == []


def test_invalid_roadmap_writes_nothing(initialized_project: Path):
    result = save_roadmap_definition(initialized_project, {"name": "x"})

    assert result.ok is False
    assert not roadmap_yaml_path(initialized_project).exists()


def test_refuses_overwrite_when_roadmap_yaml_exists(initialized_project: Path):
    path = roadmap_yaml_path(initialized_project)
    path.write_text("schema_version: 1\nname: existing\ngoal: g\nstages: []\n", encoding="utf-8")

    with pytest.raises(RoadmapAlreadyExistsError):
        save_roadmap_definition(initialized_project, _valid_roadmap())

    assert "existing" in path.read_text(encoding="utf-8")


def test_refuses_when_any_roadmap_run_exists(initialized_project: Path):
    orch_dir = initialized_project / ".orch"
    state = new_roadmap_run_state(
        project_name="myproject",
        project_root=str(initialized_project),
        roadmap_name="Old Roadmap",
        roadmap_fingerprint_value="deadbeef",
        original_goal="old goal",
        stage_ids_and_titles=(("stage-one", "Stage One"),),
    )
    save_roadmap_run(orch_dir, state)

    with pytest.raises(RoadmapRunAlreadyExistsError):
        save_roadmap_definition(initialized_project, _valid_roadmap())

    assert not roadmap_yaml_path(initialized_project).exists()


def test_refuses_when_recovery_claim_held(initialized_project: Path):
    orch_dir = initialized_project / ".orch"
    claim = acquire_recovery_claim(orch_dir, run_id="some-other-op", host="test-host")
    try:
        with pytest.raises(RoadmapClaimHeldError):
            save_roadmap_definition(initialized_project, _valid_roadmap())
    finally:
        release_recovery_claim(orch_dir, process_id=claim.process_id)

    assert not roadmap_yaml_path(initialized_project).exists()


def test_claim_is_released_after_successful_save(initialized_project: Path):
    save_roadmap_definition(initialized_project, _valid_roadmap())

    orch_dir = initialized_project / ".orch"
    claim = acquire_recovery_claim(orch_dir, run_id="follow-up", host="test-host")
    release_recovery_claim(orch_dir, process_id=claim.process_id)
