"""Phase 4B M8 -- `orch.updater.sign_release`: dev/release tooling only.

Covers: refuses without an externally-supplied key (never generates one),
signs a valid manifest that verifies under `orch.updater.trust_root`, and
-- critically -- is never imported by any runtime/production module in
`src/orch` (the one thing that would let a signing capability leak into a
packaged build).
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from orch.updater.manifest import ManifestValidationError  # noqa: E402
from orch.updater.sign_release import ReleaseSigningError, SIGNING_KEY_PATH_ENV_VAR, build_manifest_dict, main, sign_manifest  # noqa: E402
from orch.updater.trust_root import verify_signed_manifest  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SRC_ROOT = _REPO_ROOT / "src" / "orch"


@pytest.fixture
def pem_key_path(tmp_path: Path) -> tuple[Path, Ed25519PrivateKey, bytes]:
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes_raw()
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "signing-key.pem"
    path.write_bytes(pem)
    return path, private_key, public_bytes


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv(SIGNING_KEY_PATH_ENV_VAR, raising=False)


def test_sign_manifest_refuses_without_key_env_var():
    manifest = build_manifest_dict(
        channel="stable", version="0.2.0", published_at="2026-09-08T00:00:00+00:00",
        minimum_supported_version=None, filename="x.exe", url="https://example.test/x.exe",
        sha256="a" * 64, size=10, release_notes_url=None,
    )
    with pytest.raises(ReleaseSigningError, match=SIGNING_KEY_PATH_ENV_VAR):
        sign_manifest(manifest, key_id="test-key-1")


def test_sign_manifest_refuses_when_key_file_missing(monkeypatch, tmp_path):
    monkeypatch.setenv(SIGNING_KEY_PATH_ENV_VAR, str(tmp_path / "does-not-exist.pem"))
    manifest = build_manifest_dict(
        channel="stable", version="0.2.0", published_at="2026-09-08T00:00:00+00:00",
        minimum_supported_version=None, filename="x.exe", url="https://example.test/x.exe",
        sha256="a" * 64, size=10, release_notes_url=None,
    )
    with pytest.raises(ReleaseSigningError):
        sign_manifest(manifest, key_id="test-key-1")


def test_sign_manifest_refuses_malformed_manifest_before_touching_the_key(monkeypatch, pem_key_path):
    key_path, _priv, _pub = pem_key_path
    monkeypatch.setenv(SIGNING_KEY_PATH_ENV_VAR, str(key_path))
    malformed = {"schema_version": 999, "not": "a real manifest"}
    with pytest.raises(ManifestValidationError):
        sign_manifest(malformed, key_id="test-key-1")


def test_sign_manifest_produces_an_envelope_that_verifies(monkeypatch, pem_key_path):
    key_path, _priv, public_bytes = pem_key_path
    monkeypatch.setenv(SIGNING_KEY_PATH_ENV_VAR, str(key_path))
    manifest = build_manifest_dict(
        channel="beta", version="0.3.0", published_at="2026-09-08T00:00:00+00:00",
        minimum_supported_version="0.1.0", filename="OrchSetup-0.3.0-unsigned.exe",
        url="https://example.test/OrchSetup-0.3.0-unsigned.exe", sha256="b" * 64, size=999, release_notes_url=None,
    )

    envelope = sign_manifest(manifest, key_id="release-key-1")
    raw = json.dumps(envelope).encode("utf-8")

    verified = verify_signed_manifest(raw, trusted_keys={"release-key-1": public_bytes})
    assert verified.manifest.version == "0.3.0"
    assert verified.manifest.channel.value == "beta"


def test_main_cli_end_to_end(monkeypatch, pem_key_path, tmp_path):
    key_path, _priv, public_bytes = pem_key_path
    monkeypatch.setenv(SIGNING_KEY_PATH_ENV_VAR, str(key_path))
    output_path = tmp_path / "manifest.json"

    exit_code = main(
        [
            "--channel", "stable", "--version", "0.2.0", "--published-at", "2026-09-08T00:00:00+00:00",
            "--filename", "OrchSetup-0.2.0-unsigned.exe", "--url", "https://example.test/OrchSetup-0.2.0-unsigned.exe",
            "--sha256", "c" * 64, "--size", "12345", "--key-id", "test-key-1", "--output", str(output_path),
        ]
    )

    assert exit_code == 0
    verified = verify_signed_manifest(output_path.read_bytes(), trusted_keys={"test-key-1": public_bytes})
    assert verified.manifest.version == "0.2.0"


def test_main_cli_fails_cleanly_without_a_key(tmp_path):
    output_path = tmp_path / "manifest.json"
    exit_code = main(
        [
            "--channel", "stable", "--version", "0.2.0", "--published-at", "2026-09-08T00:00:00+00:00",
            "--filename", "x.exe", "--url", "https://example.test/x.exe",
            "--sha256", "a" * 64, "--size", "1", "--key-id", "k", "--output", str(output_path),
        ]
    )
    assert exit_code == 1
    assert not output_path.exists()


def test_never_generates_a_key_even_implicitly(monkeypatch, tmp_path):
    """No code path in this module ever calls Ed25519PrivateKey.generate()
    -- only `.from_private_bytes`/PEM loading of an EXTERNALLY-supplied
    file. Proven by inspecting the module's own source for the literal
    forbidden call, rather than trusting behavior alone.
    """
    source = (_SRC_ROOT / "updater" / "sign_release.py").read_text(encoding="utf-8")
    assert ".generate()" not in source


def test_sign_release_is_never_imported_by_production_orch_modules():
    """The one guarantee that actually matters: no module under
    `src/orch` (other than this file itself) imports `sign_release` --
    proving a packaged Orch.exe/OrchLauncher.exe/OrchUpdaterHelper.exe can
    never accidentally pull in release-signing capability.
    """
    offenders = []
    for path in _SRC_ROOT.rglob("*.py"):
        if path.name == "sign_release.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "sign_release" in node.module:
                offenders.append(str(path))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "sign_release" in alias.name:
                        offenders.append(str(path))
    assert offenders == []
