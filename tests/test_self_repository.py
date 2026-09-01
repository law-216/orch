from __future__ import annotations

from pathlib import Path

import orch
from orch.self_repository import find_orch_source_root, is_orch_source_repository


def _actual_repo_root() -> Path:
    # orch.__file__ is <repo>/src/orch/__init__.py in this dev checkout.
    return Path(orch.__file__).resolve().parents[2]


def _build_fake_repo(tmp_path: Path, *, project_name: str = "orch") -> tuple[Path, Path]:
    repo_root = tmp_path / "fake-repo"
    pkg_dir = repo_root / "src" / "orch"
    pkg_dir.mkdir(parents=True)
    init_file = pkg_dir / "__init__.py"
    init_file.write_text("", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(
        f'[project]\nname = "{project_name}"\n', encoding="utf-8"
    )
    return repo_root, init_file


# ---------------------------------------------------------------------------
# Detection against the real, currently-running Orch checkout.
# ---------------------------------------------------------------------------


def test_find_orch_source_root_matches_the_real_running_checkout():
    assert find_orch_source_root() == _actual_repo_root()


def test_is_orch_source_repository_true_for_own_repo_root():
    assert is_orch_source_repository(_actual_repo_root()) is True


def test_is_orch_source_repository_true_for_subdirectory_of_own_repo():
    assert is_orch_source_repository(_actual_repo_root() / "src") is True


def test_is_orch_source_repository_false_for_unrelated_project(tmp_path: Path):
    unrelated = tmp_path / "some-other-project"
    unrelated.mkdir()
    assert is_orch_source_repository(unrelated) is False


# ---------------------------------------------------------------------------
# Detection using a synthetic Orch-shaped checkout (monkeypatched
# orch.__file__), so behavior is verified without depending on this
# developer's machine or username.
# ---------------------------------------------------------------------------


def test_confidently_detects_a_synthetic_orch_repo(tmp_path: Path, monkeypatch):
    repo_root, init_file = _build_fake_repo(tmp_path)
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert find_orch_source_root() == repo_root.resolve()
    assert is_orch_source_repository(repo_root) is True


def test_true_when_target_is_ancestor_directory_of_the_repo(tmp_path: Path, monkeypatch):
    repo_root, init_file = _build_fake_repo(tmp_path)
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert is_orch_source_repository(tmp_path) is True


def test_false_for_sibling_project_next_to_a_synthetic_repo(tmp_path: Path, monkeypatch):
    repo_root, init_file = _build_fake_repo(tmp_path)
    monkeypatch.setattr(orch, "__file__", str(init_file))

    sibling = tmp_path / "sibling-project"
    sibling.mkdir()
    assert is_orch_source_repository(sibling) is False


def test_none_when_pyproject_declares_a_different_project_name(tmp_path: Path, monkeypatch):
    repo_root, init_file = _build_fake_repo(tmp_path, project_name="not-orch")
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert find_orch_source_root() is None
    assert is_orch_source_repository(repo_root) is False


def test_none_when_package_structure_does_not_match_orch_layout(tmp_path: Path, monkeypatch):
    # Declares itself as "orch" but the package does not live under
    # src/orch relative to the manifest, so it cannot be confidently
    # confirmed to be the actual running code -- must not be misidentified
    # just because of a same-named pyproject.toml.
    repo_root = tmp_path / "impostor-repo"
    pkg_dir = repo_root / "orch"
    pkg_dir.mkdir(parents=True)
    init_file = pkg_dir / "__init__.py"
    init_file.write_text("", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text('[project]\nname = "orch"\n', encoding="utf-8")
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert find_orch_source_root() is None
    assert is_orch_source_repository(repo_root) is False


def test_none_when_no_pyproject_is_found_within_search_bound(tmp_path: Path, monkeypatch):
    pkg_dir = tmp_path / "no-manifest" / "src" / "orch"
    pkg_dir.mkdir(parents=True)
    init_file = pkg_dir / "__init__.py"
    init_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert find_orch_source_root() is None
    assert is_orch_source_repository(tmp_path / "no-manifest") is False


def test_none_when_pyproject_is_malformed(tmp_path: Path, monkeypatch):
    repo_root = tmp_path / "broken-repo"
    pkg_dir = repo_root / "src" / "orch"
    pkg_dir.mkdir(parents=True)
    init_file = pkg_dir / "__init__.py"
    init_file.write_text("", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text("not valid toml [[[", encoding="utf-8")
    monkeypatch.setattr(orch, "__file__", str(init_file))

    assert find_orch_source_root() is None
