from __future__ import annotations

from pathlib import Path

import pytest

from orch.config import OrchConfig, ProjectCreationConfig
from orch.project_location_service import (
    DESKTOP_LOCATION_ID,
    DOCUMENTS_LOCATION_ID,
    HOME_LOCATION_ID,
    PROJECTS_LOCATION_ID,
    list_locations,
)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


@pytest.fixture(autouse=True)
def default_config(monkeypatch: pytest.MonkeyPatch):
    """Unless a test overrides it, no `project_creation` override is configured."""
    monkeypatch.setattr("orch.project_location_service.load_config", lambda: OrchConfig())


def _set_configured_default(monkeypatch: pytest.MonkeyPatch, location_id: str | None, relative_path: str = ""):
    config = OrchConfig(project_creation=ProjectCreationConfig(location_id, relative_path))
    monkeypatch.setattr("orch.project_location_service.load_config", lambda: config)


# ---------------------------------------------------------------------------
# Root discovery: presence/absence of each optional root.
# ---------------------------------------------------------------------------


def test_home_always_present_and_never_created(fake_home: Path):
    locations = list_locations()
    home = next(loc for loc in locations if loc.id == HOME_LOCATION_ID)
    assert home.root == fake_home
    assert home.exists is True
    assert home.display_path == "~"


def test_projects_present_when_directory_exists(fake_home: Path):
    (fake_home / "Projects").mkdir()
    locations = list_locations()
    assert any(loc.id == PROJECTS_LOCATION_ID for loc in locations)


def test_projects_absent_when_directory_missing(fake_home: Path):
    locations = list_locations()
    assert not any(loc.id == PROJECTS_LOCATION_ID for loc in locations)


def test_does_not_create_projects_directory_merely_by_listing(fake_home: Path):
    list_locations()
    assert not (fake_home / "Projects").exists()


def test_desktop_optional_root(fake_home: Path):
    assert not any(loc.id == DESKTOP_LOCATION_ID for loc in list_locations())
    (fake_home / "Desktop").mkdir()
    assert any(loc.id == DESKTOP_LOCATION_ID for loc in list_locations())


def test_documents_optional_root(fake_home: Path):
    assert not any(loc.id == DOCUMENTS_LOCATION_ID for loc in list_locations())
    (fake_home / "Documents").mkdir()
    assert any(loc.id == DOCUMENTS_LOCATION_ID for loc in list_locations())


def test_platform_independent_path_behavior(fake_home: Path):
    """No separator/platform assumptions -- built entirely from `Path.home()`."""
    (fake_home / "Projects").mkdir()
    locations = list_locations()
    for loc in locations:
        assert loc.root == fake_home or fake_home in loc.root.parents or loc.root.parent == fake_home
        assert "\\" not in loc.display_path
        assert loc.display_path == "~" or loc.display_path.startswith("~/")


# ---------------------------------------------------------------------------
# Writable / unwritable roots.
# ---------------------------------------------------------------------------


def test_writable_root_reports_writable_true(fake_home: Path):
    home = next(loc for loc in list_locations() if loc.id == HOME_LOCATION_ID)
    assert home.writable is True


def test_unwritable_root_reports_writable_false(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("orch.project_location_service.os.access", lambda path, mode: False)
    home = next(loc for loc in list_locations() if loc.id == HOME_LOCATION_ID)
    assert home.writable is False


def test_nonexistent_root_is_never_reported_writable(fake_home: Path):
    locations = list_locations()
    assert not any(loc.id == PROJECTS_LOCATION_ID for loc in locations)
    # Confirms the absent-optional-root case never even reaches the picker,
    # rather than reaching it marked writable=True by mistake.


# ---------------------------------------------------------------------------
# Default selection order: configured -> ~/Projects -> Home.
# ---------------------------------------------------------------------------


def test_default_is_home_when_nothing_else_available(fake_home: Path):
    locations = list_locations()
    default = next(loc for loc in locations if loc.is_default)
    assert default.id == HOME_LOCATION_ID


def test_default_prefers_projects_over_home_when_present_and_writable(fake_home: Path):
    (fake_home / "Projects").mkdir()
    locations = list_locations()
    default = next(loc for loc in locations if loc.is_default)
    assert default.id == PROJECTS_LOCATION_ID


def test_default_falls_back_to_home_when_projects_unwritable(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    (fake_home / "Projects").mkdir()

    real_access = __import__("os").access

    def fake_access(path, mode):
        if Path(path) == fake_home / "Projects":
            return False
        return real_access(path, mode)

    monkeypatch.setattr("orch.project_location_service.os.access", fake_access)

    default = next(loc for loc in list_locations() if loc.is_default)
    assert default.id == HOME_LOCATION_ID


def test_configured_default_wins_over_projects(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    (fake_home / "Projects").mkdir()
    (fake_home / "Desktop").mkdir()
    _set_configured_default(monkeypatch, DESKTOP_LOCATION_ID)

    default = next(loc for loc in list_locations() if loc.is_default)
    assert default.id == DESKTOP_LOCATION_ID


def test_configured_default_ignored_when_location_does_not_exist(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    (fake_home / "Projects").mkdir()
    _set_configured_default(monkeypatch, DESKTOP_LOCATION_ID)  # Desktop never created

    default = next(loc for loc in list_locations() if loc.is_default)
    assert default.id == PROJECTS_LOCATION_ID


def test_configured_default_ignored_when_unwritable(fake_home: Path, monkeypatch: pytest.MonkeyPatch):
    (fake_home / "Desktop").mkdir()
    (fake_home / "Projects").mkdir()

    real_access = __import__("os").access

    def fake_access(path, mode):
        if Path(path) == fake_home / "Desktop":
            return False
        return real_access(path, mode)

    monkeypatch.setattr("orch.project_location_service.os.access", fake_access)
    _set_configured_default(monkeypatch, DESKTOP_LOCATION_ID)

    default = next(loc for loc in list_locations() if loc.is_default)
    assert default.id == PROJECTS_LOCATION_ID


def test_exactly_one_location_is_default(fake_home: Path):
    (fake_home / "Projects").mkdir()
    (fake_home / "Desktop").mkdir()
    (fake_home / "Documents").mkdir()

    locations = list_locations()
    assert sum(1 for loc in locations if loc.is_default) == 1


def test_no_absolute_path_or_username_leaks_into_display_path(fake_home: Path):
    (fake_home / "Projects").mkdir()
    for loc in list_locations():
        assert str(fake_home) not in loc.display_path
