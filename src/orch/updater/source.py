"""Phase 4B M8 -- where a release manifest/artifact is fetched from.

HOSTING IS UNTRUSTED FOR AUTHENTICITY; TRANSPORT AND VERIFICATION ARE
SEPARATE (this milestone's audit, "Update source interface"): this module
answers ONLY "how do bytes get from a URL into memory/disk" -- it never
decides whether those bytes are genuine. `orch.updater.trust_root`/
`orch.updater.staging` do that, using whatever this module hands them,
regardless of which `UpdateSource` implementation supplied it. A
compromised host can withhold or delay updates; it cannot forge one,
because forging requires the private signing key this module never sees.

HTTPS REQUIRED IN PRODUCTION: `HttpsUpdateSource` refuses (at construction
time, a hard `ValueError`) to be built with a non-`https://` base URL. There
is no runtime flag/env var that weakens this -- a local/test source is a
SEPARATE class that production code never imports, matching "test source
possible only through an injected test seam."

NO PROJECT-SUPPLIED URL: the base feed URL is always passed explicitly by
whatever constructs an `UpdateSource` -- never read from `.orch/`, a
roadmap, or any request body/query parameter reachable from a project.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

from orch.errors import OrchError

# The real, hosted production feed (Phase 4B M9): `law-216/orch-releases`
# (a PUBLIC GitHub repository -- distribution only, never a trust root --
# see UPDATE_SECURITY.md/RELEASE_PROCESS.md) served via
# `raw.githubusercontent.com`. Compiled into the application; there is no
# environment variable, config file, project-controlled path, or request
# parameter that can override it -- see module docstring "NO
# PROJECT-SUPPLIED URL". Tests and the local smoke always construct
# `HttpsUpdateSource` with an explicit test-fixture `https://` URL instead
# of this default.
DEFAULT_UPDATE_FEED_BASE_URL = "https://raw.githubusercontent.com/law-216/orch-releases/main"

_MAX_MANIFEST_BYTES = 256 * 1024
_DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


class UpdateSourceError(OrchError):
    """A manifest/artifact could not be fetched -- network failure, bad
    status, oversized response. Never includes more than a bounded,
    generic message (see `orch.updater`'s privacy guarantee) -- never the
    raw exception text of an underlying library, which could incidentally
    include request internals."""


class UpdateSource(Protocol):
    """What `orch.updater.service`/`orch.updater.staging` need from a
    transport -- deliberately minimal so a test fixture can implement it
    trivially."""

    def fetch_manifest(self, *, product: str, platform: str, channel: str) -> bytes: ...

    def download_artifact(
        self,
        url: str,
        *,
        dest: Path,
        expected_size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class HttpsUpdateSource:
    """The ONLY `UpdateSource` any production code path ever constructs.
    `base_url` must already be `https://` -- checked once, at construction
    (see module docstring "HTTPS REQUIRED IN PRODUCTION").
    """

    base_url: str

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if parsed.scheme != "https":
            raise ValueError(f"HttpsUpdateSource requires an https:// base_url, got {self.base_url!r}.")

    def fetch_manifest(self, *, product: str, platform: str, channel: str) -> bytes:
        url = f"{self.base_url}/{product}/{channel}/{platform}/manifest.json"
        try:
            with urllib.request.urlopen(url, timeout=10.0) as response:  # noqa: S310 -- https:// enforced above
                raw = response.read(_MAX_MANIFEST_BYTES + 1)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise UpdateSourceError(f"Could not fetch the update manifest ({type(exc).__name__}).") from None
        if len(raw) > _MAX_MANIFEST_BYTES:
            raise UpdateSourceError("Update manifest response exceeds the maximum expected size.")
        return raw

    def download_artifact(
        self,
        url: str,
        *,
        dest: Path,
        expected_size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> None:
        parsed = urlsplit(url)
        if parsed.scheme != "https":
            raise UpdateSourceError("Refusing to download an artifact from a non-https:// URL.")
        try:
            with urllib.request.urlopen(url, timeout=30.0) as response:  # noqa: S310 -- https:// enforced above
                with open(dest, "wb") as fh:
                    total = 0
                    while True:
                        chunk = response.read(_DOWNLOAD_CHUNK_SIZE)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > expected_size:
                            raise UpdateSourceError("Downloaded artifact exceeds the manifest's expected size.")
                        fh.write(chunk)
                        if on_progress is not None:
                            on_progress(total)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise UpdateSourceError(f"Could not download the update artifact ({type(exc).__name__}).") from None
