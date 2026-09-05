from __future__ import annotations

from pathlib import Path

import pytest

from orch.errors import InvalidProjectLocationError, ProjectDirectoryConflictError
from orch.project_directory_service import (
    DirectoryCreationOutcome,
    create_project_directory,
    validate_new_project_location,
)


@pytest.fixture
def parent(tmp_path: Path) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# create_project_directory: happy paths
# ---------------------------------------------------------------------------


def test_create_project_directory_creates_only_directory_by_default(parent: Path):
    result = create_project_directory(parent, "my-app")

    assert result.outcome == DirectoryCreationOutcome.CREATED
    assert result.path == parent / "my-app"
    assert result.path.is_dir()
    assert list(result.path.iterdir()) == []
    assert result.readme_written is False


def test_create_project_directory_writes_readme_only_with_description(parent: Path):
    result = create_project_directory(parent, "my-app", description="Build a thing.")

    assert result.readme_written is True
    readme = result.path / "README.md"
    assert readme.is_file()
    assert readme.read_text(encoding="utf-8").strip() == "Build a thing."


def test_create_project_directory_skips_readme_for_blank_description(parent: Path):
    result = create_project_directory(parent, "my-app", description="   ")

    assert result.readme_written is False
    assert not (result.path / "README.md").exists()


def test_idempotent_on_existing_empty_directory(parent: Path):
    (parent / "my-app").mkdir()

    result = create_project_directory(parent, "my-app")

    assert result.outcome == DirectoryCreationOutcome.ALREADY_EXISTS_EMPTY
    assert result.path.is_dir()


# ---------------------------------------------------------------------------
# create_project_directory: conflicts
# ---------------------------------------------------------------------------


def test_conflict_on_non_empty_existing_directory(parent: Path):
    target = parent / "my-app"
    target.mkdir()
    (target / "existing.txt").write_text("hi", encoding="utf-8")

    with pytest.raises(ProjectDirectoryConflictError):
        create_project_directory(parent, "my-app")

    assert (target / "existing.txt").read_text(encoding="utf-8") == "hi"


def test_conflict_when_target_is_a_file(parent: Path):
    (parent / "my-app").write_text("not a dir", encoding="utf-8")

    with pytest.raises(ProjectDirectoryConflictError):
        create_project_directory(parent, "my-app")


# ---------------------------------------------------------------------------
# validate_new_project_location: parent validation
# ---------------------------------------------------------------------------


def test_rejects_missing_parent(tmp_path: Path):
    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(tmp_path / "does-not-exist", "my-app")


def test_rejects_parent_that_is_a_file(tmp_path: Path):
    file_path = tmp_path / "not-a-dir.txt"
    file_path.write_text("hi", encoding="utf-8")

    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(file_path, "my-app")


def test_rejects_system_root_target(parent: Path, monkeypatch: pytest.MonkeyPatch):
    fake_windows = parent / "FakeWindows"
    fake_windows.mkdir()
    monkeypatch.setenv("SystemRoot", str(fake_windows))

    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(fake_windows, "my-app")


def test_rejects_parent_inside_system_root(parent: Path, monkeypatch: pytest.MonkeyPatch):
    fake_windows = parent / "FakeWindows"
    subdir = fake_windows / "System32"
    subdir.mkdir(parents=True)
    monkeypatch.setenv("SystemRoot", str(fake_windows))

    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(subdir, "my-app")


def test_rejects_drive_root_parent():
    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(Path("C:\\"), "my-app")


# ---------------------------------------------------------------------------
# validate_new_project_location: name validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "a/b",
        "a\\b",
        "..",
        ".",
        "trailing.",
        "trailing ",
        "CON",
        "com1.txt",
        "x" * 200,
        "bad\x00name",
    ],
)
def test_rejects_unsafe_names(parent: Path, name: str):
    with pytest.raises(InvalidProjectLocationError):
        validate_new_project_location(parent, name)


def test_accepts_ordinary_name(parent: Path):
    result = validate_new_project_location(parent, "My App")
    assert result == parent / "My App"


def test_does_not_touch_disk_on_validation(parent: Path):
    validate_new_project_location(parent, "my-app")
    assert not (parent / "my-app").exists()
