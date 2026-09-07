from __future__ import annotations

import sys
from pathlib import Path

from orch.runtime_env import (
    frontend_dist_dir,
    is_frozen,
    packaged_resource_root,
    reference_python_executable,
)


def test_is_frozen_false_in_normal_test_run():
    assert is_frozen() is False


def test_reference_python_executable_is_sys_executable_in_source_mode():
    assert reference_python_executable() == sys.executable


def test_frontend_dist_dir_source_mode_resolves_to_repo_web_dist(tmp_path, monkeypatch):
    # <repo>/src/orch/runtime_env.py -> <repo>; simulate by pointing the
    # source-mode root lookup at a scratch tree with a fake built frontend.
    fake_repo = tmp_path / "fake-repo"
    (fake_repo / "web" / "dist").mkdir(parents=True)
    (fake_repo / "web" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")

    import orch.runtime_env as runtime_env

    monkeypatch.setattr(runtime_env, "_source_repo_root", lambda: fake_repo)

    assert frontend_dist_dir() == fake_repo / "web" / "dist"


def test_frontend_dist_dir_returns_none_when_not_built(tmp_path, monkeypatch):
    fake_repo = tmp_path / "fake-repo-unbuilt"
    fake_repo.mkdir(parents=True)

    import orch.runtime_env as runtime_env

    monkeypatch.setattr(runtime_env, "_source_repo_root", lambda: fake_repo)

    assert frontend_dist_dir() is None


def test_packaged_resource_root_prefers_meipass(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert packaged_resource_root() == tmp_path


def test_packaged_resource_root_falls_back_to_executable_dir_without_meipass(monkeypatch, tmp_path: Path):
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    fake_exe = tmp_path / "Orch.exe"
    fake_exe.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    assert packaged_resource_root() == tmp_path


def test_frontend_dist_dir_frozen_mode_uses_packaged_resource_root(monkeypatch, tmp_path: Path):
    bundle_root = tmp_path / "bundle"
    (bundle_root / "web" / "dist").mkdir(parents=True)
    (bundle_root / "web" / "dist" / "index.html").write_text("<html></html>", encoding="utf-8")

    import orch.runtime_env as runtime_env

    monkeypatch.setattr(runtime_env, "is_frozen", lambda: True)
    monkeypatch.setattr(runtime_env, "packaged_resource_root", lambda: bundle_root)

    assert frontend_dist_dir() == bundle_root / "web" / "dist"


def test_reference_python_executable_frozen_mode_never_returns_orch_exe_itself(monkeypatch):
    """The single most important guarantee this module provides: in a
    frozen build, `sys.executable` IS `Orch.exe` -- this must never be
    handed back as a "trusted Python interpreter" (see module docstring
    "NEVER USE Orch.exe AS PROJECT PYTHON").
    """
    import orch.runtime_env as runtime_env

    monkeypatch.setattr(runtime_env, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "executable", "C:\\Program Files\\Orch\\Orch.exe")
    monkeypatch.setattr(runtime_env.shutil, "which", lambda name: None)

    assert reference_python_executable() is None


def test_reference_python_executable_frozen_mode_finds_real_external_python(monkeypatch):
    import orch.runtime_env as runtime_env

    monkeypatch.setattr(runtime_env, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "executable", "C:\\Program Files\\Orch\\Orch.exe")

    def fake_which(name: str):
        return "C:\\Python313\\python.exe" if name == "python3" else None

    monkeypatch.setattr(runtime_env.shutil, "which", fake_which)

    assert reference_python_executable() == "C:\\Python313\\python.exe"
