from pathlib import Path

from orch.project_identity import resolve_project_identity


def test_existing_directory_identity(tmp_path: Path):
    root = tmp_path / "my-app"
    root.mkdir()
    identity = resolve_project_identity(root)
    assert identity.root == root.resolve()
    assert identity.default_name == "my-app"
    assert identity.exists is True
    assert identity.is_directory is True
    assert identity.has_orch_dir is False


def test_missing_path_identity(tmp_path: Path):
    missing = tmp_path / "does-not-exist"
    identity = resolve_project_identity(missing)
    assert identity.exists is False
    assert identity.is_directory is False
    assert identity.has_orch_dir is False


def test_file_path_identity(tmp_path: Path):
    file_path = tmp_path / "not_a_dir.txt"
    file_path.write_text("content", encoding="utf-8")
    identity = resolve_project_identity(file_path)
    assert identity.exists is True
    assert identity.is_directory is False
    assert identity.has_orch_dir is False


def test_existing_orch_dir_detected(tmp_path: Path):
    root = tmp_path / "already-initialized"
    (root / ".orch").mkdir(parents=True)
    identity = resolve_project_identity(root)
    assert identity.has_orch_dir is True


def test_git_not_required_for_identity(tmp_path: Path):
    root = tmp_path / "plain-folder"
    root.mkdir()
    identity = resolve_project_identity(root)
    assert identity.exists is True
    assert identity.is_directory is True
