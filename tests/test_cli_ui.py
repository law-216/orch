from __future__ import annotations

import urllib.error
from pathlib import Path

import pytest

import orch.cli as cli
from orch.cli import (
    EXIT_STOP_FAILED,
    EXIT_STOP_NOT_RUNNING,
    EXIT_STOP_TIMED_OUT,
    EXIT_SUCCESS,
    EXIT_UI_INSTANCE_LOCK_ERROR,
    EXIT_UI_REFUSED,
    main,
)
from orch.instance_lock import InstanceLock, InstanceLockOutcome


@pytest.fixture(autouse=True)
def isolated_orch_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))


class _FakeAppState:
    pass


class _FakeApp:
    def __init__(self) -> None:
        self.state = _FakeAppState()


class _FakeServer:
    def __init__(self) -> None:
        self.should_exit = False


def _make_lock(*, bind_host: str = "127.0.0.1", port: int = 8765, control_id: str = "test-control-id") -> InstanceLock:
    return InstanceLock(
        schema_version=1, process_id=4242, machine_host="test-host",
        bind_host=bind_host, port=port, control_id=control_id, acquired_at="2026-01-01T00:00:00+00:00",
    )


def _patch_ui(monkeypatch, *, dist: Path | None = None, acquire_status: str = "acquired", acquired_lock: InstanceLock | None = None):
    """Replaces every real-network/real-browser/real-lock seam `_cmd_ui`
    touches with an in-memory fake, and records each call for assertions.
    No test in this module ever binds a real socket, opens a real
    browser, or touches a real instance lock file.
    """
    calls: dict[str, object] = {}
    lock = acquired_lock or _make_lock()

    def fake_create_app():
        calls["create_app_called"] = True
        return _FakeApp()

    def fake_build_server(app, *, host, port):
        calls["build_server"] = (app, host, port)
        return _FakeServer()

    def fake_serve(server, *, host, port, on_ready=None, ready_timeout_seconds=None):
        calls["serve"] = (server, host, port)
        calls["on_ready"] = on_ready

    def fake_open(url):
        calls.setdefault("browser_opened", []).append(url)

    def fake_acquire(*, bind_host, port):
        calls["acquire_called_with"] = (bind_host, port)
        if acquire_status == "corrupt":
            return InstanceLockOutcome(status="corrupt", lock=None, error="lock file is not valid JSON")
        return InstanceLockOutcome(status=acquire_status, lock=lock)

    def fake_release(released_lock, *, path=None):
        calls["released"] = released_lock

    monkeypatch.setattr(cli.ui_server, "create_app", fake_create_app)
    monkeypatch.setattr(cli.ui_server, "build_server", fake_build_server)
    monkeypatch.setattr(cli.ui_server, "serve", fake_serve)
    monkeypatch.setattr(cli.ui_server, "resolve_frontend_dist", lambda: dist)
    monkeypatch.setattr(cli.webbrowser, "open", fake_open)
    monkeypatch.setattr(cli.instance_lock, "acquire_or_find_running_instance", fake_acquire)
    monkeypatch.setattr(cli.instance_lock, "release_instance_lock", fake_release)
    return calls, lock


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
    calls, lock = _patch_ui(monkeypatch)

    exit_code = main(["ui"])

    assert exit_code == EXIT_SUCCESS
    assert calls["create_app_called"] is True
    assert calls["acquire_called_with"] == ("127.0.0.1", 8765)
    app, host, port = calls["build_server"]
    assert host == "127.0.0.1"
    assert port == 8765
    # The app carries the ACTUAL bound host/port -- see
    # `orch.api.routes.settings.get_settings_status`, which reads exactly
    # these two attributes.
    assert app.state.orch_host == "127.0.0.1"
    assert app.state.orch_port == 8765
    assert app.state.instance_control_id == lock.control_id
    captured = capsys.readouterr()
    assert "http://127.0.0.1:8765" in captured.out
    assert "orch stop" in captured.out
    # The instance lock is released once `serve` returns -- deterministic
    # cleanup, never left dangling.
    assert calls["released"] is lock


def test_ui_custom_port(monkeypatch):
    calls, _lock = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--port", "9999"])

    assert exit_code == EXIT_SUCCESS
    _app, _host, port = calls["build_server"]
    assert port == 9999


def test_ui_opens_browser_once_ready(monkeypatch):
    """The browser only opens via `serve`'s `on_ready` callback -- i.e.
    only once the server is confirmed healthy, never unconditionally
    before binding (the pre-M7 open-before-ready race)."""
    calls, _lock = _patch_ui(monkeypatch)

    main(["ui"])

    assert "browser_opened" not in calls  # not yet -- only on_ready fires it
    on_ready = calls["on_ready"]
    on_ready()

    assert calls["browser_opened"] == ["http://127.0.0.1:8765"]


