"""Local web server for `orch ui` -- combines the pure API app
(`orch.api.app.create_app`) with the built frontend (if present) and the
actual uvicorn process. See `orch.api`'s module docstring for the API/
domain boundary this sits on top of; nothing here adds any NEW business
logic or API route -- it only serves static files and binds a socket.

Kept as its own module (not inline in `cli.py`) specifically so `_cmd_ui`
can inject fakes for `create_app`/`build_server`/`run_server`/
`wait_until_ready`/`webbrowser.open` in tests -- mirrors why
`executor.py`/`orchestrator.py` are their own modules rather than being
written directly inside CLI command handlers.

DETERMINISTIC SERVER LIFETIME (Phase 4B M7): `build_server` constructs a
`uvicorn.Server` WITHOUT running it; `run_server` blocks the CALLING
thread for the server's entire lifetime (`server.run()`) -- this is
deliberately the application's own foreground lifetime owner, never a
background thread whose fate the process doesn't otherwise track (see
`orch.cli._cmd_ui`, which runs `run_server` on the main thread and
`wait_until_ready` + browser-opening on a small HELPER thread instead --
the opposite of naively backgrounding the server itself). Setting
`server.should_exit = True` (see `orch.api.routes.system`'s loopback-only
shutdown route) makes `server.run()` return normally, so `_cmd_ui` can
always follow it with deterministic cleanup (releasing the instance
lock), never an abrupt process kill.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

from orch.permissions import is_path_within_root
from orch.runtime_env import frontend_dist_dir

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_READY_TIMEOUT_SECONDS = 15.0
_READY_POLL_INTERVAL_SECONDS = 0.1

_LOOPBACK_HOSTNAMES: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


def is_loopback_host(host: str) -> bool:
    """True iff `host` can only ever refer to this machine itself.

    Fails CLOSED: any hostname/address this function cannot positively
    confirm as loopback (a bare `"0.0.0.0"`, any other literal IP, an
    unresolvable/ambiguous name, an empty string) is treated as NOT
    loopback -- see `orch.cli._cmd_ui`'s "reject an unsafe public bind by
    default" policy, which relies on this never having a false positive.
    Deliberately does NOT perform DNS resolution (a hostname resolving to
    a loopback address today could resolve elsewhere tomorrow) -- only a
    literal loopback name/address is ever accepted.
    """
    if host in _LOOPBACK_HOSTNAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_frontend_dist() -> Path | None:
    """The built React production assets directory, or `None` if it
    hasn't been built/bundled. Thin call-through to
    `orch.runtime_env.frontend_dist_dir` -- see that function for the
    source-mode-vs-frozen-mode resolution (Phase 4B M7); this module never
    re-implements that check itself.
    """
    return frontend_dist_dir()


def create_app():
    """The FULL app `orch ui` serves: the API app
    (`orch.api.app.create_app`), plus the built frontend mounted at `/`
    (if present) with a client-side-routing fallback to `index.html` for
    any path FastAPI's own routers (registered first, so `/api/v1/*`
    always matches them before this catch-all) didn't already handle.
    """
    from fastapi.responses import FileResponse

    from orch.api.app import create_app as create_api_app

    app = create_api_app()
    dist = resolve_frontend_dist()
    if dist is not None:
        index_path = dist / "index.html"

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa_fallback(full_path: str):
            candidate = dist / full_path
            if full_path and is_path_within_root(dist, candidate) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_path)

    return app


def _safe_use_colors() -> bool:
    """Whether uvicorn's default log formatter should emit ANSI color
    codes -- resolved HERE, explicitly, instead of left to uvicorn's own
    auto-detection (Phase 4B M7 windowed-launcher fix).

    Uvicorn's default logging config leaves `use_colors=None`, which makes
    `uvicorn.logging.ColourizedFormatter.__init__` unconditionally call
    `sys.stdout.isatty()` to decide. That is fine for an attached console,
    but `sys.stdout` is `None` under PyInstaller's WINDOWED subsystem (see
    `OrchLauncher.exe`, `console=False` in `packaging/orch.spec`) --
    Python itself sets stdout/stderr to `None` there, mirroring the
    historical `pythonw.exe` convention. `None.isatty()` then raises
    `AttributeError`, which `logging.config.dictConfig` re-raises as
    `ValueError("Unable to configure formatter 'default'")` -- crashing
    server startup before a single request is served (reproduced directly
    via `logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)` with
    `sys.stdout = None`; see `tests/test_ui_server.py`).

    Never raises regardless of what `sys.stdout` actually is (`None`, a
    closed file, a fake without `isatty`, ...) -- any of those fail
    CLOSED to `False` (plain, uncolored -- but still fully present --
    output), never a crash. A real attached console still gets colored
    output exactly as before this fix.
    """
    isatty = getattr(sys.stdout, "isatty", None)
    if isatty is None:
        return False
    try:
        return bool(isatty())
    except Exception:
        return False


def build_server(app, *, host: str, port: int):
    """Construct (but do not run) the `uvicorn.Server` that will own this
    process's server lifetime -- see module docstring "DETERMINISTIC
    SERVER LIFETIME". Cheap and side-effect-free (no socket is bound
    yet), so tests can freely call the real thing or inject a fake with
    the same `.run()`/`.should_exit` shape.
    """
    import uvicorn

    config = uvicorn.Config(app, host=host, port=port, log_level="warning", use_colors=_safe_use_colors())
    return uvicorn.Server(config)


def run_server(server) -> None:
    """The ONLY place this module actually binds a socket -- blocks the
    calling thread for the server's entire lifetime. Returns normally
    once `server.should_exit` is set (see `orch.api.routes.system`'s
    shutdown route) or the process receives an interrupt. Injectable (see
    `orch.cli._cmd_ui`'s use of `cli.ui_server.run_server`) so no
    automated test ever binds a real socket.
    """
    server.run()


def wait_until_ready(host: str, port: int, *, timeout_seconds: float = DEFAULT_READY_TIMEOUT_SECONDS) -> bool:
    """Poll `GET http://<host>:<port>/api/v1/health` until it responds
    successfully or `timeout_seconds` elapses. Returns whether it became
    ready -- never raises for an ordinary "not up yet" connection
    failure. This is what lets `serve` (below) call back only once the
    server is ACTUALLY accepting connections, instead of the
    open-before-ready race this milestone's audit found in the previous
    `webbrowser.open(...)`-before-`run_server(...)` ordering.
    """
    url = f"http://{host}:{port}/api/v1/health"
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as response:  # noqa: S310 -- fixed loopback URL, never user input
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError, TimeoutError):
            pass
        time.sleep(_READY_POLL_INTERVAL_SECONDS)
    return False


def serve(
    server,
    *,
    host: str,
    port: int,
    on_ready: Callable[[], None] | None = None,
    ready_timeout_seconds: float = DEFAULT_READY_TIMEOUT_SECONDS,
) -> None:
    """Run `server` for its entire lifetime on the CALLING thread (see
    module docstring "DETERMINISTIC SERVER LIFETIME"), while a small,
    separate daemon thread waits for real readiness (`wait_until_ready`)
    and then invokes `on_ready` exactly once (e.g. `orch.cli._cmd_ui`
    passes a callback that opens the browser) -- never the other way
    around. The helper thread is a daemon so it can never keep the
    process alive after `run_server` returns; if the server never
    becomes ready (a hard bind failure, for example) the helper thread
    simply times out and does nothing, while `run_server`'s own return
    (or exception) is what the caller actually observes.

    This ONE function is the seam `orch.cli._cmd_ui` fakes as a whole in
    its own tests (mirrors the pre-M7 single `run_server(app, host=,
    port=)` fake) -- `wait_until_ready`'s actual polling behavior gets
    its own dedicated, real-threading test instead (see
    `tests/test_ui_server.py`).
    """

    def _wait_and_notify() -> None:
        if wait_until_ready(host, port, timeout_seconds=ready_timeout_seconds) and on_ready is not None:
            on_ready()

    helper = threading.Thread(target=_wait_and_notify, daemon=True)
    helper.start()
    run_server(server)
