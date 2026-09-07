from __future__ import annotations

import pytest

pytest.importorskip("cryptography")

from orch.updater.manifest import ArtifactMetadata, ManifestValidationError, ReleaseManifest, canonical_bytes  # noqa: E402

from tests.updater_test_support import make_manifest_dict  # noqa: E402


def test_canonical_bytes_is_deterministic_regardless_of_key_order():
    a = {"b": 1, "a": 2}
    b = {"a": 2, "b": 1}
    assert canonical_bytes(a) == canonical_bytes(b)


def test_canonical_bytes_has_no_incidental_whitespace():
    assert canonical_bytes({"a": 1}) == b'{"a":1}'


def test_valid_manifest_round_trips():
    manifest = ReleaseManifest.from_dict(make_manifest_dict())
    assert manifest.version == "0.2.0"
    assert manifest.channel.value == "stable"
    back = manifest.to_dict()
    assert ReleaseManifest.from_dict(back) == manifest


def test_manifest_rejects_unexpected_field():
    data = make_manifest_dict()
    data["smuggled"] = "evil"
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_manifest_rejects_missing_field():
    data = make_manifest_dict()
    del data["version"]
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_manifest_rejects_wrong_schema_version():
    data = make_manifest_dict()
    data["schema_version"] = 999
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_manifest_rejects_unknown_channel():
    data = make_manifest_dict(channel="nightly-super-secret")
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_manifest_rejects_empty_artifacts():
    data = make_manifest_dict()
    data["artifacts"] = {}
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_artifact_rejects_bad_sha256_length():
    data = make_manifest_dict(sha256="abc")
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_artifact_rejects_non_hex_sha256():
    data = make_manifest_dict(sha256="z" * 64)
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_artifact_rejects_non_positive_size():
    data = make_manifest_dict()
    data["artifacts"]["windows_x86_64"]["size"] = 0
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_artifact_rejects_unexpected_field():
    data = make_manifest_dict()
    data["artifacts"]["windows_x86_64"]["extra"] = "smuggled"
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict(data)


def test_manifest_artifact_for_missing_platform_is_none():
    manifest = ReleaseManifest.from_dict(make_manifest_dict())
    assert manifest.artifact_for("macos_arm64") is None
    assert manifest.artifact_for("windows_x86_64") is not None


def test_manifest_must_be_a_dict():
    with pytest.raises(ManifestValidationError):
        ReleaseManifest.from_dict("not a dict")


def test_artifact_metadata_must_be_a_dict():
    with pytest.raises(ManifestValidationError):
        ArtifactMetadata.from_dict(["not", "a", "dict"])
