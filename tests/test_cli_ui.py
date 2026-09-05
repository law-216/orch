from __future__ import annotations

from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import EXIT_SUCCESS, EXIT_UI_REFUSED, main


@pytest.fixture(autouse=True)
def isolated_orch_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))


class _FakeAppState:
    pass


class _FakeApp:
    def __init__(self) -> None:
        self.state = _FakeAppState()


def _patch_ui(monkeypatch, *, dist: Path | None = None):
    """Replaces every real-network/real-browser seam `_cmd_ui` touches
    with an in-memory fake, and records each call for assertions. No test
    in this module ever binds a real socket or opens a real browser.
    """
    calls: dict[str, object] = {}

    def fake_create_app():
        calls["create_app_called"] = True
        return _FakeApp()

    def fake_run_server(app, *, host, port):
        calls["run_server"] = (app, host, port)

    def fake_open(url):
        calls.setdefault("browser_opened", []).append(url)

    monkeypatch.setattr(cli.ui_server, "create_app", fake_create_app)
    monkeypatch.setattr(cli.ui_server, "run_server", fake_run_server)
    monkeypatch.setattr(cli.ui_server, "resolve_frontend_dist", lambda: dist)
    monkeypatch.setattr(cli.webbrowser, "open", fake_open)
    return calls


def test_ui_help_works(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["ui", "--help"])
    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--host" in captured.out
    assert "--port" in captured.out
    assert "--no-browser" in captured.out
    assert "--unsafe-allow-remote" in captured.out


def test_ui_default_host_and_port(monkeypatch, capsys):
    calls = _patch_ui(monkeypatch)

    exit_code = main(["ui"])

    assert exit_code == EXIT_SUCCESS
    assert calls["create_app_called"] is True
    app, host, port = calls["run_server"]
    assert host == "127.0.0.1"
    assert port == 8765
    # The app carries the ACTUAL bound host/port -- see
    # `orch.api.routes.settings.get_settings_status`, which reads exactly
    # these two attributes.
    assert app.state.orch_host == "127.0.0.1"
    assert app.state.orch_port == 8765
    captured = capsys.readouterr()
    assert "http://127.0.0.1:8765" in captured.out
    assert "Press Ctrl+C to stop." in captured.out


def test_ui_custom_port(monkeypatch):
    calls = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--port", "9999"])

    assert exit_code == EXIT_SUCCESS
    _app, _host, port = calls["run_server"]
    assert port == 9999


def test_ui_opens_browser_by_default(monkeypatch):
    calls = _patch_ui(monkeypatch)

    main(["ui"])

    assert calls["browser_opened"] == ["http://127.0.0.1:8765"]


def test_ui_no_browser_flag_skips_opening_browser(monkeypatch):
    calls = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--no-browser"])

    assert exit_code == EXIT_SUCCESS
    assert "browser_opened" not in calls
    assert "run_server" in calls  # the server still starts


def test_ui_unbuilt_frontend_prints_a_note(monkeypatch, capsys):
    _patch_ui(monkeypatch, dist=None)

    main(["ui"])

    captured = capsys.readouterr()
    assert "Frontend not built yet" in captured.out


def test_ui_built_frontend_omits_the_note(monkeypatch, capsys, tmp_path: Path):
    _patch_ui(monkeypatch, dist=tmp_path)

    main(["ui"])

    captured = capsys.readouterr()
    assert "Frontend not built yet" not in captured.out


def test_ui_rejects_non_loopback_host_by_default(monkeypatch, capsys):
    calls = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--host", "0.0.0.0"])

    assert exit_code == EXIT_UI_REFUSED
    assert "create_app_called" not in calls
    assert "run_server" not in calls
    assert "browser_opened" not in calls
    captured = capsys.readouterr()
    assert "not a loopback address" in captured.err
    assert "--unsafe-allow-remote" in captured.err


def test_ui_non_loopback_host_proceeds_with_unsafe_allow_remote(monkeypatch):
    calls = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--host", "0.0.0.0", "--unsafe-allow-remote"])

    assert exit_code == EXIT_SUCCESS
    _app, host, _port = calls["run_server"]
    assert host == "0.0.0.0"