def test_ui_no_browser_flag_skips_opening_browser(monkeypatch):
    calls, _lock = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--no-browser"])

    assert exit_code == EXIT_SUCCESS
    calls["on_ready"]()  # even once "ready", no-browser must suppress opening
    assert "browser_opened" not in calls
    assert "serve" in calls  # the server still starts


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
    calls, _lock = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--host", "0.0.0.0"])

    assert exit_code == EXIT_UI_REFUSED
    assert "create_app_called" not in calls
    assert "acquire_called_with" not in calls
    assert "build_server" not in calls
    assert "browser_opened" not in calls
    captured = capsys.readouterr()
    assert "not a loopback address" in captured.err
    assert "--unsafe-allow-remote" in captured.err


def test_ui_non_loopback_host_proceeds_with_unsafe_allow_remote(monkeypatch):
    calls, _lock = _patch_ui(monkeypatch)

    exit_code = main(["ui", "--host", "0.0.0.0", "--unsafe-allow-remote"])

    assert exit_code == EXIT_SUCCESS
    _app, host, _port = calls["build_server"]
    assert host == "0.0.0.0"


def test_ui_reuses_already_running_instance(monkeypatch, capsys):
    existing = _make_lock(bind_host="127.0.0.1", port=8765)
    calls, _lock = _patch_ui(monkeypatch, acquire_status="already_running", acquired_lock=existing)

    exit_code = main(["ui", "--port", "9999"])

    assert exit_code == EXIT_SUCCESS
    # Never starts a competing backend on the second launch.
    assert "create_app_called" not in calls
    assert "build_server" not in calls
    assert "serve" not in calls
    assert "released" not in calls
    # Opens a browser tab at the EXISTING instance's own address, not the
    # (unused) address this second launch requested.
    assert calls["browser_opened"] == ["http://127.0.0.1:8765"]
    captured = capsys.readouterr()
    assert "already running" in captured.out


def test_ui_reuse_respects_no_browser_flag(monkeypatch):
    calls, _lock = _patch_ui(monkeypatch, acquire_status="already_running")

    main(["ui", "--no-browser"])

    assert "browser_opened" not in calls


def test_ui_corrupt_instance_lock_refuses_to_start(monkeypatch, capsys):
    calls, _lock = _patch_ui(monkeypatch, acquire_status="corrupt")

    exit_code = main(["ui"])

    assert exit_code == EXIT_UI_INSTANCE_LOCK_ERROR
    assert "create_app_called" not in calls
    captured = capsys.readouterr()
    assert "instance lock could not be read" in captured.err


# ---------------------------------------------------------------------------
# `orch stop`
# ---------------------------------------------------------------------------


class _FakeHTTPResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_stop_when_nothing_running_reports_not_running(monkeypatch, capsys):
    monkeypatch.setattr(cli.instance_lock, "read_instance_lock", lambda *a, **k: None)

    exit_code = main(["stop"])

    assert exit_code == EXIT_STOP_NOT_RUNNING
    captured = capsys.readouterr()
    assert "not running" in captured.out


def test_stop_posts_shutdown_and_waits_for_lock_release(monkeypatch, capsys):
    lock = _make_lock(port=8765, control_id="secret-abc")
    reads = iter([lock, lock, None])  # initial read, then poll(s) until released

    def fake_read(*a, **k):
        return next(reads, None)

    requests_made: list[object] = []

    def fake_urlopen(request, timeout=5.0):
        requests_made.append(request)
        return _FakeHTTPResponse(200)

    monkeypatch.setattr(cli.instance_lock, "read_instance_lock", fake_read)
    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(cli, "_STOP_POLL_INTERVAL_SECONDS", 0.01)

    exit_code = main(["stop"])

    assert exit_code == EXIT_SUCCESS
    assert len(requests_made) == 1
    request = requests_made[0]
    assert request.full_url == "http://127.0.0.1:8765/api/v1/system/shutdown"
    import json

    assert json.loads(request.data) == {"instance_id": "secret-abc"}
    captured = capsys.readouterr()
    assert "Orch stopped." in captured.out


def test_stop_reports_failure_when_instance_unreachable(monkeypatch, capsys):
    lock = _make_lock()
    monkeypatch.setattr(cli.instance_lock, "read_instance_lock", lambda *a, **k: lock)

    def fake_urlopen(request, timeout=5.0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    exit_code = main(["stop"])

    assert exit_code == EXIT_STOP_FAILED
    captured = capsys.readouterr()
    assert "could not reach" in captured.err


def test_stop_times_out_if_process_never_exits(monkeypatch, capsys):
    lock = _make_lock()
    monkeypatch.setattr(cli.instance_lock, "read_instance_lock", lambda *a, **k: lock)
    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda request, timeout=5.0: _FakeHTTPResponse(200))
    monkeypatch.setattr(cli, "_STOP_WAIT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(cli, "_STOP_POLL_INTERVAL_SECONDS", 0.01)

    exit_code = main(["stop"])

    assert exit_code == EXIT_STOP_TIMED_OUT
    captured = capsys.readouterr()
    assert "has not exited yet" in captured.err
