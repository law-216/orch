"""Phase 4B M7 -- tests for `orch.ui_server`'s deterministic server-lifetime
seam: `build_server` (construct without binding), `wait_until_ready` (real
polling, real loopback sockets -- the one place in this file that binds a
real ephemeral port), and `serve` (the helper-thread orchestration, with
`wait_until_ready`/`run_server` faked so it stays deterministic).
"""

from __future__ import annotations

import http.server
import threading
import time

import pytest

pytest.importorskip("uvicorn")
pytest.importorskip("fastapi")

from orch import ui_server  # noqa: E402


def test_resolve_frontend_dist_delegates_to_runtime_env(monkeypatch, tmp_path):
    monkeypatch.setattr(ui_server, "frontend_dist_dir", lambda: tmp_path)
    assert ui_server.resolve_frontend_dist() == tmp_path


def test_build_server_constructs_without_binding_a_socket():
    app = ui_server.create_app()
    server = ui_server.build_server(app, host="127.0.0.1", port=0)

    assert server.should_exit is False
    assert server.config.host == "127.0.0.1"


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
