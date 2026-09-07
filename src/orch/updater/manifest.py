"""Phase 4B M8 -- the release manifest: a small, closed-schema, versioned
description of one available Orch release for one product/channel.

CLOSED SCHEMA: `ReleaseManifest.from_dict`/`ArtifactMetadata.from_dict`
reject any unexpected/missing/mistyped field outright -- mirrors
`orch.instance_lock.InstanceLock.from_dict`'s exact discipline. A malicious
or malformed manifest is refused before any of its fields are ever used for
a decision (see `orch.updater.trust_root.verify_signed_manifest`, which
calls `from_dict` only AFTER the signature over the raw bytes has already
verified).

CANONICALIZATION: `canonical_bytes` is what gets signed and what
verification re-derives from a parsed manifest dict -- a deterministic,
well-known recipe (sorted keys, no extra whitespace, ASCII-only), never an
ad hoc "however `json.dumps` happened to format it" byte sequence. This is
what makes signature verification independent of incidental
whitespace/key-order differences between how a manifest was originally
produced and how it happens to be re-parsed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from orch.errors import OrchError
from orch.updater.channels import UpdateChannel

MANIFEST_SCHEMA_VERSION = 1

_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "product",
        "channel",
        "version",
        "published_at",
        "minimum_supported_version",
        "artifacts",
        "release_notes_url",
    }
)
_ARTIFACT_KEYS = frozenset({"filename", "url", "sha256", "size"})

# The only artifact this milestone ships/tests -- see
# `orch.updater.service`'s platform-selection call site. A future
# additional platform (e.g. `macos_arm64`) is a new key in `artifacts`,
# never a change to this schema.
WINDOWS_X86_64 = "windows_x86_64"

_SHA256_HEX_LENGTH = 64


class ManifestValidationError(OrchError):
    """A manifest (or one of its artifacts) is not valid Orch release data.

    Never guessed around -- see module docstring "CLOSED SCHEMA".
    """


def canonical_bytes(payload: dict) -> bytes:
    """The deterministic byte sequence a manifest's signature covers (see
    module docstring "CANONICALIZATION"). `sort_keys=True` makes key order
    irrelevant; `separators=(",", ":")` removes incidental whitespace;
    `ensure_ascii=True` removes any encoding ambiguity for non-ASCII
    content (there is none expected in a manifest, but this makes that an
    invariant rather than an assumption).
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


