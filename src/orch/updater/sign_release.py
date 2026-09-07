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

Accepts either a PEM-encoded Ed25519 private key (optionally password-
protected -- see "PASSPHRASE HANDLING") or a raw 32-byte Ed25519 seed file
(whichever an operator's key-provisioning process produces is fine; this
never re-derives or transforms key material beyond parsing it).

PASSPHRASE HANDLING (Phase 4B M9): a password-protected PEM key is
supported -- `_load_private_key` tries the file unencrypted first, and
only if the underlying library reports it as password-protected does it
ask for one. The passphrase itself is NEVER a CLI argument (would leak via
shell history/process listings): the default is an interactive
`getpass.getpass()` prompt (never echoed to the terminal), with a
CI-only environment variable escape hatch,
`ORCH_RELEASE_SIGNING_KEY_PASSPHRASE` -- document this as a CI secret only,
never a value a developer types into their own shell/history. An
unencrypted key file never triggers either path at all.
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
SIGNING_KEY_PASSPHRASE_ENV_VAR = "ORCH_RELEASE_SIGNING_KEY_PASSPHRASE"


class ReleaseSigningError(Exception):
    """A controlled refusal (missing/unreadable key, malformed manifest) --
    never a raw traceback dumped to a release operator's terminal."""


def _resolve_passphrase() -> bytes | None:
    """The signing key's passphrase -- see module docstring "PASSPHRASE
    HANDLING". Only ever called once PEM parsing has already confirmed the
    key file IS encrypted; an unencrypted key never reaches this function.
    Returns `None` if no passphrase could be obtained (empty prompt input,
    non-interactive terminal) -- callers must treat that as "no passphrase
    available", never retry with a guessed/default value.
    """
    env_passphrase = os.environ.get(SIGNING_KEY_PASSPHRASE_ENV_VAR)
    if env_passphrase:
        return env_passphrase.encode("utf-8")

    if not sys.stdin.isatty():
        # No CI env var AND no real interactive terminal to prompt on --
        # never fall back to a blocking read here (a non-tty stdin that is
        # still open, e.g. under a test harness or a redirected pipe,
        # would otherwise hang indefinitely waiting for input that will
        # never arrive). Fail fast instead -- see `_load_private_key`'s
        # caller, which turns `None` into a clear, immediate error.
        return None

    import getpass

    try:
        typed = getpass.getpass("Signing key passphrase: ")
    except (EOFError, OSError):
        return None
    return typed.encode("utf-8") if typed else None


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
    except TypeError:
        # `cryptography` raises TypeError (not ValueError) specifically
        # for "this PEM is encrypted but no password was given" -- see
        # module docstring "PASSPHRASE HANDLING".
        passphrase = _resolve_passphrase()
        if passphrase is None:
            raise ReleaseSigningError(
                "Signing key file is password-protected but no passphrase was provided "
                f"(set {SIGNING_KEY_PASSPHRASE_ENV_VAR} for CI, or answer the interactive prompt)."
            ) from None
        try:
            key = serialization.load_pem_private_key(raw, password=passphrase)
        except ValueError:
            raise ReleaseSigningError("Signing key file's passphrase is incorrect.") from None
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


def _self_verify(envelope: dict, *, private_key, key_id: str) -> None:
    """Immediately re-verify the envelope just produced, through the EXACT
    same `orch.updater.trust_root.verify_signed_manifest` code path a real
    client uses -- proving this specific signature/canonicalization is
    internally correct BEFORE it is ever written to disk, let alone
    published (Phase 4B M9, closes this milestone's "release tooling
    verifies its own produced signature before publication").

    Verified against the public key derived from `private_key` itself --
    never against the live, installed `TRUSTED_UPDATE_KEYS` module dict.
    This checks "did signing actually work correctly", not "is this
    `key_id` already trusted by currently-installed clients" -- a brand
    new rotation key legitimately is NOT yet trusted anywhere, and that is
    a separate, deliberate operational decision (see this milestone's key-
    rotation procedure), never something this function should refuse.
    """
    from orch.updater.trust_root import verify_signed_manifest

    public_bytes = private_key.public_key().public_bytes_raw()
    raw = json.dumps(envelope).encode("utf-8")
    try:
        verified = verify_signed_manifest(raw, trusted_keys={key_id: public_bytes})
    except Exception as exc:
        raise ReleaseSigningError(f"Self-verification of the freshly-signed manifest failed: {exc}") from exc
    if verified.manifest.to_dict() != envelope["manifest"]:
        raise ReleaseSigningError("Self-verification produced a different manifest than was signed; refusing to publish.")


def sign_manifest(manifest: dict, *, key_id: str) -> dict:
    """Validate `manifest` against the real, closed schema FIRST (never
    sign something malformed), sign its canonical bytes, then immediately
    self-verify the result (`_self_verify`) before ever returning it.
    Raises `orch.updater.manifest.ManifestValidationError` for a malformed
    manifest, `ReleaseSigningError` for a key problem or a self-
    verification failure -- never returns an envelope that hasn't already
    been proven to verify.
    """
    ReleaseManifest.from_dict(manifest)
    private_key = _load_private_key()
    signature = private_key.sign(canonical_bytes(manifest))
    envelope = {"key_id": key_id, "signature": base64.b64encode(signature).decode("ascii"), "manifest": manifest}
    _self_verify(envelope, private_key=private_key, key_id=key_id)
    return envelope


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
