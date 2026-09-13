"""Maps to this milestone's testing list W/X: a fully verified artifact
reaches READY_TO_INSTALL; an unverified/tampered artifact can never reach
INSTALLING via any shortcut. Also exercises anti-rollback/no-update/
channel-ineligibility paths at the service layer (integration of manifest
+ trust_root + channels + version + staging), and the AJ/AK "survives a
simulated update cycle untouched" guarantee at the state-persistence level.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from orch.updater.channels import UpdateChannel  # noqa: E402
from orch.updater.preferences import UpdatePreferences, save_preferences  # noqa: E402
from orch.updater.service import UpdateNotReadyError, UpdateService  # noqa: E402
from orch.updater.state import UpdateStatus  # noqa: E402
from orch.updater.trust_root import TRUSTED_UPDATE_KEYS  # noqa: E402

from tests.updater_test_support import FakeUpdateSource, make_manifest_dict, make_test_keypair, sha256_hex, sign_envelope  # noqa: E402


@pytest.fixture(autouse=True)
def _inject_test_key(monkeypatch):
    """`UpdateService` verifies against the real, production
    `TRUSTED_UPDATE_KEYS` (it never accepts a `trusted_keys` override --
    that would defeat the point of a fixed trust root). Tests therefore
    monkeypatch that module dict directly for the DURATION OF EACH TEST
    ONLY (never mutate it permanently, never let a test key leak into
    another test) -- this fixture's own private key is generated fresh
    per test and yielded to the test body.
    """
    private_key, public_bytes = make_test_keypair()
    monkeypatch.setitem(TRUSTED_UPDATE_KEYS, "test-key-1", public_bytes)
    yield private_key


@pytest.fixture
def paths(tmp_path: Path):
    prefs = tmp_path / "update-preferences.json"
    state = tmp_path / "update-state.json"
    return prefs, state


def _service(source, paths, *, current_version="0.1.0") -> UpdateService:
    prefs, state = paths
    return UpdateService(source=source, current_version=current_version, preferences_path=prefs, state_path=state)


def test_w_fully_verified_artifact_reaches_ready_to_install(_inject_test_key, paths, tmp_path):
    private_key = _inject_test_key
    artifact_bytes = b"the installer bytes" * 500
    manifest = make_manifest_dict(version="0.2.0", sha256=sha256_hex(artifact_bytes), size=len(artifact_bytes))
    raw = sign_envelope(manifest, private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=artifact_bytes)

    service = _service(source, paths)
    check = service.check_for_update()
    assert check.available is True

    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.READY_TO_INSTALL
    assert Path(record.staged_path).read_bytes() == artifact_bytes

    # current_state() independently re-verifies -- still READY_TO_INSTALL.
    assert service.current_state().status == UpdateStatus.READY_TO_INSTALL


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param(lambda m: {**m, "version": "666.0.0"}, id="tampered-version-after-signing"),
    ],
)
def test_x_tampered_manifest_never_reaches_ready_to_install(_inject_test_key, paths, tmp_path, corrupt):
    private_key = _inject_test_key
    manifest = make_manifest_dict(version="0.2.0")
    raw = sign_envelope(manifest, private_key=private_key)
    import json

    envelope = json.loads(raw)
    envelope["manifest"] = corrupt(envelope["manifest"])
    tampered_raw = json.dumps(envelope).encode()

    source = FakeUpdateSource(manifest_bytes=tampered_raw, artifact_bytes=b"whatever")
    service = _service(source, paths)

    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.FAILED


def test_x_wrong_signing_key_never_reaches_ready_to_install(paths, tmp_path):
    """Even without the autouse fixture's key installed, a manifest signed
    by a DIFFERENT, untrusted key must never verify."""
    private_key, _unused_public = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=private_key, key_id="untrusted-key")
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=b"whatever")
    service = _service(source, paths)

    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.FAILED


def test_x_hash_mismatched_artifact_never_reaches_ready_to_install(_inject_test_key, paths, tmp_path):
    private_key = _inject_test_key
    manifest = make_manifest_dict(sha256=sha256_hex(b"expected content"), size=len(b"expected content"))
    raw = sign_envelope(manifest, private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=b"a completely different payload!!")

    service = _service(source, paths)
    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.FAILED


def test_x_begin_install_refuses_without_ready_to_install(paths):
    service = _service(FakeUpdateSource(), paths)
    with pytest.raises(UpdateNotReadyError):
        service.begin_install()


def test_x_begin_install_refuses_after_staged_artifact_is_tampered(_inject_test_key, paths, tmp_path):
    private_key = _inject_test_key
    artifact_bytes = b"real bytes"
    manifest = make_manifest_dict(sha256=sha256_hex(artifact_bytes), size=len(artifact_bytes))
    raw = sign_envelope(manifest, private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=artifact_bytes)
    service = _service(source, paths)
    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.READY_TO_INSTALL

    Path(record.staged_path).write_bytes(b"tampered after staging")

    with pytest.raises(UpdateNotReadyError):
        service.begin_install()
    assert service.current_state().status == UpdateStatus.FAILED


def test_anti_rollback_older_version_never_offered(_inject_test_key, paths, tmp_path):
    private_key = _inject_test_key
    raw = sign_envelope(make_manifest_dict(version="0.0.5"), private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw)
    service = _service(source, paths, current_version="0.1.0")

    result = service.check_for_update()
    assert result.available is False


def test_channel_ineligible_manifest_never_offered(_inject_test_key, paths, tmp_path):
    private_key = _inject_test_key
    raw = sign_envelope(make_manifest_dict(version="0.2.0", channel="dev"), private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw)
    prefs_path, _state_path = paths
    save_preferences(UpdatePreferences(schema_version=1, channel=UpdateChannel.STABLE), path=prefs_path)

    service = _service(source, paths, current_version="0.1.0")
    result = service.check_for_update()
    assert result.available is False


def test_installed_0_1_1_accepts_a_correctly_signed_0_1_2_update(_inject_test_key, paths, tmp_path):
    """The real transition this milestone exists to prove end to end: an
    installed 0.1.1 (manual bootstrap) client checking a correctly-signed
    0.1.2 (first pipeline-delivered) manifest reaches READY_TO_INSTALL --
    the same integration `test_w_fully_verified_artifact_reaches_ready_to_install`
    covers generically, pinned here to the actual real-world version pair."""
    private_key = _inject_test_key
    artifact_bytes = b"the 0.1.2 installer bytes" * 500
    manifest = make_manifest_dict(version="0.1.2", sha256=sha256_hex(artifact_bytes), size=len(artifact_bytes))
    raw = sign_envelope(manifest, private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=artifact_bytes)

    service = _service(source, paths, current_version="0.1.1")
    check = service.check_for_update()
    assert check.available is True
    assert check.available_version == "0.1.2"

    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.READY_TO_INSTALL


def test_installed_0_1_2_never_offered_0_1_1_as_an_update(_inject_test_key, paths):
    """Anti-rollback, pinned to the real pair: an install already on 0.1.2
    must never treat a (hypothetically re-served) signed 0.1.1 manifest as
    an available update."""
    private_key = _inject_test_key
    raw = sign_envelope(make_manifest_dict(version="0.1.1"), private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw)

    service = _service(source, paths, current_version="0.1.2")
    result = service.check_for_update()
    assert result.available is False


def test_aj_ak_simulated_update_cycle_never_touches_unrelated_files(_inject_test_key, paths, tmp_path):
    """Simulates a full check->download->stage cycle against a fixture
    'installed tree' containing provider-settings.json/registry-shaped
    files, and asserts they are byte-for-byte untouched -- the updater
    only ever reads/writes its OWN preferences/state/staging files."""
    private_key = _inject_test_key
    artifact_bytes = b"installer payload"
    manifest = make_manifest_dict(sha256=sha256_hex(artifact_bytes), size=len(artifact_bytes))
    raw = sign_envelope(manifest, private_key=private_key)
    source = FakeUpdateSource(manifest_bytes=raw, artifact_bytes=artifact_bytes)

    provider_settings = tmp_path / "provider-settings.json"
    provider_settings.write_text('{"connections": []}', encoding="utf-8")
    registry_file = tmp_path / "projects.json"
    registry_file.write_text('{"projects": []}', encoding="utf-8")
    before_settings = provider_settings.read_bytes()
    before_registry = registry_file.read_bytes()

    service = _service(source, paths)
    service.check_for_update()
    record = service.download_and_stage(orch_home=tmp_path)
    assert record.status == UpdateStatus.READY_TO_INSTALL

    assert provider_settings.read_bytes() == before_settings
    assert registry_file.read_bytes() == before_registry
