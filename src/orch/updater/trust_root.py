"""Phase 4B M8 -- the runtime trust root: the ONLY public keys Orch will
ever accept a release manifest's signature from.

TRUST ROOT, NOT PKI: `TRUSTED_UPDATE_KEYS` is a small, hard-coded dict of
`key_id -> Ed25519 public key bytes`, baked into the installed binary --
never fetched, never configurable, never derived from anything a project or
website could influence. There is deliberately no certificate chain, no
CRL, no intermediate CA: the task this milestone actually needs solved
("can we tell a genuine Orch release from a forged one") does not require
that machinery, and inventing it would be more attack surface, not less.

KEY ROTATION SEAM: the dict supports MULTIPLE simultaneously-trusted
`key_id`s specifically so a future rotation can ship a new Orch release
trusting both the old and new key for one transition window, then drop the
old id in a later release -- never an architecture where replacing the
trusted key requires already trusting something signed by the new key.

VERIFICATION ORDER (see `verify_signed_manifest`): the signature is checked
over the manifest's raw (still-untrusted) dict FIRST -- an unknown `key_id`
is rejected before any cryptographic work is attempted (there is no key to
verify against); a bad signature is rejected before `ReleaseManifest
.from_dict`'s schema validation ever runs. Schema validation happens LAST,
so a validly-signed-but-malformed manifest (a mistake by whoever signed it,
not an attack) is still refused, but a forged/tampered manifest is refused
at the cryptographic step and never reaches schema validation at all.

Lazily imports `cryptography` (see this package's `pyproject.toml`
`updater` extra) -- never at module import time.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Mapping

from orch.errors import OrchError
from orch.updater.manifest import ReleaseManifest, canonical_bytes

# The production Orch release-signing public key(s) -- see
# UPDATE_SECURITY.md's "Key custody"/"Key rotation" sections. Phase 4B M9
# Step 8 embeds the first real key, `orch-release-2026-01`: the
# corresponding private key has been generated, encrypted, and backed up
# out-of-band (see UPDATE_SECURITY.md's "Key custody" section), and only
# its PUBLIC counterpart is recorded here. This dict is the runtime trust
# root's ONLY source of truth for which keys are trusted -- never fetched,
# never configurable, never derived from project content, an environment
# variable, a config file, or an HTTP response. It supports MULTIPLE
# simultaneously-trusted key_ids (see module docstring "KEY ROTATION
# SEAM"), so a future rotation adds a new entry here rather than replacing
# this one. Production code always reads this module dict; tests always
# pass their own ephemeral `trusted_keys` explicitly to
# `verify_signed_manifest` rather than ever mutating this module-level
# dict, so a test key can never accidentally become "trusted" for a real
# process that imports this module.
TRUSTED_UPDATE_KEYS: dict[str, bytes] = {
    "orch-release-2026-01": bytes.fromhex(
        "5bab6cc451d2feaf6c2ff81314945d4f09db2ab9b17bbcf5f9b5d355ab41af73"
    ),
}

_ENVELOPE_KEYS = frozenset({"key_id", "signature", "manifest"})
_MAX_ENVELOPE_BYTES = 256 * 1024  # a manifest is tiny; this is generous, not a real limit


class ManifestEnvelopeError(OrchError):
    """The outer signed-envelope JSON is not shaped as Orch expects.

    Never guessed around -- raised for anything that is not exactly
    `{"key_id": str, "signature": str, "manifest": object}`, before any
    cryptographic work is attempted.
    """


class ManifestKeyUnknownError(OrchError):
    """The envelope's `key_id` is not in the trusted key registry.

    Fails closed: an attacker minting a new keypair and claiming a
    plausible-looking `key_id` is refused outright -- the registry is
    baked into this installed binary, never fetched or extended at
    runtime.
    """


class ManifestSignatureError(OrchError):
    """The envelope's signature does not verify against its claimed key.

    Covers a tampered manifest, a wrong/mismatched key, and a corrupt
    base64 signature -- all fail exactly the same way (no information is
    leaked about which specific check failed).
    """


@dataclass(frozen=True)
class VerifiedManifest:
    """A `ReleaseManifest` that has ALREADY passed signature verification,
    plus which `key_id` verified it -- the ONLY shape
    `orch.updater.service` is ever allowed to make a decision from. A
    plain, unverified `ReleaseManifest` is never passed across that
    boundary (see that module).
    """

    key_id: str
    manifest: ReleaseManifest


def _parse_envelope_shape(raw: bytes) -> dict[str, object]:
    if len(raw) > _MAX_ENVELOPE_BYTES:
        raise ManifestEnvelopeError(f"Signed manifest envelope exceeds {_MAX_ENVELOPE_BYTES} bytes.")
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestEnvelopeError(f"Signed manifest envelope is not valid JSON: {exc}") from None
    if not isinstance(envelope, dict):
        raise ManifestEnvelopeError(f"Signed manifest envelope must be a JSON object, got {type(envelope).__name__}.")
    unexpected = sorted(set(envelope.keys()) - _ENVELOPE_KEYS)
    if unexpected:
        raise ManifestEnvelopeError(f"Unexpected field(s) in signed manifest envelope: {', '.join(unexpected)}.")
    missing = sorted(_ENVELOPE_KEYS - set(envelope.keys()))
    if missing:
        raise ManifestEnvelopeError(f"Signed manifest envelope is missing field(s): {', '.join(missing)}.")
    if not isinstance(envelope["key_id"], str) or not envelope["key_id"]:
        raise ManifestEnvelopeError("Envelope 'key_id' must be a non-empty string.")
    if not isinstance(envelope["signature"], str) or not envelope["signature"]:
        raise ManifestEnvelopeError("Envelope 'signature' must be a non-empty string.")
    if not isinstance(envelope["manifest"], dict):
        raise ManifestEnvelopeError("Envelope 'manifest' must be a JSON object.")
    return envelope


def verify_signed_manifest(
    raw: bytes, *, trusted_keys: Mapping[str, bytes] | None = None
) -> VerifiedManifest:
    """Verify `raw` (bytes exactly as fetched from an `UpdateSource`) as a
    signed release manifest, per module docstring "VERIFICATION ORDER".

    `trusted_keys` defaults to the real, production `TRUSTED_UPDATE_KEYS`;
    tests always pass their own ephemeral registry explicitly (see module
    docstring) -- never monkeypatch the module-level dict, so a test
    keypair can never leak into a code path that forgot to pass one.

    Raises `ManifestEnvelopeError` / `ManifestKeyUnknownError` /
    `ManifestSignatureError` / `orch.updater.manifest.ManifestValidationError`
    -- never returns a partially-trusted result.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys = trusted_keys if trusted_keys is not None else TRUSTED_UPDATE_KEYS
    envelope = _parse_envelope_shape(raw)

    key_id = envelope["key_id"]
    public_key_bytes = keys.get(key_id)
    if public_key_bytes is None:
        raise ManifestKeyUnknownError(f"Signed manifest envelope references unknown key_id {key_id!r}.")

    try:
        signature = base64.b64decode(envelope["signature"], validate=True)
    except (ValueError, TypeError):
        raise ManifestSignatureError("Envelope 'signature' is not valid base64.") from None

    manifest_bytes = canonical_bytes(envelope["manifest"])
    try:
        public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
        public_key.verify(signature, manifest_bytes)
    except (InvalidSignature, ValueError):
        raise ManifestSignatureError(f"Signed manifest envelope's signature does not verify under key_id {key_id!r}.") from None

    manifest = ReleaseManifest.from_dict(envelope["manifest"])
    return VerifiedManifest(key_id=key_id, manifest=manifest)
