from __future__ import annotations

import os
import subprocess
import sys

from orch.process_liveness import ProcessLiveness, check_process_liveness, current_host

PYTHON = sys.executable


def test_self_process_is_alive():
    assert check_process_liveness(os.getpid()) == ProcessLiveness.ALIVE


def test_exited_child_process_is_dead():
    process = subprocess.Popen([PYTHON, "-c", "pass"])
    pid = process.pid
    process.wait()

    assert check_process_liveness(pid) == ProcessLiveness.DEAD


def test_a_pid_almost_certainly_never_assigned_is_dead():
    assert check_process_liveness(999_999_999) == ProcessLiveness.DEAD


def test_degenerate_pid_values_are_unknown_not_dead():
    """Zero/negative are never valid process identities -- this must never
    be reported as DEAD (which would let a caller treat it as crash
    evidence); UNKNOWN is the only safe answer.
    """
    assert check_process_liveness(0) == ProcessLiveness.UNKNOWN
    assert check_process_liveness(-1) == ProcessLiveness.UNKNOWN


def test_check_process_liveness_never_raises_for_unexpected_input():
    # A wildly out-of-range value must still resolve, never propagate an
    # exception into a caller that assumed this function is exception-safe.
    result = check_process_liveness(2**31)
    assert isinstance(result, ProcessLiveness)


def test_current_host_returns_a_non_empty_string_or_none():
    host = current_host()
    assert host is None or (isinstance(host, str) and host)
