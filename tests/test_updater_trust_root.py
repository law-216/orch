"""Maps to this milestone's testing list A-H: valid signature accepted,
tampered manifest rejected, wrong key rejected, unsigned manifest rejected,
unknown key_id rejected, wrong product/platform/channel rejected.

Every test uses `make_test_keypair()` -- a fresh, in-memory-only Ed25519
keypair -- and passes `trusted_keys=` explicitly to `verify_signed_manifest`
rather than ever touching the real, production `TRUSTED_UPDATE_KEYS`
module dict (see `orch.updater.trust_root`'s own module docstring).
"""

from __future__ import annotations

import base64
import json

import pytest

pytest.importorskip("cryptography")

from orch.updater.manifest import ManifestValidationError, canonical_bytes  # noqa: E402
from orch.updater.trust_root import (  # noqa: E402
    ManifestEnvelopeError,
    ManifestKeyUnknownError,
    ManifestSignatureError,
    verify_signed_manifest,
)

from tests.updater_test_support import make_manifest_dict, make_test_keypair, sign_envelope  # noqa: E402


def test_a_valid_signed_manifest_is_accepted():
    private_key, public_bytes = make_test_keypair()
    manifest = make_manifest_dict()
    raw = sign_envelope(manifest, private_key=private_key)

    verified = verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})

    assert verified.key_id == "test-key-1"
    assert verified.manifest.version == "0.2.0"


def test_b_modified_manifest_is_rejected():
    private_key, public_bytes = make_test_keypair()
    manifest = make_manifest_dict()
    raw = sign_envelope(manifest, private_key=private_key)

    envelope = json.loads(raw)
    envelope["manifest"]["version"] = "99.0.0"  # tamper AFTER signing
    tampered = json.dumps(envelope).encode("utf-8")

    with pytest.raises(ManifestSignatureError):
        verify_signed_manifest(tampered, trusted_keys={"test-key-1": public_bytes})


def test_c_wrong_public_key_is_rejected():
    private_key, _real_public = make_test_keypair()
    _other_private, wrong_public = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=private_key)

    with pytest.raises(ManifestSignatureError):
        verify_signed_manifest(raw, trusted_keys={"test-key-1": wrong_public})


def test_d_unsigned_manifest_is_rejected():
    """A bare manifest dict with no envelope/signature at all."""
    raw = json.dumps(make_manifest_dict()).encode("utf-8")
    with pytest.raises(ManifestEnvelopeError):
        verify_signed_manifest(raw, trusted_keys={})


def test_d_envelope_with_garbage_signature_is_rejected():
    private_key, public_bytes = make_test_keypair()
    manifest = make_manifest_dict()
    envelope = {"key_id": "test-key-1", "signature": "not-valid-base64!!!", "manifest": manifest}
    raw = json.dumps(envelope).encode("utf-8")

    with pytest.raises(ManifestSignatureError):
        verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})


def test_e_unknown_key_id_is_rejected():
    private_key, public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=private_key, key_id="test-key-1")

    with pytest.raises(ManifestKeyUnknownError):
        verify_signed_manifest(raw, trusted_keys={"a-completely-different-key-id": public_bytes})


def test_f_wrong_product_is_rejected_after_verification():
    """The signature itself verifies (product is part of the signed
    payload) -- the manifest is well-formed, just not for 'orch'. This is
    a schema-level VALID manifest; product mismatch is `orch.updater
    .service`'s job to reject, not `trust_root`'s -- confirmed here so the
    boundary is explicit."""
    private_key, public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(product="not-orch"), private_key=private_key)

    verified = verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})
    assert verified.manifest.product == "not-orch"


def test_g_manifest_with_no_artifact_for_requested_platform_still_verifies():
    """Same boundary note as test_f -- platform SELECTION is a service-
    layer concern; `verify_signed_manifest` only proves authenticity."""
    private_key, public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(platform_key="macos_arm64"), private_key=private_key)

    verified = verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})
    assert verified.manifest.artifact_for("windows_x86_64") is None


def test_h_wrong_channel_still_verifies_but_is_a_distinct_manifest():
    private_key, public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(channel="dev"), private_key=private_key)

    verified = verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})
    assert verified.manifest.channel.value == "dev"


def test_envelope_rejects_unexpected_field():
    private_key, public_bytes = make_test_keypair()
    manifest = make_manifest_dict()
    signature = private_key.sign(canonical_bytes(manifest))
    envelope = {
        "key_id": "test-key-1", "signature": base64.b64encode(signature).decode(), "manifest": manifest,
        "smuggled": "evil",
    }
    with pytest.raises(ManifestEnvelopeError):
        verify_signed_manifest(json.dumps(envelope).encode(), trusted_keys={"test-key-1": public_bytes})


def test_signature_verified_before_schema_validation_runs():
    """A validly-signed-but-schema-invalid manifest is rejected as a
    SCHEMA error (proving verification happened first, then schema
    validation ran on already-authenticated bytes) -- never masked as a
    signature error."""
    private_key, public_bytes = make_test_keypair()
    manifest = make_manifest_dict()
    manifest["schema_version"] = 999  # signed, but schema-invalid
    raw = sign_envelope(manifest, private_key=private_key)

    with pytest.raises(ManifestValidationError):
        verify_signed_manifest(raw, trusted_keys={"test-key-1": public_bytes})


def test_default_trusted_keys_dict_contains_exactly_the_embedded_production_key():
    """As of Phase 4B M9 Step 8, `TRUSTED_UPDATE_KEYS` is no longer empty --
    it embeds exactly the one production key generated and backed up
    out-of-band (see `UPDATE_SECURITY.md`). Strict equality (not just
    membership) also pins that no OTHER key has been added -- the registry
    must contain precisely what was authorized, nothing more."""
    from orch.updater.trust_root import TRUSTED_UPDATE_KEYS

    assert TRUSTED_UPDATE_KEYS == {
        "orch-release-2026-01": bytes.fromhex(
            "5bab6cc451d2feaf6c2ff81314945d4f09db2ab9b17bbcf5f9b5d355ab41af73"
        )
    }
