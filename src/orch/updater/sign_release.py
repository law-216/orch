"""Phase 4B M8 -- release-signing tool. DEV/RELEASE TOOLING ONLY.

NEVER IMPORTED BY ANY RUNTIME/PRODUCTION ORCH CODE PATH -- verified by
`tests/test_sign_release.py`'s import-boundary check. Packaged
`Orch.exe`/`OrchLauncher.exe`/`OrchUpdaterHelper.exe` never need to sign
anything; only a release operator running this module directly does.

PRIVATE KEY HANDLING: this script NEVER generates, defaults, or commits a
signing key. The private key is supplied EXTERNALLY, as a file path in the
`ORCH_RELEASE_SIGNING_KEY_PATH` environment variable -- an operator/CI
secret this repository never contains a copy of. If that variable is
unset, or the file it points at cannot be read/parsed as a private key,
this fails immediately with a clear, non-secret-bearing message -- never a
silently-generated throwaway key masquerading as a real one.

Accepts either a PEM-encoded Ed25519 private key or a raw 32-byte Ed25519
seed file (whichever an operator's key-provisioning process produces is
fine; this never re-derives or transforms key material beyond parsing it).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

from orch.updater.channels import UpdateChannel
from orch.updater.manifest import MANIFEST_SCHEMA_VERSION, ReleaseManifest, canonical_bytes

SIGNING_KEY_PATH_ENV_VAR = "ORCH_RELEASE_SIGNING_KEY_PATH"


class ReleaseSigningError(Exception):
    """A controlled refusal (missing/unreadable key, malformed manifest) --
    never a raw traceback dumped to a release operator's terminal."""


def _load_private_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key_path = os.environ.get(SIGNING_KEY_PATH_ENV_VAR)
    if not key_path:
        raise ReleaseSigningError(
            f"{SIGNING_KEY_PATH_ENV_VAR} is not set. This tool never generates or defaults a signing key -- "
            "point it at an externally-provisioned private key file (see this module's docstring)."
        )
    path = Path(key_path)
    if not path.is_file():
        raise ReleaseSigningError(f"{SIGNING_KEY_PATH_ENV_VAR} points at a file that does not exist: '{path}'.")

    raw = path.read_bytes()
    try:
        key = serialization.load_pem_private_key(raw, password=None)
    except ValueError:
        if len(raw) == 32:
            return Ed25519PrivateKey.from_private_bytes(raw)
        raise ReleaseSigningError(
            "Signing key file is neither a valid PEM-encoded private key nor a raw 32-byte Ed25519 seed."
        ) from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ReleaseSigningError("Signing key file is a valid private key, but not Ed25519.")
    return key


def build_manifest_dict(
    *,
    channel: str,
    version: str,
    published_at: str,
    minimum_supported_version: str | None,
    filename: str,
    url: str,
    sha256: str,
    size: int,
    release_notes_url: str | None,
    platform_key: str = "windows_x86_64",
) -> dict:
    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "product": "orch",
        "channel": channel,
        "version": version,
        "published_at": published_at,
        "minimum_supported_version": minimum_supported_version,
        "artifacts": {platform_key: {"filename": filename, "url": url, "sha256": sha256, "size": size}},
        "release_notes_url": release_notes_url,
    }


def sign_manifest(manifest: dict, *, key_id: str) -> dict:
    """Validate `manifest` against the real, closed schema FIRST (never
    sign something malformed), then sign its canonical bytes. Returns the
    envelope dict ready for `json.dumps`. Raises `orch.updater.manifest
    .ManifestValidationError` for a malformed manifest, `ReleaseSigningError`
    for a key problem.
    """
    ReleaseManifest.from_dict(manifest)
    private_key = _load_private_key()
    signature = private_key.sign(canonical_bytes(manifest))
    return {"key_id": key_id, "signature": base64.b64encode(signature).decode("ascii"), "manifest": manifest}


def _build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orch-sign-release", description=__doc__)
    parser.add_argument("--channel", required=True, choices=[c.value for c in UpdateChannel])
    parser.add_argument("--version", required=True)
    parser.add_argument("--published-at", required=True)
    parser.add_argument("--minimum-supported-version", default=None)
    parser.add_argument("--filename", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--size", required=True, type=int)
    parser.add_argument("--release-notes-url", default=None)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_argument_parser()
    args = parser.parse_args(argv)

    manifest = build_manifest_dict(
        channel=args.channel, version=args.version, published_at=args.published_at,
        minimum_supported_version=args.minimum_supported_version, filename=args.filename, url=args.url,
        sha256=args.sha256, size=args.size, release_notes_url=args.release_notes_url,
    )
    try:
        envelope = sign_manifest(manifest, key_id=args.key_id)
    except ReleaseSigningError as exc:
        print(f"orch-sign-release: {exc}", file=sys.stderr)
        return 1

    args.output.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    print(f"Signed release manifest written to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
