from pathlib import Path

import pytest

from orch.errors import RegistryCorruptionError
from orch.project_registry import ProjectRegistry


@pytest.fixture
def registry_path(tmp_path: Path) -> Path:
    # Nested path to also exercise parent-directory creation on save.
    return tmp_path / "orch-home" / "projects.json"


@pytest.fixture
def registry(registry_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=registry_path)


def test_registry_starts_empty_if_file_missing(registry: ProjectRegistry):
    assert registry.list_projects() == []


def test_project_can_be_added(tmp_path: Path, registry: ProjectRegistry):
    project_root = tmp_path / "proj-a"
    project_root.mkdir()
    entry = registry.add_project(project_root)

    assert entry.name == "proj-a"
    assert entry.root == str(project_root.resolve())
    assert entry.project_id
    assert entry.registered_at
    assert entry.last_used_at is None
    assert entry.init_status == "initialized"

    projects = registry.list_projects()
    assert len(projects) == 1
    assert projects[0].project_id == entry.project_id


def test_duplicate_canonical_path_not_registered_twice(tmp_path: Path, registry: ProjectRegistry):
    project_root = tmp_path / "proj-b"
    project_root.mkdir()

    first = registry.add_project(project_root)
    second = registry.add_project(project_root)

    assert first.project_id == second.project_id
    assert len(registry.list_projects()) == 1


def test_duplicate_registration_via_relative_and_absolute_path(tmp_path: Path, registry: ProjectRegistry, monkeypatch):
    project_root = tmp_path / "proj-rel"
    project_root.mkdir()
    monkeypatch.chdir(tmp_path)

    registry.add_project(project_root)
    registry.add_project(Path("proj-rel"))

    assert len(registry.list_projects()) == 1


def test_same_name_different_paths_coexist(tmp_path: Path, registry: ProjectRegistry):
    root_a = tmp_path / "group-a" / "shared-name"
    root_b = tmp_path / "group-b" / "shared-name"
    root_a.mkdir(parents=True)
    root_b.mkdir(parents=True)

    registry.add_project(root_a)
    registry.add_project(root_b)

    projects = registry.list_projects()
    assert len(projects) == 2
    assert {p.root for p in projects} == {str(root_a.resolve()), str(root_b.resolve())}


def test_registry_persists_across_reload(tmp_path: Path, registry_path: Path):
    project_root = tmp_path / "proj-c"
    project_root.mkdir()

    registry_a = ProjectRegistry(registry_path=registry_path)
    registry_a.add_project(project_root, name="Proj C")

    registry_b = ProjectRegistry(registry_path=registry_path)
    projects = registry_b.list_projects()
    assert len(projects) == 1
    assert projects[0].name == "Proj C"


def test_find_by_root_returns_none_when_absent(tmp_path: Path, registry: ProjectRegistry):
    assert registry.find_by_root(tmp_path / "nope") is None


def test_find_by_root_returns_entry_when_present(tmp_path: Path, registry: ProjectRegistry):
    project_root = tmp_path / "proj-d"
    project_root.mkdir()
    registry.add_project(project_root)
    found = registry.find_by_root(project_root)
    assert found is not None
    assert found.root == str(project_root.resolve())


def test_find_by_id_returns_none_when_absent(registry: ProjectRegistry):
    assert registry.find_by_id("no-such-id") is None


def test_find_by_id_returns_entry_when_present(tmp_path: Path, registry: ProjectRegistry):
    project_root = tmp_path / "proj-d2"
    project_root.mkdir()
    added = registry.add_project(project_root)
    found = registry.find_by_id(added.project_id)
    assert found is not None
    assert found.root == str(project_root.resolve())
    assert found.project_id == added.project_id


def test_moved_or_deleted_project_does_not_crash_loading(tmp_path: Path, registry: ProjectRegistry):
    project_root = tmp_path / "proj-e"
    project_root.mkdir()
    registry.add_project(project_root)

    # Simulate the project directory being deleted/moved after registration.
    project_root.rmdir()

    projects = registry.list_projects()
    assert len(projects) == 1
    assert projects[0].root == str(project_root.resolve())


def test_malformed_json_raises_controlled_error(registry_path: Path):
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text("{not valid json", encoding="utf-8")
    registry = ProjectRegistry(registry_path=registry_path)
    with pytest.raises(RegistryCorruptionError):
        registry.list_projects()


def test_malformed_structure_raises_controlled_error(registry_path: Path):
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text('{"not_projects": []}', encoding="utf-8")
    registry = ProjectRegistry(registry_path=registry_path)
    with pytest.raises(RegistryCorruptionError):
        registry.list_projects()


def test_malformed_entry_raises_controlled_error(registry_path: Path):
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text('{"projects": [{"name": "missing fields"}]}', encoding="utf-8")
    registry = ProjectRegistry(registry_path=registry_path)
    with pytest.raises(RegistryCorruptionError):
        registry.list_projects()


def test_empty_registry_file_treated_as_empty(registry_path: Path):
    registry_path.parent.mkdir(parents=True)
    registry_path.write_text("", encoding="utf-8")
    registry = ProjectRegistry(registry_path=registry_path)
    assert registry.list_projects() == []


def test_registry_uses_temporary_storage_not_real_user_dir(registry: ProjectRegistry, registry_path: Path):
    # Sanity check that this test module never touches the real user data dir.
    assert "orch-home" in registry.registry_path.parts
    assert registry.registry_path == registry_path
