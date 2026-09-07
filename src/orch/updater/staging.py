"""Phase 4B M8 -- download staging: where an update artifact lives while
being downloaded/verified, and the ONLY gate before it is ever handed to
the installer invocation.

PATH SAFETY: the manifest's `filename` field is NEVER used to construct a
filesystem path anywhere in this module -- every file here has an
Orch-generated name (`artifact.download` while in progress,
`artifact.verified` only once verification below has fully passed). This
closes "malicious feed supplies an arbitrary local file path" outright:
there is no code path where manifest content ever reaches a `Path`/`open`
call.

NEVER EXECUTED WHILE INCOMPLETE: a file is only ever renamed out of its
`.download` name by `stage_and_verify_artifact`, and only after the FULL
verification chain -- exact size, then exact SHA-256 -- passes against the
SIGNED manifest's own values (never `Content-Length` alone, which is
unauthenticated transport metadata an attacker controls).

STAGING DIRECTORY: always a fresh, uniquely-named subdirectory of
`<ORCH_HOME>/updates/` -- never the install directory, never a project
directory. Nothing here ever deletes anything outside a directory this
module itself created.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from orch.errors import OrchError
from orch.updater.manifest import ArtifactMetadata
from orch.updater.source import UpdateSource
from orch.user_dirs import get_orch_home

_UPDATES_SUBDIR = "updates"
_DOWNLOAD_FILENAME = "artifact.download"
_VERIFIED_FILENAME = "artifact.verified"
_HASH_CHUNK_SIZE = 1024 * 1024


class ArtifactVerificationError(OrchError):
    """A downloaded artifact did not match the signed manifest's expected
    size/SHA-256. The mismatched file is always deleted BEFORE this is
    raised (see `stage_and_verify_artifact`) -- never left on disk."""


def updates_root(*, orch_home: Path | None = None) -> Path:
    return (orch_home if orch_home is not None else get_orch_home()) / _UPDATES_SUBDIR


def new_staging_dir(*, orch_home: Path | None = None) -> Path:
    """A fresh, uniquely-named directory for one download attempt -- never
    reused across attempts, never derived from any manifest content."""
    root = updates_root(orch_home=orch_home)
    root.mkdir(parents=True, exist_ok=True)
    directory = root / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    return directory


@dataclass(frozen=True)
class StagedArtifact:
    path: Path
    sha256: str
    size: int


def _sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def stage_and_verify_artifact(
    artifact: ArtifactMetadata, *, source: UpdateSource, staging_dir: Path
) -> StagedArtifact:
    """Download `artifact.url` into `staging_dir` and verify the result
    EXACTLY matches `artifact.size`/`artifact.sha256` (already-signature-
    verified values) before returning. Raises `ArtifactVerificationError`
    on any mismatch -- see module docstring "NEVER EXECUTED WHILE
    INCOMPLETE".
    """
    download_path = staging_dir / _DOWNLOAD_FILENAME
    try:
        source.download_artifact(artifact.url, dest=download_path, expected_size=artifact.size)
    except Exception:
        _safe_unlink(download_path)
        raise

    try:
        actual_size = download_path.stat().st_size
    except OSError as exc:
        raise ArtifactVerificationError(f"Downloaded artifact could not be read back: {exc}") from None

    if actual_size != artifact.size:
        _safe_unlink(download_path)
        raise ArtifactVerificationError(
            f"Downloaded artifact size {actual_size} does not match the signed manifest's expected size "
            f"{artifact.size}."
        )

    actual_sha256 = _sha256_of_file(download_path)
    if actual_sha256 != artifact.sha256:
        _safe_unlink(download_path)
        raise ArtifactVerificationError("Downloaded artifact's SHA-256 does not match the signed manifest.")

    verified_path = staging_dir / _VERIFIED_FILENAME
    os.replace(download_path, verified_path)
    return StagedArtifact(path=verified_path, sha256=actual_sha256, size=actual_size)


def revalidate_staged_artifact(path: Path, *, expected_sha256: str, expected_size: int) -> bool:
    """Re-derive whether a PREVIOUSLY staged file still matches what was
    verified -- used whenever a persisted claim (`UpdateStateRecord.status
    == READY_TO_INSTALL`, or the updater helper's own independent check)
    needs to be trusted again across a process boundary/restart (see
    `orch.updater.state`'s "NEVER INFER SUCCESS FROM A FILE'S EXISTENCE").

    Never raises: a missing file, an unreadable file, a size mismatch, or a
    hash mismatch all return `False` -- callers always treat `False` as
    "start over," never propagate it as an unexpected error.
    """
    try:
        if path.stat().st_size != expected_size:
            return False
    except OSError:
        return False
    return _sha256_of_file(path) == expected_sha256
