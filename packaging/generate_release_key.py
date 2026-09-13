"""Phase 4B M9 Step 6 -- operator-only helper: generate the production
Ed25519 release-signing keypair.

RUN THIS YOURSELF, DIRECTLY, IN YOUR OWN TERMINAL -- never through an
automated tool/agent session. The passphrase prompt below must go straight
from your keyboard to this process; there is no code path here (or
anywhere else in this repository) that captures, logs, prints, or relays
it. This is precisely why this exists as a standalone, manually-run
script rather than something run on your behalf.

NEVER IMPORTED BY ANY RUNTIME/PRODUCTION ORCH CODE PATH -- mirrors
`orch.updater.sign_release`'s identical guarantee; see
`tests/test_generate_release_key.py`'s import-boundary check.

WHAT THIS DOES, IN ORDER:
  1. Asks for a `key_id` and an output PATH for the encrypted private key
     -- refuses a path inside this repository (checked -- see
     `_is_path_inside`), but YOU are responsible for choosing a location
     outside ORCH_HOME/any project directory/any cloud-sync folder (see
     UPDATE_SECURITY.md's key-custody section).
  2. Prompts TWICE (create + confirm) for a passphrase via `getpass`
     (never echoed to the terminal, never a CLI argument, never logged).
  3. Generates a fresh Ed25519 keypair -- `cryptography`'s own
     `Ed25519PrivateKey.generate()`, never a custom/reduced-entropy
     scheme.
  4. Serializes the PRIVATE key as an ENCRYPTED PEM
     (`BestAvailableEncryption`) and writes it ONLY to the path you gave.
     An unencrypted key is never written to disk, even momentarily.
  5. Immediately, while the key is still in memory, runs an OFFLINE self-
     test (`run_offline_self_test`): signs a harmless local test manifest,
     verifies it with the derived public key, then proves a tampered copy
     is rejected. Nothing here is published anywhere.
  6. On Windows, restricts the private key file's ACL to the current user
     only (`icacls`), removing broader inherited access.
  7. Prints ONLY non-secret material: `key_id`, the public key's hex
     encoding (exactly what would go into `TRUSTED_UPDATE_KEYS`), and its
     SHA-256 fingerprint. NEVER prints the private key or the passphrase.

Never touches `orch.updater.trust_root.TRUSTED_UPDATE_KEYS`, never
publishes anything, never commits anything -- this script only writes the
one file you told it to.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_KEY_ID = "orch-release-2026-01"


def _is_path_inside(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _prompt_passphrase(prompt_fn=getpass.getpass, warn=lambda msg: print(msg, file=sys.stderr)) -> bytes:
    """Interactive create+confirm passphrase prompt. `prompt_fn`/`warn`
    are injectable seams for testing this loop's LOGIC without a real
    terminal -- production always uses the real `getpass.getpass`.
    """
    while True:
        first = prompt_fn("New passphrase for the release-signing key: ")
        if not first:
            warn("Passphrase must not be empty.")
            continue
        second = prompt_fn("Confirm passphrase: ")
        if first != second:
            warn("Passphrases did not match -- try again.\n")
            continue
        return first.encode("utf-8")


def _harden_windows_acl(path: Path) -> str:
    """Restrict the key file to the current user only. Returns a short,
    non-secret description of the result for reporting. Never raises --
    a permissions problem here is reported, not hidden, but the key file
    itself is already written (and already encrypted) by the time this
    runs.
    """
    if sys.platform != "win32":
        return "not on Windows -- no ACL change attempted"
    domain = os.environ.get("USERDOMAIN", "")
    username = os.environ.get("USERNAME", "")
    user = f"{domain}\\{username}" if domain else username
    try:
        subprocess.run(["icacls", str(path), "/inheritance:r"], check=True, capture_output=True, text=True)
        subprocess.run(["icacls", str(path), "/grant:r", f"{user}:F"], check=True, capture_output=True, text=True)
        result = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True)
        return result.stdout.strip()
    except subprocess.CalledProcessError as exc:
        return f"icacls reported an error (key file is still written and encrypted): {exc}"


def run_offline_self_test(private_key, *, public_bytes: bytes, key_id: str) -> tuple[bool, str, bool, str]:
    """Sign a harmless, entirely local test manifest and prove (a) the
    derived public key accepts it and (b) a tampered copy is rejected.
    Never touches the network, never touches `TRUSTED_UPDATE_KEYS`, never
    writes/publishes the result anywhere. Returns
    `(accept_ok, accept_message, reject_ok, reject_message)`.
    """
    sys.path.insert(0, str(_REPO_ROOT / "src"))
    from orch.updater.manifest import canonical_bytes
    from orch.updater.trust_root import ManifestSignatureError, verify_signed_manifest

    test_manifest = {
        "schema_version": 1,
        "product": "orch",
        "channel": "stable",
        "version": "0.0.0-keygen-selftest",
        "published_at": "2026-01-01T00:00:00+00:00",
        "minimum_supported_version": None,
        "artifacts": {
            "windows_x86_64": {
                "filename": "selftest.exe",
                "url": "https://example.test/selftest.exe",
                "sha256": "0" * 64,
                "size": 1,
            }
        },
        "release_notes_url": None,
    }
    signature = private_key.sign(canonical_bytes(test_manifest))
    envelope = {"key_id": key_id, "signature": base64.b64encode(signature).decode("ascii"), "manifest": test_manifest}
    raw_envelope = json.dumps(envelope).encode("utf-8")

    try:
        verify_signed_manifest(raw_envelope, trusted_keys={key_id: public_bytes})
        accept_ok, accept_message = True, "PASSED -- the correct public key accepts the signature."
    except Exception as exc:
        accept_ok, accept_message = False, f"FAILED: {exc}"

    tampered = json.loads(raw_envelope)
    tampered["manifest"]["version"] = "9.9.9-tampered"
    try:
        verify_signed_manifest(json.dumps(tampered).encode("utf-8"), trusted_keys={key_id: public_bytes})
        reject_ok, reject_message = False, "FAILED: a tampered manifest was NOT rejected."
    except ManifestSignatureError:
        reject_ok, reject_message = True, "PASSED -- the tampered manifest was correctly rejected."
    except Exception as exc:
        reject_ok, reject_message = False, f"FAILED (unexpected exception type): {exc}"

    return accept_ok, accept_message, reject_ok, reject_message


def main() -> int:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    print(__doc__)

    key_id = input(f"key_id (press Enter for '{_DEFAULT_KEY_ID}'): ").strip() or _DEFAULT_KEY_ID
    default_path = Path.home() / "OrchReleaseKeys" / f"{key_id}.pem"
    raw_path = input(f"Output path for the ENCRYPTED private key [{default_path}]: ").strip()
    output_path = Path(raw_path) if raw_path else default_path

    if output_path.exists():
        print(f"Refusing to overwrite an existing file: {output_path}", file=sys.stderr)
        return 1
    if _is_path_inside(output_path, _REPO_ROOT):
        print(f"Refusing: '{output_path}' is inside the Orch repository ({_REPO_ROOT}).", file=sys.stderr)
        return 1

    passphrase = _prompt_passphrase()

    private_key = Ed25519PrivateKey.generate()
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(passphrase),
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(pem)
    passphrase = None  # no longer needed -- drop the reference promptly

    acl_report = _harden_windows_acl(output_path)

    public_bytes = private_key.public_key().public_bytes_raw()
    public_hex = public_bytes.hex()
    fingerprint = hashlib.sha256(public_bytes).hexdigest()

    accept_ok, accept_message, reject_ok, reject_message = run_offline_self_test(
        private_key, public_bytes=public_bytes, key_id=key_id
    )

    print("\n" + "=" * 76)
    print("KEY GENERATION COMPLETE")
    print("=" * 76)
    print(f"key_id:                    {key_id}")
    print("algorithm:                 Ed25519")
    print(f"private key path:          {output_path}")
    print("private key encrypted:     yes (PKCS8 PEM, BestAvailableEncryption)")
    print(f"public key (raw hex, 32B): {public_hex}")
    print(f"public key fingerprint:    sha256:{fingerprint}")
    print("\nFor TRUSTED_UPDATE_KEYS -- NOT embedded yet, shown for review only:")
    print(f'    "{key_id}": bytes.fromhex("{public_hex}"),')
    print(f"\nSelf-test (correct key accepts):    {accept_message}")
    print(f"Self-test (tampered data rejected): {reject_message}")
    print(f"\nACL result:\n{acl_report}")
    print("\nNothing has been published. TRUSTED_UPDATE_KEYS was not modified. No version was bumped.")

    return 0 if (accept_ok and reject_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
