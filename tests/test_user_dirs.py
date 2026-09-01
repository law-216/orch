from pathlib import Path

from orch.user_dirs import get_orch_home


def test_explicit_override_wins(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "env-home"))
    result = get_orch_home(override=tmp_path / "explicit-home")
    assert result == tmp_path / "explicit-home"


def test_env_var_override_used_when_no_explicit_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "env-home"))
    assert get_orch_home() == tmp_path / "env-home"


def test_default_location_does_not_hardcode_username(monkeypatch):
    monkeypatch.delenv("ORCH_HOME", raising=False)
    home = get_orch_home()
    assert "Orch" in home.parts or "orch" in home.parts
