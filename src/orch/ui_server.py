"""Local web server for `orch ui` -- combines the pure API app
(`orch.api.app.create_app`) with the built frontend (if present) and the
actual uvicorn process. See `orch.api`'s module docstring for the API/
domain boundary this sits on top of; nothing here adds any NEW business
logic or API route -- it only serves static files and binds a socket.

Kept as its own module (not inline in `cli.py`) specifically so `_cmd_ui`
can inject fakes for `create_app`/`run_server`/`webbrowser.open` in tests --
mirrors why `executor.py`/`orchestrator.py` are their own modules rather
than being written directly inside CLI command handlers.
"""

from __future__ import annotations

import ipaddress
from pathlib import Path

from orch.permissions import is_path_within_root

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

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
    """`web/dist/` relative to this package's OWN source location -- `None`
    if it hasn't been built yet.

    See this milestone's "DISTRIBUTION POLICY": `web/dist/` is a local
    build artifact (gitignored, produced by `npm run build`), not yet
    bundled into the Python wheel/sdist -- packaging it for a plain `pip
    install orch` (no local repo checkout) is real, separate packaging
    work left for a later milestone. Resolving relative to `__file__`
    (rather than the current working directory) means this works
    identically for an editable (`pip install -e .`) checkout regardless
    of where `orch ui` is invoked from.
    """
    # <repo>/src/orch/ui_server.py -> <repo>/src/orch -> <repo>/src -> <repo> -> <repo>/web/dist
    candidate = Path(__file__).resolve().parent.parent.parent / "web" / "dist"
    if (candidate / "index.html").is_file():
        return candidate
    return None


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


def run_server(app, *, host: str, port: int) -> None:
    """The ONLY place this module actually binds a socket -- a thin,
    blocking `uvicorn.run` wrapper. Injectable (see
    `orch.cli._cmd_ui`'s `server_runner` parameter) so no automated test
    ever calls this for real.
    """
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="warning")
