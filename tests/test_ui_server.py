"""Phase 4B M7 -- tests for `orch.ui_server`'s deterministic server-lifetime
seam: `build_server` (construct without binding), `wait_until_ready` (real
polling, real loopback sockets -- the one place in this file that binds a
real ephemeral port), and `serve` (the helper-thread orchestration, with
`wait_until_ready`/`run_server` faked so it stays deterministic).
"""

from __future__ import annotations

import copy
import http.server
import logging.config
import socket
import sys
import threading
import time

import pytest

pytest.importorskip("uvicorn")
pytest.importorskip("fastapi")

import uvicorn.config  # noqa: E402

from orch import ui_server  # noqa: E402


def test_resolve_frontend_dist_delegates_to_runtime_env(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_server, "frontend_dist_dir", lambda: tmp_path)
    assert ui_server.resolve_frontend_dist() == tmp_path


def test_build_server_constructs_without_binding_a_socket():
    app = ui_server.create_app()
    server = ui_server.build_server(app, host="127.0.0.1", port=0)

    assert server.should_exit is False
    assert server.config.host == "127.0.0.1"


# ---------------------------------------------------------------------------
# Phase 4B M7 -- windowed-launcher regression: "Unable to configure
# formatter 'default'".
#
# ROOT CAUSE: `OrchLauncher.exe` is a PyInstaller WINDOWED (console=False)
# executable -- Python itself sets `sys.stdout`/`sys.stderr` to `None`
# there (the historical `pythonw.exe` convention; PyInstaller mirrors it),
# never a fake/null stream. Uvicorn's default logging config leaves
# `use_colors=None`, which makes
# `uvicorn.logging.ColourizedFormatter.__init__` unconditionally call
# `sys.stdout.isatty()`. `None.isatty()` raises `AttributeError`, which
# `logging.config.dictConfig` re-raises as exactly
# `ValueError("Unable to configure formatter 'default'")` -- the literal
# message the ACTUAL installed OrchLauncher.exe popped up. `_safe_use_colors`
# (see `orch.ui_server`) fixes this by always resolving a real `True`/
# `False` before `uvicorn.Config` is ever built, so `use_colors` is never
# left as `None` for uvicorn to unsafely auto-detect.
# ---------------------------------------------------------------------------


def test_uvicorns_default_logging_config_reproduces_the_reported_crash(monkeypatch):
    """Proves the ROOT CAUSE, independent of any of `orch`'s own code --
    this is uvicorn's own default `LOGGING_CONFIG`, applied exactly as
    `uvicorn.Config.configure_logging` would, with `sys.stdout` `None`
    (the actual windowed-subsystem condition). If a future uvicorn upgrade
    ever changes this behavior, this test (not just the ones below that
    exercise `orch`'s own workaround) will tell us.

    Uses a DEEP COPY of `uvicorn.config.LOGGING_CONFIG`, never the module
    dict itself: `uvicorn.Config`'s own `log_config` parameter defaults to
    that exact same dict OBJECT (a mutable-default-argument pattern), and
    `Config.configure_logging` mutates `formatters.*.use_colors` in place
    on whatever dict it was given -- so any earlier test in this same
    process that already built a real `uvicorn.Config` (every other test
    in this file does) permanently overwrites the module-level `None` with
    a concrete `True`/`False` (proven by
    `test_build_server_leaves_a_visible_trace_on_uvicorns_shared_config_dict`
    below). This test explicitly forces `use_colors` back to `None` on its
    OWN copy after deep-copying -- reproducing "a fresh process that has
    never yet called `configure_logging`" deterministically, rather than
    depending on module-import/test-execution ordering to keep the shared
    global un-mutated.
    """
    monkeypatch.setattr(sys, "stdout", None)
    isolated_config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    isolated_config["formatters"]["default"]["use_colors"] = None

    with pytest.raises(ValueError, match="Unable to configure formatter 'default'") as excinfo:
        logging.config.dictConfig(isolated_config)

    assert isinstance(excinfo.value.__cause__, AttributeError)


def test_build_server_leaves_a_visible_trace_on_uvicorns_shared_config_dict():
    """Documents the (harmless, but worth pinning down) side effect
    discovered while writing this regression suite: `uvicorn.Config`
    defaults `log_config` to the literal `uvicorn.config.LOGGING_CONFIG`
    module dict, and `configure_logging` mutates it in place whenever
    `use_colors` was resolved to a concrete bool -- which `_safe_use_colors`
    now always does. Harmless in production (every real process only ever
    builds ONE server, always driven by `_safe_use_colors`'s own fresh
    resolution -- nothing ever reads the stale value), but worth a test so
    nobody "fixes" this by reverting to an un-copied module constant
    without realizing why the reproduction test above needs its own copy.
    """
    app = ui_server.create_app()
    ui_server.build_server(app, host="127.0.0.1", port=0)

    assert uvicorn.config.LOGGING_CONFIG["formatters"]["default"]["use_colors"] in (True, False)


