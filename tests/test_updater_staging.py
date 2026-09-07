"""Maps to this milestone's testing list S/T/U/V/AL/AM/AN: streamed size
verification, hash-mismatch rejection, oversized-download rejection,
partial download never renamed/executable, manifest filename cannot
escape the staging directory, update-state atomic write, corrupt state
fails safe.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.updater.manifest import ArtifactMetadata
from orch.updater.source import UpdateSourceError
from orch.updater.staging import (
    ArtifactVerificationError,
    new_staging_dir,
    revalidate_staged_artifact,
    stage_and_verify_artifact,
)
from orch.updater.state import UpdateStateCorruptionError, UpdateStatus, idle_state, read_state, save_state

from tests.updater_test_support import FakeUpdateSource, sha256_hex


def _artifact(*, data: bytes, filename: str = "../../evil.exe") -> ArtifactMetadata:
    """`filename` deliberately contains a path-escape attempt (AL) --
    proving it is NEVER used to construct a filesystem path anywhere in
    `orch.updater.staging`."""
    return ArtifactMetadata(filename=filename, url="https://example.test/x.exe", sha256=sha256_hex(data), size=len(data))


def test_s_streamed_download_verifies_expected_size(tmp_path: Path):
    data = b"real installer bytes" * 100
    staging_dir = new_staging_dir(orch_home=tmp_path)
    source = FakeUpdateSource(artifact_bytes=data)

    staged = stage_and_verify_artifact(_artifact(data=data), source=source, staging_dir=staging_dir)

    assert staged.size == len(data)
    assert staged.path.read_bytes() == data


def test_t_hash_mismatch_is_rejected_and_file_deleted(tmp_path: Path):
    real_data = b"real bytes"
    staging_dir = new_staging_dir(orch_home=tmp_path)
    artifact = _artifact(data=real_data)
    # Source actually serves DIFFERENT bytes than the (already-signed)
    # manifest's sha256 describes -- a tampered-in-transit scenario.
    source = FakeUpdateSource(artifact_bytes=b"tampered bytes, different content")

    with pytest.raises(ArtifactVerificationError):
        stage_and_verify_artifact(artifact, source=source, staging_dir=staging_dir)

    assert list(staging_dir.iterdir()) == []  # nothing left behind


def test_u_oversized_download_is_rejected(tmp_path: Path):
    class OversizedSource:
        def download_artifact(self, url, *, dest, expected_size, on_progress=None):
            Path(dest).write_bytes(b"x" * (expected_size + 1))

    staging_dir = new_staging_dir(orch_home=tmp_path)
    artifact = _artifact(data=b"x" * 10)  # expected_size = 10

    with pytest.raises(ArtifactVerificationError):
        stage_and_verify_artifact(artifact, source=OversizedSource(), staging_dir=staging_dir)

    assert list(staging_dir.iterdir()) == []


def test_v_partial_download_is_never_left_as_the_verified_name(tmp_path: Path):
    class CrashingSource:
        def download_artifact(self, url, *, dest, expected_size, on_progress=None):
            Path(dest).write_bytes(b"only partial data")
            raise UpdateSourceError("connection dropped")

    staging_dir = new_staging_dir(orch_home=tmp_path)
    artifact = _artifact(data=b"the full expected content")

    with pytest.raises(UpdateSourceError):
        stage_and_verify_artifact(artifact, source=CrashingSource(), staging_dir=staging_dir)

    # No "artifact.verified" (or any other) file was left behind to be
    # mistakenly executed.
    assert list(staging_dir.iterdir()) == []


def test_al_manifest_filename_never_used_as_a_filesystem_path(tmp_path: Path):
    """`_artifact()`'s filename is `../../evil.exe` -- if it were EVER used
    to build a path, this download would either escape `staging_dir` or
    raise a path-related OS error. Neither happens: the file always lands
    at the fixed, Orch-generated name inside `staging_dir` itself."""
    data = b"safe content"
    staging_dir = new_staging_dir(orch_home=tmp_path)
    source = FakeUpdateSource(artifact_bytes=data)

    staged = stage_and_verify_artifact(_artifact(data=data, filename="../../evil.exe"), source=source, staging_dir=staging_dir)

    assert staged.path.parent == staging_dir
    assert ".." not in staged.path.name
    assert staged.path.name == "artifact.verified"


def test_revalidate_staged_artifact_true_for_matching_file(tmp_path: Path):
    data = b"some bytes"
    path = tmp_path / "artifact.verified"
    path.write_bytes(data)
    assert revalidate_staged_artifact(path, expected_sha256=sha256_hex(data), expected_size=len(data)) is True


def test_revalidate_staged_artifact_false_for_tampered_file(tmp_path: Path):
    data = b"some bytes"
    path = tmp_path / "artifact.verified"
    path.write_bytes(data)
    path.write_bytes(b"tampered!!")
    assert revalidate_staged_artifact(path, expected_sha256=sha256_hex(data), expected_size=len(data)) is False


def test_revalidate_staged_artifact_false_for_missing_file(tmp_path: Path):
    assert revalidate_staged_artifact(tmp_path / "nope", expected_sha256="a" * 64, expected_size=10) is False


def test_am_state_write_is_atomic_no_tmp_file_left_on_success(tmp_path: Path):
    state_path = tmp_path / "update-state.json"
    save_state(idle_state(), path=state_path)
    leftovers = [p for p in tmp_path.iterdir() if p.name != "update-state.json"]
    assert leftovers == []
    assert read_state(state_path).status == UpdateStatus.IDLE


def test_an_corrupt_state_file_fails_safe_to_idle_never_ready_to_install(tmp_path: Path):
    state_path = tmp_path / "update-state.json"
    state_path.write_text('{"status": "ready_to_install", "totally": "wrong shape"}', encoding="utf-8")

    record = read_state(state_path)

    assert record.status == UpdateStatus.IDLE


def test_an_unparseable_state_file_also_fails_safe_to_idle(tmp_path: Path):
    state_path = tmp_path / "update-state.json"
    state_path.write_text("not json at all {{{", encoding="utf-8")
    assert read_state(state_path).status == UpdateStatus.IDLE


def test_state_os_level_read_failure_raises_corruption_error(tmp_path: Path, monkeypatch):
    state_path = tmp_path / "update-state.json"
    state_path.write_text("{}", encoding="utf-8")

    real_read_text = Path.read_text

    def failing_read_text(self, *args, **kwargs):
        if self == state_path:
            raise OSError("simulated disk failure")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read_text)
    with pytest.raises(UpdateStateCorruptionError):
        read_state(state_path)
