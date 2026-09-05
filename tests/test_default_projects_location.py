from __future__ import annotations

from pathlib import Path

from orch.default_projects_location import resolve_default_projects_root


def test_prefers_home_projects_when_it_exists(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "Projects").mkdir()

    result = resolve_default_projects_root()

    assert result == tmp_path / "Projects"


def test_falls_back_to_home_when_projects_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    result = resolve_default_projects_root()

    assert result == tmp_path


def test_does_not_create_projects_directory(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    resolve_default_projects_root()

    assert not (tmp_path / "Projects").exists()