@pytest.mark.parametrize(
    "stdout_value, expected",
    [
        pytest.param(None, False, id="stdout-is-None-(PyInstaller windowed subsystem)"),
        pytest.param(object(), False, id="stdout-has-no-isatty-attribute"),
    ],
)
def test_safe_use_colors_fails_closed_never_raises(monkeypatch, stdout_value, expected):
    monkeypatch.setattr(sys, "stdout", stdout_value)
    assert ui_server._safe_use_colors() is expected


def test_safe_use_colors_fails_closed_when_isatty_itself_raises(monkeypatch):
    class _BrokenStream:
        def isatty(self):
            raise OSError("simulated broken stream")

    monkeypatch.setattr(sys, "stdout", _BrokenStream())
    assert ui_server._safe_use_colors() is False


@pytest.mark.parametrize("isatty_value", [True, False])
def test_safe_use_colors_reflects_a_real_streams_isatty(monkeypatch, isatty_value):
    class _FakeConsoleStream:
        def isatty(self):
            return isatty_value

    monkeypatch.setattr(sys, "stdout", _FakeConsoleStream())
    assert ui_server._safe_use_colors() is isatty_value


def test_build_server_does_not_crash_with_stdout_and_stderr_none(monkeypatch):
    """The exact simulated windowed-launcher environment the M7 audit was
    asked for: `sys.stdout is None` and `sys.stderr is None`. Before the
    fix, this raised `ValueError("Unable to configure formatter
    'default'")` from inside `uvicorn.Config(...)`."""
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    app = ui_server.create_app()
    server = ui_server.build_server(app, host="127.0.0.1", port=0)

    assert server.should_exit is False


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_windowed_launcher_bootstrap_serves_real_requests_with_no_console(monkeypatch):
    """End-to-end regression, not just a unit check of the formatter fix:
    with `sys.stdout`/`sys.stderr` simulated as the real PyInstaller
    windowed-subsystem `None`, an ACTUAL server binds a real loopback
    socket, actually answers `/api/v1/health`, and shuts down gracefully
    -- proving the full `OrchLauncher.exe` bootstrap path (`build_server`
    -> `run_server`/`serve` -> `wait_until_ready`) survives with no
    console attached at all, exactly like the real bug report.
    """
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    port = _free_loopback_port()
    app = ui_server.create_app()
    server = ui_server.build_server(app, host="127.0.0.1", port=port)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        assert ui_server.wait_until_ready("127.0.0.1", port, timeout_seconds=10.0) is True
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)

    assert not thread.is_alive()


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 -- stdlib method name
        if self.path == "/api/v1/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):  # silence stdlib default request logging
        pass


@pytest.fixture
def health_server():
    httpd = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        thread.join(timeout=5.0)


def test_wait_until_ready_returns_true_once_health_responds(health_server):
    port = health_server.server_address[1]
    assert ui_server.wait_until_ready("127.0.0.1", port, timeout_seconds=5.0) is True


def test_wait_until_ready_times_out_when_nothing_is_listening():
    # An ephemeral port nothing is bound to -- connection refused every
    # poll -- must return False, never raise, once the timeout elapses.
    started = time.monotonic()
    result = ui_server.wait_until_ready("127.0.0.1", 65432, timeout_seconds=0.3)
    elapsed = time.monotonic() - started

    assert result is False
    assert elapsed < 5.0


def test_serve_runs_server_on_calling_thread_and_calls_on_ready_once_ready(monkeypatch):
    calls: list[str] = []

    class _FakeServer:
        def run(self):
            calls.append("run")

    monkeypatch.setattr(ui_server, "wait_until_ready", lambda host, port, timeout_seconds: True)

    ready_event = threading.Event()

    def on_ready():
        calls.append("ready")
        ready_event.set()

    ui_server.serve(_FakeServer(), host="127.0.0.1", port=8765, on_ready=on_ready)

    assert ready_event.wait(timeout=5.0)
    assert "run" in calls
    assert "ready" in calls


def test_serve_never_calls_on_ready_if_server_never_becomes_healthy(monkeypatch):
    calls: list[str] = []

    class _FakeServer:
        def run(self):
            calls.append("run")

    monkeypatch.setattr(ui_server, "wait_until_ready", lambda host, port, timeout_seconds: False)

    def on_ready():
        calls.append("ready")

    ui_server.serve(_FakeServer(), host="127.0.0.1", port=8765, on_ready=on_ready)

    # Give the (never-firing) helper thread a moment; it must genuinely
    # never call on_ready, not just "not yet".
    time.sleep(0.2)
    assert calls == ["run"]
