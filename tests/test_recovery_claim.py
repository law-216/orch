from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.recovery_claim import (
    RecoveryClaim,
    RecoveryClaimCorruptionError,
    RecoveryClaimHeldError,
    RecoveryClaimOwnershipError,
    acquire_recovery_claim,
    clear_dead_recovery_claim,
    read_recovery_claim,
    recovery_claim_path,
    release_recovery_claim,
)


@pytest.fixture
def orch_dir(tmp_path: Path) -> Path:
    return tmp_path / "myproject" / ".orch"


def test_acquire_creates_claim_with_expected_metadata(orch_dir: Path):
    claim = acquire_recovery_claim(orch_dir, run_id="run-1", host="somehost")

    assert claim.schema_version == 1
    assert claim.run_id == "run-1"
    assert claim.host == "somehost"
    assert claim.acquired_at
    assert claim.process_id == os.getpid()

    assert read_recovery_claim(orch_dir) == claim


def test_claim_path_is_under_orch_state_locks(orch_dir: Path):
    path = recovery_claim_path(orch_dir)
    assert path == orch_dir / "state" / "locks" / "recovery.json"


def test_second_acquisition_refuses_atomically(orch_dir: Path):
    acquire_recovery_claim(orch_dir, run_id="run-1", host=None)

    with pytest.raises(RecoveryClaimHeldError) as excinfo:
        acquire_recovery_claim(orch_dir, run_id="run-2", host=None)

    assert excinfo.value.claim.run_id == "run-1"
    assert excinfo.value.claim.process_id == os.getpid()


def test_read_claim_returns_none_when_absent(orch_dir: Path):
    assert read_recovery_claim(orch_dir) is None


def test_release_by_owner_succeeds(orch_dir: Path):
    acquire_recovery_claim(orch_dir, run_id="run-1", host=None)
    release_recovery_claim(orch_dir, process_id=os.getpid())
    assert read_recovery_claim(orch_dir) is None


def test_release_is_a_no_op_when_no_claim_exists(orch_dir: Path):
    release_recovery_claim(orch_dir, process_id=os.getpid())  # must not raise
    assert read_recovery_claim(orch_dir) is None


def test_wrong_owner_cannot_release_claim(orch_dir: Path):
    acquire_recovery_claim(orch_dir, run_id="run-1", host=None)

    with pytest.raises(RecoveryClaimOwnershipError):
        release_recovery_claim(orch_dir, process_id=os.getpid() + 1)

    # Refusing a wrong-owner release must never partially remove the claim.
    assert read_recovery_claim(orch_dir) is not None


def test_acquire_after_release_succeeds_for_a_new_attempt(orch_dir: Path):
    acquire_recovery_claim(orch_dir, run_id="run-1", host=None)
    release_recovery_claim(orch_dir, process_id=os.getpid())

    claim = acquire_recovery_claim(orch_dir, run_id="run-2", host=None)
    assert claim.run_id == "run-2"


def test_corrupt_claim_file_is_rejected_not_guessed_at(orch_dir: Path):
    path = recovery_claim_path(orch_dir)
    path.parent.mkdir(parents=True)
    path.write_text("not json at all", encoding="utf-8")

    with pytest.raises(RecoveryClaimCorruptionError):
        read_recovery_claim(orch_dir)


def test_corrupt_claim_file_blocks_acquisition_rather_than_being_overwritten(orch_dir: Path):
    path = recovery_claim_path(orch_dir)
    path.parent.mkdir(parents=True)
    path.write_text("not json at all", encoding="utf-8")

    with pytest.raises(RecoveryClaimCorruptionError):
        acquire_recovery_claim(orch_dir, run_id="run-1", host=None)


def test_claim_with_unexpected_field_is_rejected():
    with pytest.raises(RecoveryClaimCorruptionError):
        RecoveryClaim.from_dict(
            {
                "schema_version": 1,
                "run_id": "run-1",
                "acquired_at": "2026-01-01T00:00:00+00:00",
                "process_id": 1234,
                "host": None,
                "extra_field": "smuggled",
            }
        )


def test_exclusive_create_primitive_actually_fails_on_existing_file(orch_dir: Path):
    path = recovery_claim_path(orch_dir)
    path.parent.mkdir(parents=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    os.close(fd)

    with pytest.raises(FileExistsError):
        fd2 = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd2)


# ---------------------------------------------------------------------------
# Dead-owner reclaim (the primitive only; liveness DECISIONS live in
# orch.crash_recovery -- this module never decides staleness itself)
# ---------------------------------------------------------------------------


def test_clear_dead_recovery_claim_removes_a_matching_claim(orch_dir: Path):
    claim = acquire_recovery_claim(orch_dir, run_id="run-1", host=None)

    clear_dead_recovery_claim(orch_dir, claim)

    assert read_recovery_claim(orch_dir) is None


def test_clear_dead_recovery_claim_refuses_if_claim_changed_since_inspection(orch_dir: Path):
    claim = acquire_recovery_claim(orch_dir, run_id="run-1", host=None)
    release_recovery_claim(orch_dir, process_id=os.getpid())
    replaced = acquire_recovery_claim(orch_dir, run_id="run-2", host=None)

    with pytest.raises(RecoveryClaimOwnershipError):
        clear_dead_recovery_claim(orch_dir, claim)  # stale reference to the FIRST claim

    # The second (legitimate, current) claim must survive untouched.
    assert read_recovery_claim(orch_dir) == replaced


def test_clear_dead_recovery_claim_is_a_no_op_when_already_absent(orch_dir: Path):
    claim = acquire_recovery_claim(orch_dir, run_id="run-1", host=None)
    release_recovery_claim(orch_dir, process_id=os.getpid())

    clear_dead_recovery_claim(orch_dir, claim)  # must not raise -- already the desired end state

    assert read_recovery_claim(orch_dir) is None
