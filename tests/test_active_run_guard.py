"""Phase 4A M6 -- `orch.active_run_guard`: live vs. stale vs. ambiguous
execution-lock distinction for provider/credential/billing mutation
gating.

Never touches a real OS process -- liveness is driven by constructing
lock files with either the CURRENT process's own pid (genuinely alive,
for the "live" cases) or a pid recorded on a DIFFERENT, fabricated
hostname (making liveness unconditionally `UNKNOWN`, mirroring
`orch.crash_recovery`'s own host-matching test technique) or by directly
monkeypatching `orch.active_run_guard.check_process_liveness` for a
`DEAD` verdict without needing a real dead PID.
"""

from __future__ import annotations

import json
import os

import pytest

from orch.active_run_guard import ActiveRunGuardState, check_active_run_guard
from orch.execution_lock import acquire_execution_lock
from orch.process_liveness import ProcessLiveness, current_host
from orch.project_registry import ProjectRegistry


@pytest.fixture
def registry(tmp_path):
    return ProjectRegistry(tmp_path / "orch-home" / "projects.json")


def _register(tmp_path, registry, name):
    root = tmp_path / name
    (root / ".orch" / "state" / "locks").mkdir(parents=True)
    registry.add_project(root, name=name)
    return root


def test_no_registered_projects_is_idle(registry):
    result = check_active_run_guard(registry)
    assert result.state == ActiveRunGuardState.IDLE


def test_registered_project_with_no_lock_is_idle(tmp_path, registry):
    _register(tmp_path, registry, "proj1")
    result = check_active_run_guard(registry)
    assert result.state == ActiveRunGuardState.IDLE


def test_live_lock_owned_by_this_process_blocks(tmp_path, registry):
    root = _register(tmp_path, registry, "proj1")
    acquire_execution_lock(root / ".orch", run_id="r1", plan_id="p1")

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.ACTIVE
    assert "r1" in result.reason
    assert "cannot be changed" in result.reason


def test_dead_owner_lock_is_idle_not_permanently_blocked(tmp_path, registry, monkeypatch):
    """A crashed run's lock (owner PID confirmed DEAD) must never
    permanently block provider settings -- see this milestone's 'LIVE VS.
    STALE'."""
    root = _register(tmp_path, registry, "proj1")
    acquire_execution_lock(root / ".orch", run_id="r1", plan_id="p1")

    import orch.active_run_guard as guard_module

    monkeypatch.setattr(guard_module, "check_process_liveness", lambda pid: ProcessLiveness.DEAD)

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.IDLE


def test_lock_recorded_on_a_different_host_is_unknown_and_blocks(tmp_path, registry):
    """A lock's `host` not matching this machine makes local PID inspection
    meaningless -- `UNKNOWN`, which fails closed (blocks), exactly like
    `orch.crash_recovery`'s identical host-matching gate."""
    root = _register(tmp_path, registry, "proj1")
    lock_path = root / ".orch" / "state" / "locks" / "execution.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "run_id": "r1",
                "plan_id": "p1",
                "acquired_at": "2020-01-01T00:00:00+00:00",
                "process_id": os.getpid(),
                "host": "some-other-machine-entirely",
            }
        ),
        encoding="utf-8",
    )

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.ACTIVE  # UNKNOWN fails closed as active


def test_corrupt_lock_is_ambiguous_with_truthful_recovery_message(tmp_path, registry):
    root = _register(tmp_path, registry, "proj1")
    lock_path = root / ".orch" / "state" / "locks" / "execution.json"
    lock_path.write_text("not valid json {{{", encoding="utf-8")

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.AMBIGUOUS
    assert "orch recover" in result.reason
    assert "cannot be changed" not in result.reason  # distinct from the "active" message


def test_active_run_in_one_project_blocks_even_if_another_is_idle(tmp_path, registry):
    _register(tmp_path, registry, "idle-proj")
    busy_root = _register(tmp_path, registry, "busy-proj")
    acquire_execution_lock(busy_root / ".orch", run_id="r1", plan_id="p1")

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.ACTIVE


def test_never_mutates_or_removes_a_lock(tmp_path, registry):
    root = _register(tmp_path, registry, "proj1")
    acquire_execution_lock(root / ".orch", run_id="r1", plan_id="p1")
    lock_path = root / ".orch" / "state" / "locks" / "execution.json"
    before = lock_path.read_bytes()

    check_active_run_guard(registry)

    assert lock_path.read_bytes() == before


def test_registered_project_root_missing_entirely_is_idle(tmp_path, registry):
    """A registered project whose root no longer exists on disk must never
    make this check raise -- it is simply treated as having no lock."""
    root = tmp_path / "gone"
    registry.add_project(root, name="gone")

    result = check_active_run_guard(registry)

    assert result.state == ActiveRunGuardState.IDLE
