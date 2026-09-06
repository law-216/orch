from __future__ import annotations

from pathlib import Path

import pytest

from orch.errors import BrowseLocationNotFoundError, BrowseOutOfBoundsError
from orch.filesystem_browse_service import (
    DOCUMENTS_LOCATION_ID,
    HOME_LOCATION_ID,
    PROJECTS_LOCATION_ID,
    browse,
    list_browse_locations,
    resolve_location_path,
)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def test_home_location_always_present(fake_home: Path):
    locations = list_browse_locations()
    assert any(loc.id == HOME_LOCATION_ID and loc.root == fake_home for loc in locations)


def test_projects_location_only_present_when_it_exists(fake_home: Path):
    assert not any(loc.id == PROJECTS_LOCATION_ID for loc in list_browse_locations())

    (fake_home / "Projects").mkdir()

    assert any(loc.id == PROJECTS_LOCATION_ID for loc in list_browse_locations())


def test_browse_returns_only_directories_no_files(fake_home: Path):
    (fake_home / "subdir").mkdir()
    (fake_home / "file.txt").write_text("hi", encoding="utf-8")

    result = browse(HOME_LOCATION_ID)

    names = [entry.name for entry in result.entries]
    assert names == ["subdir"]


def test_browse_excludes_hidden_and_noise_directories(fake_home: Path):
    (fake_home / "visible").mkdir()
    (fake_home / ".git").mkdir()
    (fake_home / "node_modules").mkdir()

    result = browse(HOME_LOCATION_ID)

    names = {entry.name for entry in result.entries}
    assert names == {"visible"}


def test_browse_nested_relative_path(fake_home: Path):
    nested = fake_home / "a" / "b"
    nested.mkdir(parents=True)

    result = browse(HOME_LOCATION_ID, "a")

    assert [entry.relative_path for entry in result.entries] == ["a/b"]


def test_unknown_location_id_raises():
    with pytest.raises(BrowseLocationNotFoundError):
        browse("nonexistent")


@pytest.mark.parametrize(
    "relative_path",
    ["..", "../..", "a/../../b", "/etc", "C:\\Windows"],
)
def test_rejects_relative_path_traversal(fake_home: Path, relative_path: str):
    with pytest.raises(BrowseOutOfBoundsError):
        browse(HOME_LOCATION_ID, relative_path)


def test_rejects_path_to_a_file(fake_home: Path):
    (fake_home / "file.txt").write_text("hi", encoding="utf-8")

    with pytest.raises(BrowseOutOfBoundsError):
        browse(HOME_LOCATION_ID, "file.txt")


def test_browse_never_leaks_absolute_paths(fake_home: Path):
    (fake_home / "subdir").mkdir()

    result = browse(HOME_LOCATION_ID)

    for entry in result.entries:
        assert not entry.relative_path.startswith(str(fake_home))
        assert ":" not in entry.relative_path


def test_documents_location_only_present_when_it_exists(fake_home: Path):
    assert not any(loc.id == DOCUMENTS_LOCATION_ID for loc in list_browse_locations())

    (fake_home / "Documents").mkdir()

    assert any(loc.id == DOCUMENTS_LOCATION_ID for loc in list_browse_locations())


def test_rejects_symlink_escaping_location_root(fake_home: Path, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    escape_link = fake_home / "escape"
    try:
        escape_link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Creating a symlink is not permitted in this environment.")

    with pytest.raises(BrowseOutOfBoundsError):
        resolve_location_path(HOME_LOCATION_ID, "escape")
