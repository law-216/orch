from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from orch.errors import (
    ProjectNotInitializedError,
    ProjectProfileCorruptionError,
    UnsupportedProfileSchemaVersionError,
)
from orch.project_finalize import finalize_project_initialization
from orch.project_loader import load_initialized_project
from orch.project_profile import PROFILE_SCHEMA_VERSION, HumanAnswer, build_project_profile
from orch.project_registry import ProjectRegistry


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    return root


def _profile(project_root: Path, **overrides):
    defaults = dict(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=("tests",),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(HumanAnswer(question="Entry point?", answer="main.py", skipped=False, answered_at="t"),),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
        analysis_confidence="high",
    )
    defaults.update(overrides)
    return build_project_profile(**defaults)


def _initialize(project_root: Path, registry: ProjectRegistry, **overrides) -> None:
    finalize_project_initialization(project_root, _profile(project_root, **overrides), registry=registry)


# ---------------------------------------------------------------------------
# 1. Valid initialized project loads.
# ---------------------------------------------------------------------------


def test_loads_a_valid_initialized_project(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)

    loaded = load_initialized_project(project_root)

    assert loaded.root == project_root.resolve()
    assert loaded.orch_dir == project_root.resolve() / ".orch"
    assert loaded.profile.project_name == "myproject"
    assert loaded.profile.test_commands == ("pytest",)
    assert loaded.profile.project_root == str(project_root.resolve())


def test_load_preserves_human_answers(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    loaded = load_initialized_project(project_root)
    assert loaded.profile.human_answers[0].question == "Entry point?"
    assert loaded.profile.human_answers[0].answer == "main.py"


def test_load_preserves_permissions_summary(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    loaded = load_initialized_project(project_root)
    assert "edit_file" in loaded.profile.permissions.automatic
    assert "git_push" in loaded.profile.permissions.human_approval_required


def test_load_preserves_initialization_metadata(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    loaded = load_initialized_project(project_root)
    assert loaded.profile.initialization.analyzer_name == "claude"
    assert loaded.profile.initialization.analysis_confidence == "high"


# ---------------------------------------------------------------------------
# 2. Missing project.yaml is controlled.
# ---------------------------------------------------------------------------


def test_missing_orch_dir_raises_not_initialized(project_root: Path):
    with pytest.raises(ProjectNotInitializedError):
        load_initialized_project(project_root)


def test_orch_dir_without_project_yaml_raises_not_initialized(project_root: Path):
    (project_root / ".orch").mkdir()
    with pytest.raises(ProjectNotInitializedError):
        load_initialized_project(project_root)


def test_not_initialized_error_does_not_run_init(project_root: Path):
    with pytest.raises(ProjectNotInitializedError):
        load_initialized_project(project_root)
    assert not (project_root / ".orch").exists()


# ---------------------------------------------------------------------------
# 3. Malformed YAML is controlled.
# ---------------------------------------------------------------------------


def test_malformed_yaml_raises_corruption_error(project_root: Path):
    orch_dir = project_root / ".orch"
    orch_dir.mkdir()
    (orch_dir / "project.yaml").write_text("purpose: [unterminated\n", encoding="utf-8")
    with pytest.raises(ProjectProfileCorruptionError):
        load_initialized_project(project_root)


def test_non_mapping_yaml_raises_corruption_error(project_root: Path):
    orch_dir = project_root / ".orch"
    orch_dir.mkdir()
    (orch_dir / "project.yaml").write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ProjectProfileCorruptionError):
        load_initialized_project(project_root)


def test_missing_required_field_raises_corruption_error(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    path = project_root / ".orch" / "project.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["purpose"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ProjectProfileCorruptionError):
        load_initialized_project(project_root)


def test_wrong_type_field_raises_corruption_error(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    path = project_root / ".orch" / "project.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["languages"] = "Python"  # should be a list
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(ProjectProfileCorruptionError):
        load_initialized_project(project_root)


# ---------------------------------------------------------------------------
# 4. Unsupported schema version is controlled.
# ---------------------------------------------------------------------------


def test_unsupported_schema_version_raises(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    path = project_root / ".orch" / "project.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["schema_version"] = PROFILE_SCHEMA_VERSION + 999
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(UnsupportedProfileSchemaVersionError):
        load_initialized_project(project_root)


def test_missing_schema_version_raises_unsupported(project_root: Path, registry: ProjectRegistry):
    _initialize(project_root, registry)
    path = project_root / ".orch" / "project.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    del data["schema_version"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    with pytest.raises(UnsupportedProfileSchemaVersionError):
        load_initialized_project(project_root)


# ---------------------------------------------------------------------------
# project_root is never read from project.yaml itself (it is never written
# there -- see ProjectProfile.to_dict's docstring); loading always uses the
# path it was asked to load, kept runtime-local.
# ---------------------------------------------------------------------------


def test_loaded_project_root_reflects_the_path_loaded_from_not_the_original_machine(
    project_root: Path, registry: ProjectRegistry, tmp_path: Path
):
    _initialize(project_root, registry)

    # Simulate "this profile was cloned to a different machine/path": copy
    # .orch/ to a new location and load from there.
    import shutil

    cloned_root = tmp_path / "cloned-elsewhere"
    shutil.copytree(project_root, cloned_root)

    loaded = load_initialized_project(cloned_root)
    assert loaded.root == cloned_root.resolve()
    assert loaded.profile.project_root == str(cloned_root.resolve())
