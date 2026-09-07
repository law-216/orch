"""Phase 4B M8 -- `OrchUpdaterHelper`: the small, SEPARATE process that
waits for the main Orch process to exit, independently re-verifies the
staged artifact, runs the installer, and relaunches. See this milestone's
plan, Part G "self-update process boundary" -- Orch cannot safely overwrite
its own running files, so this boundary exists as its own tiny, fully
unit-testable executable rather than the main process trying to update
itself.

MINIMUM LOGIC ONLY: no manifest parsing, no manifest-signature
verification (the main Orch process already did that, before ever staging
anything) -- this module re-verifies ONLY the artifact hash/size it was
told, against the file it can independently see on disk (never trusts "the
main process already checked" across a process boundary -- see
`orch.updater.staging.revalidate_staged_artifact`, the same function
`UpdateService.current_state` uses for its own equivalent re-check). No
network access beyond the ONE loopback call this module makes to request a
graceful shutdown -- the exact same `/api/v1/system/shutdown` route
`orch.cli._cmd_stop` already uses.

NEVER A PID KILL: `_request_graceful_shutdown` is the ONLY way this module
ever asks Orch to stop -- loopback-only, `control_id`-gated, exactly
mirroring `orch stop`. If Orch does not exit within
`_SHUTDOWN_WAIT_TIMEOUT_SECONDS`, this module gives up and reports `FAILED`
-- it never escalates to a forceful kill.

WHY THE HELPER (NOT THE MAIN PROCESS) REQUESTS SHUTDOWN: the main process's
`POST /api/v1/updates/install` route only LAUNCHES this helper and returns
its own HTTP response immediately -- if the main process shut itself down
synchronously inside that request handler, the response could never reach
the browser. The helper requesting shutdown, from a separate process,
after it has already started, is what makes this ordering safe.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.updater.installer_invoke import build_silent_install_argv
from orch.updater.staging import revalidate_staged_artifact
from orch.updater.state import STATE_SCHEMA_VERSION, UpdateStateRecord, UpdateStatus, save_state

_SHUTDOWN_WAIT_TIMEOUT_SECONDS = 30.0
_SHUTDOWN_POLL_INTERVAL_SECONDS = 0.2
_INSTALLER_TIMEOUT_SECONDS = 600.0


class HelperFailure(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class HelperArgs:
    installer_path: Path
    expected_sha256: str
    expected_size: int
    install_dir: Path
    bind_host: str
    port: int
    control_id: str
    log_path: Path
    state_path: Path | None = None  # test seam only -- production always uses the default location


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _request_graceful_shutdown(*, port: int, control_id: str) -> None:
    """Loopback-only, exactly mirrors `orch.cli._cmd_stop` -- see module
    docstring "NEVER A PID KILL". Always dials `127.0.0.1`, never
    `bind_host` itself, for the same reason `_cmd_stop` does.
    """
    url = f"http://127.0.0.1:{port}/api/v1/system/shutdown"
    body = json.dumps({"instance_id": control_id}).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:  # noqa: S310 -- fixed loopback URL
            if response.status != 200:
                raise HelperFailure(f"Orch refused the shutdown request (status {response.status}).")
    except urllib.error.URLError as exc:
        raise HelperFailure(f"Could not reach the running Orch instance to request shutdown: {exc}") from None


def _wait_for_process_exit(*, port: int, timeout_seconds: float) -> bool:
    """Poll `/api/v1/health` until it stops responding (the process has
    exited and released the port) or `timeout_seconds` elapses."""
    url = f"http://127.0.0.1:{port}/api/v1/health"
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url, timeout=1.0).close()  # noqa: S310 -- fixed loopback URL
        except (urllib.error.URLError, OSError, TimeoutError):
            return True
        time.sleep(_SHUTDOWN_POLL_INTERVAL_SECONDS)
    return False


def _relaunch(install_dir: Path) -> bool:
    """Re-resolves `OrchLauncher.exe` from `install_dir` AFTER install
    success -- never assumes the pre-install path is still what it was
    (see this milestone's plan, "RESTART": "do not assume the old
    executable path still exists until installer success is confirmed").
    Returns `False` (never raises) if the launcher cannot be found/started
    -- the caller treats that as "installed, but needs a manual restart",
    never as an install failure (see `run_update`).
    """
    launcher = install_dir / "OrchLauncher.exe"
    if not launcher.is_file():
        return False
    try:
        subprocess.Popen([str(launcher)], close_fds=True)
    except OSError:
        return False
    return True


def _save(record: UpdateStateRecord, *, path: Path | None) -> UpdateStateRecord:
    save_state(record, path=path)
    return record


def _failed(reason: str, *, path: Path | None) -> UpdateStateRecord:
    return _save(
        UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.FAILED, channel=None, target_version=None,
            staged_path=None, staged_sha256=None, staged_size=None, release_notes_url=None, failure_reason=reason, updated_at=_utc_now_iso(),
        ),
        path=path,
    )


def run_update(args: HelperArgs) -> UpdateStateRecord:
    """The helper's entire job, start to finish -- see module docstring.

    Never raises for an ordinary failure (unreachable Orch, timeout,
    verification mismatch, non-zero installer exit, relaunch failure) --
    every one becomes a persisted `FAILED` (or, for a successful install
    with only relaunch failing, `RESTART_PENDING`) `UpdateStateRecord`,
    per this milestone's "all errors must be bounded and secret-safe."
    """
    try:
        _request_graceful_shutdown(port=args.port, control_id=args.control_id)
    except HelperFailure as exc:
        return _failed(exc.reason, path=args.state_path)

    if not _wait_for_process_exit(port=args.port, timeout_seconds=_SHUTDOWN_WAIT_TIMEOUT_SECONDS):
        return _failed("Orch did not exit within the expected time; the update was not installed.", path=args.state_path)

    if not revalidate_staged_artifact(
        args.installer_path, expected_sha256=args.expected_sha256, expected_size=args.expected_size
    ):
        return _failed(
            "The staged installer could not be independently re-verified; the update was not installed.",
            path=args.state_path,
        )

    invocation = build_silent_install_argv(args.installer_path, log_path=args.log_path)
    try:
        result = subprocess.run(invocation.argv, timeout=_INSTALLER_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _failed(f"Could not run the installer: {exc}", path=args.state_path)

    if result.returncode != 0:
        return _failed(
            f"Installer exited with code {result.returncode}; see log at '{invocation.log_path}'.",
            path=args.state_path,
        )

    # Installer succeeded -- everything from here on is "how do we get the
    # user back into a running Orch", never a reason to report FAILURE.
    _save(
        UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.RESTART_PENDING, channel=None,
            target_version=None, staged_path=None, staged_sha256=None, staged_size=None, release_notes_url=None, failure_reason=None,
            updated_at=_utc_now_iso(),
        ),
        path=args.state_path,
    )

    if _relaunch(args.install_dir):
        return _save(
            UpdateStateRecord(
                schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.IDLE, channel=None, target_version=None,
                staged_path=None, staged_sha256=None, staged_size=None, release_notes_url=None, failure_reason=None, updated_at=_utc_now_iso(),
            ),
            path=args.state_path,
        )

    return _save(
        UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.RESTART_PENDING, channel=None,
            target_version=None, staged_path=None, staged_sha256=None, staged_size=None, release_notes_url=None,
            failure_reason="Orch installed successfully but could not be relaunched automatically. Start it from the Start Menu.",
            updated_at=_utc_now_iso(),
        ),
        path=args.state_path,
    )


def build_helper_argv(
    helper_exe: Path,
    *,
    installer_path: Path,
    sha256: str,
    size: int,
    install_dir: Path,
    host: str,
    port: int,
    control_id: str,
    log_path: Path,
) -> list[str]:
    """The EXACT, fixed argv `orch.api.routes.updates`'s install route
    launches `OrchUpdaterHelper.exe` with -- a plain list, always
    `shell=False`-compatible, never a string a shell could re-interpret.
    Kept as its own small, independently testable function so the route
    itself never hand-assembles this list inline.
    """
    return [
        str(helper_exe),
        "--installer", str(installer_path),
        "--sha256", sha256,
        "--size", str(size),
        "--install-dir", str(install_dir),
        "--host", host,
        "--port", str(port),
        "--control-id", control_id,
        "--log", str(log_path),
    ]


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch-updater-helper")
    parser.add_argument("--installer", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--size", required=True, type=int)
    parser.add_argument("--install-dir", required=True, type=Path)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--control-id", required=True)
    parser.add_argument("--log", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argument_parser()
    parsed = parser.parse_args(argv)
    args = HelperArgs(
        installer_path=parsed.installer, expected_sha256=parsed.sha256, expected_size=parsed.size,
        install_dir=parsed.install_dir, bind_host=parsed.host, port=parsed.port, control_id=parsed.control_id,
        log_path=parsed.log,
    )
    record = run_update(args)
    return 0 if record.status in (UpdateStatus.IDLE, UpdateStatus.RESTART_PENDING) else 1


if __name__ == "__main__":
    sys.exit(main())
