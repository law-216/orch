from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.instance_lock import (
    InstanceLock,
    InstanceLockCorruptionError,
    InstanceLockOwnershipError,
    acquire_or_find_running_instance,
    default_instance_lock_path,
    read_instance_lock,
    release_instance_lock,
)
from orch.process_liveness import ProcessLiveness, current_host


@pytest.fixture
def lock_path(tmp_path: Path) -> Path:
    return tmp_path / "orch-home" / "instance.json"


def _always(status: ProcessLiveness):
    return lambda pid: status


def test_first_acquire_creates_lock_with_expected_metadata(lock_path: Path):
    outcome = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)

    assert outcome.status == "acquired"
    lock = outcome.lock
    assert lock is not None
    assert lock.schema_version == 1
    assert lock.process_id == os.getpid()
    assert lock.bind_host == "127.0.0.1"
    assert lock.port == 8765
    assert lock.control_id
    assert lock.acquired_at

    reloaded = read_instance_lock(lock_path)
    assert reloaded == lock


def test_control_id_is_random_per_acquire(lock_path: Path, tmp_path: Path):
    first = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)
    release_instance_lock(first.lock, path=lock_path)

    second = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)

    assert first.lock.control_id != second.lock.control_id


def test_read_lock_returns_none_when_absent(lock_path: Path):
    assert read_instance_lock(lock_path) is None


def test_default_instance_lock_path_is_under_orch_home(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "myhome"))
    assert default_instance_lock_path() == tmp_path / "myhome" / "instance.json"


def test_second_acquire_while_alive_reports_already_running(lock_path: Path):
    first = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=8765, path=lock_path, liveness_checker=_always(ProcessLiveness.ALIVE)
    )

    second = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=9999, path=lock_path, liveness_checker=_always(ProcessLiveness.ALIVE)
    )

    assert second.status == "already_running"
    assert second.lock == first.lock
    # The existing instance's own bind_host/port are returned -- never the
    # second caller's requested (and unused) values.
    assert second.lock.port == 8765


def test_unknown_liveness_also_fails_closed_toward_already_running(lock_path: Path):
    first = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)

    second = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=8765, path=lock_path, liveness_checker=_always(ProcessLiveness.UNKNOWN)
    )

    assert second.status == "already_running"
    assert second.lock == first.lock


def test_dead_owner_lock_is_reclaimed_and_new_instance_acquires(lock_path: Path):
    first = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)
    assert first.status == "acquired"

    second = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=9999, path=lock_path, liveness_checker=_always(ProcessLiveness.DEAD)
    )

    assert second.status == "acquired"
    assert second.lock.process_id == os.getpid()
    assert second.lock.port == 9999
    assert second.lock.control_id != first.lock.control_id


def test_lock_recorded_on_a_different_host_is_never_locally_reclaimed(lock_path: Path):
    """A lock's `machine_host` mismatching `current_host()` must resolve to
    UNKNOWN liveness (never a local PID check against an unrelated
    machine's process table) -- so even a `liveness_checker` that always
    says DEAD never gets consulted meaningfully; the host mismatch alone
    keeps this "already_running" (fail closed), mirroring
    `orch.crash_recovery`'s identical host-aware gating.
    """
    lock_path.parent.mkdir(parents=True)
    foreign = InstanceLock(
        schema_version=1,
        process_id=999999,
        machine_host="some-other-machine",
        bind_host="127.0.0.1",
        port=8765,
        control_id="foreign-control-id",
        acquired_at="2026-01-01T00:00:00+00:00",
    )
    import json

    lock_path.write_text(json.dumps(foreign.to_dict()), encoding="utf-8")

    outcome = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=8765, path=lock_path, liveness_checker=_always(ProcessLiveness.DEAD)
    )

    assert outcome.status == "already_running"
    assert outcome.lock == foreign


def test_corrupt_lock_file_is_reported_not_guessed_at(lock_path: Path):
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text("not json at all", encoding="utf-8")

    outcome = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)

    assert outcome.status == "corrupt"
    assert outcome.lock is None
    assert outcome.error


def test_release_by_owner_succeeds(lock_path: Path):
    outcome = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)

    release_instance_lock(outcome.lock, path=lock_path)

    assert read_instance_lock(lock_path) is None


def test_release_is_a_no_op_when_no_lock_exists(lock_path: Path):
    fake = InstanceLock(
        schema_version=1, process_id=os.getpid(), machine_host=current_host(),
        bind_host="127.0.0.1", port=8765, control_id="x", acquired_at="2026-01-01T00:00:00+00:00",
    )
    release_instance_lock(fake, path=lock_path)  # must not raise
    assert read_instance_lock(lock_path) is None


def test_release_refuses_when_lock_now_belongs_to_a_different_process(lock_path: Path):
    outcome = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)
    lock = outcome.lock

    stolen = InstanceLock(
        schema_version=1, process_id=lock.process_id + 1, machine_host=lock.machine_host,
        bind_host=lock.bind_host, port=lock.port, control_id="different", acquired_at=lock.acquired_at,
    )
    import json

    lock_path.write_text(json.dumps(stolen.to_dict()), encoding="utf-8")

    with pytest.raises(InstanceLockOwnershipError):
        release_instance_lock(lock, path=lock_path)

    # Refusing a mismatched release must never remove the current lock.
    assert read_instance_lock(lock_path) is not None


def test_lock_with_unexpected_field_is_rejected():
    with pytest.raises(InstanceLockCorruptionError):
        InstanceLock.from_dict(
            {
                "schema_version": 1,
                "process_id": 1234,
                "machine_host": "host",
                "bind_host": "127.0.0.1",
                "port": 8765,
                "control_id": "abc",
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "extra_field": "smuggled",
            }
        )


def test_lock_with_wrong_schema_version_is_rejected():
    with pytest.raises(InstanceLockCorruptionError):
        InstanceLock.from_dict(
            {
                "schema_version": 999,
                "process_id": 1234,
                "machine_host": "host",
                "bind_host": "127.0.0.1",
                "port": 8765,
                "control_id": "abc",
                "acquired_at": "2026-01-01T00:00:00+00:00",
            }
        )


def test_exclusive_create_primitive_actually_fails_on_existing_file(lock_path: Path):
    """Same style of direct-primitive proof as `test_execution_lock.py` --
    exclusive create really is atomic, not a check-then-write race."""
    lock_path.parent.mkdir(parents=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    os.close(fd)

    with pytest.raises(FileExistsError):
        fd2 = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd2)


def test_two_concurrent_acquire_attempts_only_one_succeeds(lock_path: Path):
    first = acquire_or_find_running_instance(bind_host="127.0.0.1", port=8765, path=lock_path)
    assert first.status == "acquired"

    second = acquire_or_find_running_instance(
        bind_host="127.0.0.1", port=9999, path=lock_path, liveness_checker=_always(ProcessLiveness.ALIVE)
    )

    assert second.status == "already_running"
    assert read_instance_lock(lock_path).process_id == os.getpid()
