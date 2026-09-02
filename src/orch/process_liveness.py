"""Conservative, non-destructive process-liveness inspection.

`orch.crash_recovery` must never restore files, mutate a `RunRecord`, or
release a lock underneath an Orch process that might still be running --
see that module's "RECOVERY MUST NOT ATTACK A LIVE ORCH RUN". This module
is the ONE place any Orch code asks "is process X still alive?", and it
is built to be wrong in only one safe direction: it may over-report
`UNKNOWN` (never automatically acted on), but it must never report `DEAD`
for a process that could actually still be running.

NON-DESTRUCTIVE ONLY: nothing here ever sends a real signal or otherwise
affects the target process.

    POSIX: `os.kill(pid, 0)` -- signal `0` sends no actual signal; the
    kernel only performs the existence/permission check a real signal
    delivery would. `ProcessLookupError` (ESRCH) is treated as reliable
    DEAD evidence. `PermissionError` (EPERM) -- the process exists but
    this user cannot signal it -- is deliberately treated as `UNKNOWN`,
    not `ALIVE`: even though EPERM technically proves existence on most
    POSIX kernels, this module does not lean on that subtlety across
    every platform/kernel this could run on (see module docstring "FAIL
    CLOSED" below) -- any ambiguity resolves toward `UNKNOWN`.

    Windows: `OpenProcess` with only `PROCESS_QUERY_LIMITED_INFORMATION`
    (a read/query access right -- never `PROCESS_TERMINATE` or any
    right that could affect the process), then `GetExitCodeProcess` to
    check for `STILL_ACTIVE`. `ERROR_INVALID_PARAMETER` from `OpenProcess`
    (no such process) is DEAD evidence; `ERROR_ACCESS_DENIED` and any
    other failure resolve to `UNKNOWN` -- see module docstring "FAIL
    CLOSED". This deliberately never uses a signal-based or
    process-termination-adjacent API merely to test liveness.

FAIL CLOSED: any unexpected `OSError`, any access-denied condition, and
any condition this module cannot confidently interpret all resolve to
`UNKNOWN` -- never `DEAD`. A caller (see `orch.crash_recovery`) must
treat `UNKNOWN` exactly like `ALIVE` for any consequential decision
(never proceed with automatic recovery), and must never use the AGE of
any timestamp as a substitute for this check.

PID REUSE: a PID is not a perfect, permanent process identity -- after a
process exits, its PID may eventually be reused by an unrelated process.
This module has no way to disprove that the PID currently answering
"ALIVE" is a coincidentally-reused identity rather than the original
process; that would require persisting additional process-start identity
(e.g. a creation timestamp) this milestone does not yet capture -- see
`orch.execution_lock`. Being unable to rule this out is, by design, on
the SAFE side: a coincidental PID reuse can only ever cause this module
to (correctly, if overly cautiously) report `ALIVE`/refuse automatic
recovery, never to wrongly report `DEAD` and let recovery proceed
underneath a process that turns out to still be running.
"""

from __future__ import annotations

import ctypes
import os
import socket
from enum import Enum


class ProcessLiveness(str, Enum):
    """The one question every consequential recovery decision gates on."""

    ALIVE = "alive"
    DEAD = "dead"
    UNKNOWN = "unknown"


_WINDOWS_ERROR_INVALID_PARAMETER = 87
_WINDOWS_STILL_ACTIVE = 259
_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _check_liveness_posix(pid: int) -> ProcessLiveness:
    if pid <= 0:
        return ProcessLiveness.UNKNOWN
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessLiveness.DEAD
    except PermissionError:
        return ProcessLiveness.UNKNOWN
    except OSError:
        return ProcessLiveness.UNKNOWN
    return ProcessLiveness.ALIVE


def _check_liveness_windows(pid: int) -> ProcessLiveness:
    if pid <= 0:
        return ProcessLiveness.UNKNOWN
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except OSError:
        return ProcessLiveness.UNKNOWN

    handle = kernel32.OpenProcess(_WINDOWS_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == _WINDOWS_ERROR_INVALID_PARAMETER:
            return ProcessLiveness.DEAD
        return ProcessLiveness.UNKNOWN  # ERROR_ACCESS_DENIED or anything else -- fail closed

    try:
        exit_code = ctypes.c_ulong(0)
        succeeded = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not succeeded:
            return ProcessLiveness.UNKNOWN
        return ProcessLiveness.ALIVE if exit_code.value == _WINDOWS_STILL_ACTIVE else ProcessLiveness.DEAD
    finally:
        kernel32.CloseHandle(handle)


def check_process_liveness(pid: int) -> ProcessLiveness:
    """Conservatively determine whether process `pid` is alive on THIS machine.

    Never raises -- any unexpected condition resolves to `UNKNOWN` (see
    module docstring "FAIL CLOSED"). Says nothing about a PID on a
    different machine; see `current_host` and
    `orch.crash_recovery`'s host-aware gating, which never calls this for
    a lock/claim recorded on a different host in the first place.
    """
    try:
        if os.name == "nt":
            return _check_liveness_windows(pid)
        return _check_liveness_posix(pid)
    except Exception:
        return ProcessLiveness.UNKNOWN


def current_host() -> str | None:
    """Best-effort current hostname, or `None` if it could not be determined.

    Mirrors `orch.execution_lock`'s identical helper -- kept as an
    independent, small duplication rather than a shared import, exactly
    like this codebase's other safety-critical modules each re-derive
    their own path/identity checks instead of trusting a shared call
    site (see e.g. `orch.file_application`'s module docstring).
    """
    try:
        return socket.gethostname()
    except OSError:
        return None
