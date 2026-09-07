"""Shared fixtures/helpers for `tests/test_updater_*.py` and
`tests/test_api_updates.py` -- NOT a test module itself (no `test_` prefix,
mirrors `tests/api_test_helpers.py`'s identical non-collection trick).

EPHEMERAL TEST KEYS ONLY: `make_test_keypair` generates a FRESH Ed25519
keypair in memory every call via `cryptography`'s own key-generation API --
never a fixed/committed test private key, and this helper is never imported
by `orch.updater.sign_release` or any production code path (see this
milestone's plan, "CRYPTO TESTING").
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from orch.updater.manifest import MANIFEST_SCHEMA_VERSION, canonical_bytes  # noqa: E402


def make_test_keypair() -> tuple[Ed25519PrivateKey, bytes]:
    """A fresh, in-memory-only Ed25519 keypair -- `(private_key, public_key_bytes)`."""
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes_raw()
    return private_key, public_bytes


def make_manifest_dict(
    *,
    version: str = "0.2.0",
    channel: str = "stable",
    product: str = "orch",
    sha256: str = "a" * 64,
    size: int = 12345,
    filename: str = "OrchSetup-0.2.0-unsigned.exe",
    url: str = "https://example.test/OrchSetup-0.2.0-unsigned.exe",
    minimum_supported_version: str | None = "0.1.0",
    release_notes_url: str | None = None,
    platform_key: str = "windows_x86_64",
) -> dict:
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "product": product,
        "channel": channel,
        "version": version,
        "published_at": "2026-09-08T00:00:00+00:00",
        "minimum_supported_version": minimum_supported_version,
        "artifacts": {
            platform_key: {"filename": filename, "url": url, "sha256": sha256, "size": size},
        },
        "release_notes_url": release_notes_url,
    }


def sign_envelope(manifest: dict, *, private_key: Ed25519PrivateKey, key_id: str = "test-key-1") -> bytes:
    signature = private_key.sign(canonical_bytes(manifest))
    envelope = {"key_id": key_id, "signature": base64.b64encode(signature).decode("ascii"), "manifest": manifest}
    return json.dumps(envelope).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeUpdateSource:
    """A minimal, in-memory `UpdateSource` for tests -- never HTTPS, never
    reachable from production code (see `orch.updater.source`'s module
    docstring "test source possible only through injected test seam")."""

    def __init__(self, *, manifest_bytes: bytes | None = None, artifact_bytes: bytes = b"") -> None:
        self.manifest_bytes = manifest_bytes
        self.artifact_bytes = artifact_bytes
        self.fetch_calls: list[dict] = []
        self.download_calls: list[str] = []

    def fetch_manifest(self, *, product: str, platform: str, channel: str) -> bytes:
        self.fetch_calls.append({"product": product, "platform": platform, "channel": channel})
        if self.manifest_bytes is None:
            raise RuntimeError("FakeUpdateSource has no manifest_bytes configured")
        return self.manifest_bytes

    def download_artifact(self, url: str, *, dest: Path, expected_size: int, on_progress=None) -> None:
        self.download_calls.append(url)
        Path(dest).write_bytes(self.artifact_bytes)
