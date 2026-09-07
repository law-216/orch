"""Phase 4B M8 -- `UpdateService`: the ONE place `orch.updater.source`,
`orch.updater.trust_root`, `orch.updater.channels`, `orch.updater.version`,
and `orch.updater.staging` are tied together into "check", "download", and
"current status" operations.

NEVER DOWNLOADS/INSTALLS MERELY BECAUSE AN UPDATE EXISTS: `check_for_update`
only fetches, verifies, and compares -- it never stages anything.
`download_and_stage` only runs when explicitly called (by
`orch.api.routes.updates`'s `POST /updates/download`, itself reachable only
after a human's `confirm: true`). Installing (running the staged installer)
is not this module's job at all -- see `orch.updater.helper`.

RE-VERIFY, NEVER TRUST A PRIOR CALL: `download_and_stage` re-fetches and
re-verifies the manifest from scratch rather than trusting whatever
`check_for_update` last saw (different HTTP requests, possibly different
processes/restarts in between) -- exactly the same "never infer success"
discipline `orch.updater.state`'s module docstring describes. This also
means a manifest that stops verifying/becomes ineligible between check and
download is caught immediately, not assumed still valid.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.errors import OrchError
from orch.updater.channels import UpdateChannel, is_manifest_eligible
from orch.updater.manifest import ManifestValidationError, WINDOWS_X86_64
from orch.updater.preferences import UpdatePreferences, UpdatePreferencesCorruptionError, load_preferences
from orch.updater.source import UpdateSource, UpdateSourceError
from orch.updater.staging import (
    ArtifactVerificationError,
    new_staging_dir,
    revalidate_staged_artifact,
    stage_and_verify_artifact,
)
from orch.updater.state import STATE_SCHEMA_VERSION, UpdateStateRecord, UpdateStatus, idle_state, read_state, save_state
from orch.updater.trust_root import (
    ManifestEnvelopeError,
    ManifestKeyUnknownError,
    ManifestSignatureError,
    verify_signed_manifest,
)
from orch.updater.version import InvalidVersionError, is_strictly_newer

PRODUCT = "orch"

_MANIFEST_ERRORS = (
    UpdateSourceError,
    ManifestEnvelopeError,
    ManifestKeyUnknownError,
    ManifestSignatureError,
    ManifestValidationError,
    InvalidVersionError,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class UpdateNotReadyError(OrchError):
    """`begin_install` was called without a complete, currently-verified
    `READY_TO_INSTALL` state -- see that method. A controlled refusal, not
    a bug -- `orch.api.routes.updates.install_update` maps this to a 409."""


@dataclass(frozen=True)
class UpdateCheckResult:
    """The outcome of a check -- never itself a trigger to download/install."""

    available: bool
    current_version: str
    channel: UpdateChannel
    available_version: str | None
    release_notes_url: str | None
    error: str | None = None


class UpdateService:
    """Constructed fresh per use (e.g. per API request, via a FastAPI
    `Depends`) -- holds no long-lived network/file handles. All actual
    durable state lives in `orch.updater.state`/`orch.updater.preferences`,
    read/written fresh on every call, so this class itself is safely
    reconstructed at any time.
    """

    def __init__(
        self,
        *,
        source: UpdateSource,
        current_version: str,
        platform_key: str = WINDOWS_X86_64,
        preferences_path: Path | str | None = None,
        state_path: Path | str | None = None,
    ) -> None:
        self._source = source
        self._current_version = current_version
        self._platform_key = platform_key
        self._preferences_path = preferences_path
        self._state_path = state_path

    def channel_preference(self) -> UpdateChannel:
        return load_preferences(path=self._preferences_path).channel

    def current_state(self) -> UpdateStateRecord:
        """The current durable state, with any `READY_TO_INSTALL` claim
        re-validated against the actual staged file first -- see module
        docstring "RE-VERIFY, NEVER TRUST A PRIOR CALL" and
        `orch.updater.state`'s "NEVER INFER SUCCESS FROM A FILE'S
        EXISTENCE". A claim that no longer holds is truthfully demoted to
        `FAILED` (and the demotion is persisted) rather than silently
        returned as still valid.
        """
        record = read_state(path=self._state_path)
        if record.status != UpdateStatus.READY_TO_INSTALL:
            return record
        if not (record.staged_path and record.staged_sha256 and record.staged_size is not None):
            return self._demote_to_failed(record, "Staged update record is incomplete.")
        if not revalidate_staged_artifact(
            Path(record.staged_path), expected_sha256=record.staged_sha256, expected_size=record.staged_size
        ):
            return self._demote_to_failed(record, "The staged update artifact could no longer be verified.")
        return record

    def _demote_to_failed(self, record: UpdateStateRecord, reason: str) -> UpdateStateRecord:
        demoted = UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION,
            status=UpdateStatus.FAILED,
            channel=record.channel,
            target_version=record.target_version,
            staged_path=None,
            staged_sha256=None,
            staged_size=None,
            release_notes_url=record.release_notes_url,
            failure_reason=reason,
            updated_at=_utc_now_iso(),
        )
        save_state(demoted, path=self._state_path)
        return demoted

    def _save(self, record: UpdateStateRecord) -> None:
        save_state(record, path=self._state_path)

    def begin_install(self) -> UpdateStateRecord:
        """Transition a complete, freshly-revalidated `READY_TO_INSTALL`
        claim to `INSTALLING` -- the ONLY way that transition happens (see
        `orch.updater.state`'s "only `service.py` ever writes a
        transition"). `orch.api.routes.updates.install_update` calls this
        BEFORE launching `OrchUpdaterHelper.exe`, never constructs an
        `INSTALLING` record itself. Raises `UpdateNotReadyError` if
        `current_state()` is not a complete `READY_TO_INSTALL` -- the
        route maps that to a 409, never launches the helper.
        """
        current = self.current_state()
        if current.status != UpdateStatus.READY_TO_INSTALL:
            raise UpdateNotReadyError("No verified update is staged and ready to install.")
        if not (current.staged_path and current.staged_sha256 and current.staged_size is not None):
            raise UpdateNotReadyError("The staged update record is incomplete.")

        installing = UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.INSTALLING, channel=current.channel,
            target_version=current.target_version, staged_path=current.staged_path, staged_sha256=current.staged_sha256,
            staged_size=current.staged_size, release_notes_url=current.release_notes_url, failure_reason=None,
            updated_at=_utc_now_iso(),
        )
        self._save(installing)
        return installing

    def check_for_update(self) -> UpdateCheckResult:
        """Fetch, verify, and compare -- never stages or installs anything
        (see module docstring)."""
        try:
            preferences: UpdatePreferences = load_preferences(path=self._preferences_path)
        except UpdatePreferencesCorruptionError as exc:
            return UpdateCheckResult(
                available=False, current_version=self._current_version, channel=UpdateChannel.STABLE,
                available_version=None, release_notes_url=None, error=str(exc),
            )

        try:
            raw = self._source.fetch_manifest(
                product=PRODUCT, platform=self._platform_key, channel=preferences.channel.value
            )
            verified = verify_signed_manifest(raw)
        except _MANIFEST_ERRORS as exc:
            self._save(idle_state())
            return UpdateCheckResult(
                available=False, current_version=self._current_version, channel=preferences.channel,
                available_version=None, release_notes_url=None, error=str(exc),
            )

        manifest = verified.manifest
        no_update = UpdateCheckResult(
            available=False, current_version=self._current_version, channel=preferences.channel,
            available_version=None, release_notes_url=None,
        )

        if manifest.product != PRODUCT:
            self._save(idle_state())
            return no_update
        if not is_manifest_eligible(user_channel=preferences.channel, manifest_channel=manifest.channel):
            self._save(idle_state())
            return no_update
        if manifest.artifact_for(self._platform_key) is None:
            self._save(idle_state())
            return no_update

        try:
            newer = is_strictly_newer(manifest.version, than=self._current_version)
        except InvalidVersionError:
            self._save(idle_state())
            return no_update
        if not newer:
            self._save(idle_state())
            return no_update

        self._save(
            UpdateStateRecord(
                schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.UPDATE_AVAILABLE,
                channel=preferences.channel.value, target_version=manifest.version,
                staged_path=None, staged_sha256=None, staged_size=None,
                release_notes_url=manifest.release_notes_url, failure_reason=None,
                updated_at=_utc_now_iso(),
            )
        )
        return UpdateCheckResult(
            available=True, current_version=self._current_version, channel=preferences.channel,
            available_version=manifest.version, release_notes_url=manifest.release_notes_url,
        )

    def download_and_stage(self, *, orch_home: Path | None = None) -> UpdateStateRecord:
        """Re-fetch, re-verify, and (only if still eligible/newer) download
        + verify the artifact into a fresh staging directory. Always
        returns the resulting durable state (`READY_TO_INSTALL` or
        `FAILED`) -- never raises for an ordinary verification/network
        failure (those become `FAILED` with a bounded reason); a
        programming error still propagates normally.
        """
        try:
            preferences = load_preferences(path=self._preferences_path)
        except UpdatePreferencesCorruptionError as exc:
            return self._fail(str(exc))

        self._save(
            UpdateStateRecord(
                schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.DOWNLOADING, channel=preferences.channel.value,
                target_version=None, staged_path=None, staged_sha256=None, staged_size=None,
                release_notes_url=None, failure_reason=None, updated_at=_utc_now_iso(),
            )
        )

        try:
            raw = self._source.fetch_manifest(
                product=PRODUCT, platform=self._platform_key, channel=preferences.channel.value
            )
            verified = verify_signed_manifest(raw)
        except _MANIFEST_ERRORS as exc:
            return self._fail(f"Could not verify the release manifest: {exc}")

        manifest = verified.manifest
        if manifest.product != PRODUCT:
            return self._fail("Manifest product does not match 'orch'.")
        if not is_manifest_eligible(user_channel=preferences.channel, manifest_channel=manifest.channel):
            return self._fail("Manifest channel is not eligible for the current channel preference.")
        artifact = manifest.artifact_for(self._platform_key)
        if artifact is None:
            return self._fail(f"Manifest has no artifact for platform '{self._platform_key}'.")
        try:
            if not is_strictly_newer(manifest.version, than=self._current_version):
                return self._fail("No newer version is available.")
        except InvalidVersionError as exc:
            return self._fail(str(exc))

        self._save(
            UpdateStateRecord(
                schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.VERIFYING, channel=preferences.channel.value,
                target_version=manifest.version, staged_path=None, staged_sha256=None, staged_size=None,
                release_notes_url=manifest.release_notes_url, failure_reason=None, updated_at=_utc_now_iso(),
            )
        )

        staging_dir = new_staging_dir(orch_home=orch_home)
        try:
            staged = stage_and_verify_artifact(artifact, source=self._source, staging_dir=staging_dir)
        except (UpdateSourceError, ArtifactVerificationError) as exc:
            return self._fail(f"Could not verify the downloaded artifact: {exc}")

        ready = UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.READY_TO_INSTALL, channel=preferences.channel.value,
            target_version=manifest.version, staged_path=str(staged.path), staged_sha256=staged.sha256,
            staged_size=staged.size, release_notes_url=manifest.release_notes_url, failure_reason=None,
            updated_at=_utc_now_iso(),
        )
        self._save(ready)
        return ready

    def _fail(self, reason: str) -> UpdateStateRecord:
        record = UpdateStateRecord(
            schema_version=STATE_SCHEMA_VERSION, status=UpdateStatus.FAILED, channel=None, target_version=None,
            staged_path=None, staged_sha256=None, staged_size=None, release_notes_url=None, failure_reason=reason,
            updated_at=_utc_now_iso(),
        )
        self._save(record)
        return record