@dataclass(frozen=True)
class ArtifactMetadata:
    """One platform's downloadable artifact, exactly as signed.

    `filename` is DISPLAY/LOG metadata only -- `orch.updater.staging` never
    derives a filesystem path from it (see that module's "PATH SAFETY").
    """

    filename: str
    url: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, object]:
        return {"filename": self.filename, "url": self.url, "sha256": self.sha256, "size": self.size}

    @staticmethod
    def from_dict(data: object) -> "ArtifactMetadata":
        if not isinstance(data, dict):
            raise ManifestValidationError(f"Artifact metadata must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _ARTIFACT_KEYS)
        if unexpected:
            raise ManifestValidationError(f"Unexpected field(s) in artifact metadata: {', '.join(unexpected)}.")
        missing = sorted(_ARTIFACT_KEYS - set(data.keys()))
        if missing:
            raise ManifestValidationError(f"Artifact metadata is missing field(s): {', '.join(missing)}.")

        filename = data["filename"]
        if not isinstance(filename, str) or not filename:
            raise ManifestValidationError("Artifact 'filename' must be a non-empty string.")
        url = data["url"]
        if not isinstance(url, str) or not url:
            raise ManifestValidationError("Artifact 'url' must be a non-empty string.")
        sha256 = data["sha256"]
        if not isinstance(sha256, str) or len(sha256) != _SHA256_HEX_LENGTH:
            raise ManifestValidationError(f"Artifact 'sha256' must be a {_SHA256_HEX_LENGTH}-character hex string.")
        try:
            int(sha256, 16)
        except ValueError:
            raise ManifestValidationError("Artifact 'sha256' must be valid hexadecimal.") from None
        size = data["size"]
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ManifestValidationError("Artifact 'size' must be a positive integer.")

        return ArtifactMetadata(filename=filename, url=url, sha256=sha256.lower(), size=size)


@dataclass(frozen=True)
class ReleaseManifest:
    """One release, for one product/channel, across every platform it
    ships an artifact for. Exactly as signed -- see module docstring.
    """

    schema_version: int
    product: str
    channel: UpdateChannel
    version: str
    published_at: str
    minimum_supported_version: str | None
    artifacts: dict[str, ArtifactMetadata]
    release_notes_url: str | None

    def artifact_for(self, platform_key: str) -> ArtifactMetadata | None:
        return self.artifacts.get(platform_key)

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "product": self.product,
            "channel": self.channel.value,
            "version": self.version,
            "published_at": self.published_at,
            "minimum_supported_version": self.minimum_supported_version,
            "artifacts": {key: artifact.to_dict() for key, artifact in self.artifacts.items()},
            "release_notes_url": self.release_notes_url,
        }

    @staticmethod
    def from_dict(data: object) -> "ReleaseManifest":
        if not isinstance(data, dict):
            raise ManifestValidationError(f"Manifest must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _MANIFEST_KEYS)
        if unexpected:
            raise ManifestValidationError(f"Unexpected field(s) in manifest: {', '.join(unexpected)}.")
        missing = sorted(_MANIFEST_KEYS - set(data.keys()))
        if missing:
            raise ManifestValidationError(f"Manifest is missing field(s): {', '.join(missing)}.")

        schema_version = data["schema_version"]
        if schema_version != MANIFEST_SCHEMA_VERSION:
            raise ManifestValidationError(
                f"Manifest has schema_version {schema_version!r}, but this Orch version only understands "
                f"schema_version {MANIFEST_SCHEMA_VERSION}."
            )
        product = data["product"]
        if not isinstance(product, str) or not product:
            raise ManifestValidationError("Manifest 'product' must be a non-empty string.")
        channel_raw = data["channel"]
        if not isinstance(channel_raw, str):
            raise ManifestValidationError("Manifest 'channel' must be a string.")
        try:
            channel = UpdateChannel(channel_raw)
        except ValueError:
            raise ManifestValidationError(f"Manifest 'channel' {channel_raw!r} is not a recognized channel.") from None
        version = data["version"]
        if not isinstance(version, str) or not version:
            raise ManifestValidationError("Manifest 'version' must be a non-empty string.")
        published_at = data["published_at"]
        if not isinstance(published_at, str) or not published_at:
            raise ManifestValidationError("Manifest 'published_at' must be a non-empty string.")
        minimum_supported_version = data["minimum_supported_version"]
        if minimum_supported_version is not None and not isinstance(minimum_supported_version, str):
            raise ManifestValidationError("Manifest 'minimum_supported_version' must be a string or null.")
        release_notes_url = data["release_notes_url"]
        if release_notes_url is not None and not isinstance(release_notes_url, str):
            raise ManifestValidationError("Manifest 'release_notes_url' must be a string or null.")

        artifacts_raw = data["artifacts"]
        if not isinstance(artifacts_raw, dict) or not artifacts_raw:
            raise ManifestValidationError("Manifest 'artifacts' must be a non-empty JSON object.")
        artifacts: dict[str, ArtifactMetadata] = {}
        for platform_key, artifact_raw in artifacts_raw.items():
            if not isinstance(platform_key, str) or not platform_key:
                raise ManifestValidationError("Manifest 'artifacts' keys must be non-empty strings.")
            artifacts[platform_key] = ArtifactMetadata.from_dict(artifact_raw)

        return ReleaseManifest(
            schema_version=schema_version,
            product=product,
            channel=channel,
            version=version,
            published_at=published_at,
            minimum_supported_version=minimum_supported_version,
            artifacts=artifacts,
            release_notes_url=release_notes_url,
        )
