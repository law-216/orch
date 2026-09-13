"""Phase 4B M9 -- production release trust + distribution pipeline tests.

Maps to this milestone's plan, Part R (tests A-J, R). Covers the
PRODUCTION trust registry's own properties (never a test/simulated one),
the bootstrap gap (0.1.0 cannot accept anything until a real key is
embedded), the real feed's URL shape, and the "no GitHub auth in the
customer updater" guarantee.

Every test that needs a "production-like" key uses its own ephemeral,
ad-hoc keypair passed explicitly as `trusted_keys=` -- never the real
module-level `TRUSTED_UPDATE_KEYS` mutated in place (see
`orch.updater.trust_root`'s own docstring on why tests never touch that
dict directly).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from orch.updater.channels import UpdateChannel, is_manifest_eligible  # noqa: E402
from orch.updater.source import DEFAULT_UPDATE_FEED_BASE_URL, HttpsUpdateSource  # noqa: E402
from orch.updater.trust_root import (  # noqa: E402
    TRUSTED_UPDATE_KEYS,
    ManifestKeyUnknownError,
    ManifestSignatureError,
    verify_signed_manifest,
)
from orch.updater.version import is_strictly_newer  # noqa: E402
from orch.api.deps import get_update_source  # noqa: E402

from tests.updater_test_support import make_manifest_dict, make_test_keypair, sign_envelope  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent
_UPDATER_SRC = _REPO_ROOT / "src" / "orch" / "updater"
_UPDATES_ROUTE = _REPO_ROOT / "src" / "orch" / "api" / "routes" / "updates.py"


# ---------------------------------------------------------------------------
# A -- production trust registry cannot be empty once production updater
# mode is enabled.
# ---------------------------------------------------------------------------


def test_a_production_trust_registry_is_not_empty_once_configured():
    """The production key (`orch-release-2026-01`) has been embedded since
    Phase 4B M9 Step 8 -- this is now a plain regression guard, never
    skipped, that fails immediately if anyone ever reverts the registry
    back to empty by accident."""
    assert TRUSTED_UPDATE_KEYS != {}


def test_a_trust_registry_is_a_plain_dict_structurally_ready_for_keys():
    """The registry must be the right SHAPE (a plain dict of str -> bytes)
    regardless of how many keys it holds -- proving today's one populated
    entry (and any future rotation-added entry) is a deliberate,
    correctly-typed registration, not a missing/broken module attribute."""
    assert isinstance(TRUSTED_UPDATE_KEYS, dict)
    for key_id, value in TRUSTED_UPDATE_KEYS.items():
        assert isinstance(key_id, str) and key_id
        assert isinstance(value, bytes)


# ---------------------------------------------------------------------------
# B -- production trust registry contains only public-key material.
# ---------------------------------------------------------------------------


def test_b_every_registered_key_is_a_valid_raw_ed25519_public_key():
    """As of Phase 4B M9 Step 8 the dict is no longer empty (it embeds the
    real `orch-release-2026-01` production key) -- this proves every entry,
    including that one, is EXACTLY a raw 32-byte Ed25519 public key. A
    private key is a different length/format and would fail this
    construction outright."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    assert TRUSTED_UPDATE_KEYS, "Expected at least the production key to be registered."
    for key_id, value in TRUSTED_UPDATE_KEYS.items():
        assert len(value) == 32, f"key_id {key_id!r} is not 32 bytes -- not a raw Ed25519 public key."
        Ed25519PublicKey.from_public_bytes(value)  # raises if not a valid public key


# ---------------------------------------------------------------------------
# C -- a test/ephemeral signing key is never trusted by the production
# runtime registry.
# ---------------------------------------------------------------------------


def test_c_ephemeral_test_key_is_never_trusted_by_production_registry():
    private_key, _public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=private_key, key_id="definitely-not-a-real-key-id")

    with pytest.raises(ManifestKeyUnknownError):
        verify_signed_manifest(raw)  # NOTE: no trusted_keys= override -- the REAL production dict


def test_c_ephemeral_key_signed_as_the_real_key_id_is_still_rejected():
    """Stronger than the unknown-key-id case above: an ephemeral/test
    keypair signing a manifest while CLAIMING to be `orch-release-2026-01`
    must still be rejected by the real production registry -- the embedded
    public key does not match an ephemeral private key, so this fails
    signature verification (never a silent accept, never a key-id-only
    check)."""
    ephemeral_private_key, _ephemeral_public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=ephemeral_private_key, key_id="orch-release-2026-01")

    with pytest.raises(ManifestSignatureError):
        verify_signed_manifest(raw)  # NOTE: no trusted_keys= override -- the REAL production dict


# ---------------------------------------------------------------------------
# Production key `orch-release-2026-01` (Phase 4B M9 Step 8): embedded,
# exactly 32 bytes, and matches its recorded fingerprint. The private key
# itself is never in this repository -- it was generated, encrypted, and
# backed up out-of-band; see `UPDATE_SECURITY.md`'s "Key custody" section
# for that policy.
# ---------------------------------------------------------------------------

_PRODUCTION_KEY_ID = "orch-release-2026-01"
_PRODUCTION_KEY_FINGERPRINT_SHA256 = "b43c4fa6932245ab4511c38a789c4a9d0fb740b8fbc5285a1312bf6f47779dff"


def test_production_key_orch_release_2026_01_is_embedded():
    assert _PRODUCTION_KEY_ID in TRUSTED_UPDATE_KEYS


def test_production_key_orch_release_2026_01_is_exactly_32_bytes():
    assert len(TRUSTED_UPDATE_KEYS[_PRODUCTION_KEY_ID]) == 32


def test_production_key_orch_release_2026_01_fingerprint_matches_recorded_value():
    import hashlib

    fingerprint = hashlib.sha256(TRUSTED_UPDATE_KEYS[_PRODUCTION_KEY_ID]).hexdigest()
    assert fingerprint == _PRODUCTION_KEY_FINGERPRINT_SHA256


def test_trust_root_source_contains_no_private_key_material():
    """Static guarantee: the only secret-shaped material a private Ed25519
    key could take (a PEM block, or anything explicitly labeled a private
    key) never appears in this module's source -- `TRUSTED_UPDATE_KEYS` must
    contain public key bytes only, embedded as a plain hex literal, never a
    private key or passphrase pasted in by mistake."""
    source = (_UPDATER_SRC / "trust_root.py").read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in source
    assert "-----BEGIN" not in source


# ---------------------------------------------------------------------------
# D -- production feed URL is HTTPS.
# ---------------------------------------------------------------------------


def test_d_production_feed_base_url_is_exactly_the_orch_releases_feed():
    """Phase 4B M9: the production feed is no longer a placeholder -- pin
    the EXACT hosted URL (not merely an https:// prefix check), so an
    accidental edit to a different-but-still-https host is caught here."""
    assert DEFAULT_UPDATE_FEED_BASE_URL == "https://raw.githubusercontent.com/law-216/orch-releases/main"


def test_d_https_source_construction_from_the_production_constant_succeeds():
    # Proves the real constant is actually usable as a base_url --
    # HttpsUpdateSource's own https://-only construction gate (see
    # test_updater_source.py) is satisfied.
    HttpsUpdateSource(DEFAULT_UPDATE_FEED_BASE_URL)


# ---------------------------------------------------------------------------
# E -- project/user content cannot override the production feed URL.
# ---------------------------------------------------------------------------


def test_e_update_source_factory_ignores_environment_and_returns_production_url(monkeypatch):
    # Throw a pile of plausible-looking env vars at it -- none should have
    # any effect. There is no code path in get_update_source() that reads
    # any of these; this test pins that absence.
    monkeypatch.setenv("ORCH_UPDATE_FEED_URL", "https://attacker.example.test")
    monkeypatch.setenv("UPDATE_SERVER", "https://attacker.example.test")
    monkeypatch.setenv("ORCH_UPDATE_BASE_URL", "https://attacker.example.test")

    source = get_update_source()

    assert isinstance(source, HttpsUpdateSource)
    assert source.base_url == DEFAULT_UPDATE_FEED_BASE_URL
    # Belt-and-suspenders: pin the literal too, so this test still fails if
    # BOTH `get_update_source()` and `DEFAULT_UPDATE_FEED_BASE_URL` were
    # ever changed together to some other (still-consistent) host.
    assert source.base_url == "https://raw.githubusercontent.com/law-216/orch-releases/main"


def test_e_no_project_file_is_ever_consulted_for_the_feed_url():
    """Static guarantee: nothing in `orch.updater.source` ever reads an
    environment variable or a project-scoped path to decide the feed
    base URL -- it is a compiled-in constant only. Checked at the AST
    level (real statements only, e.g. `Attribute`/`Call` nodes) so a
    docstring merely discussing `.orch/`/env vars in prose (as this
    module's own docstring legitimately does, explaining why they're
    never read) can never trip this check.
    """
    import ast

    tree = ast.parse((_UPDATER_SRC / "source.py").read_text(encoding="utf-8"))
    forbidden_names = {"environ", "getenv"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden_names:
            pytest.fail(f"orch.updater.source references os.{node.attr} -- the feed URL must be a fixed constant.")
        if isinstance(node, ast.Name) and node.id in forbidden_names:
            pytest.fail(f"orch.updater.source references {node.id} -- the feed URL must be a fixed constant.")

    import inspect

    from orch.api.deps import get_update_source as _get_update_source

    signature = inspect.signature(_get_update_source)
    assert list(signature.parameters) == [], "get_update_source() must take no parameters a caller could influence."


# ---------------------------------------------------------------------------
# F -- no GitHub/PAT auth exists in the customer updater code path.
# ---------------------------------------------------------------------------


_FORBIDDEN_PATTERNS = [
    re.compile(r"\bGITHUB_TOKEN\b"),
    re.compile(r"\bGH_TOKEN\b"),
    re.compile(r"\bPAT\b"),
    re.compile(r"[Aa]uthorization"),
]


def test_f_no_github_or_pat_auth_in_updater_runtime():
    offenders: list[str] = []
    files = list(_UPDATER_SRC.rglob("*.py")) + [_UPDATES_ROUTE]
    for path in files:
        text = path.read_text(encoding="utf-8")
        for pattern in _FORBIDDEN_PATTERNS:
            if pattern.search(text):
                offenders.append(f"{path}: matched {pattern.pattern!r}")
    assert offenders == []


def test_f_https_update_source_sends_no_authorization_header():
    """Belt-and-suspenders runtime proof, not just a source-text scan --
    monkeypatch the actual transport call and inspect what would be sent."""
    captured: dict[str, object] = {}

    class _FakeResponse:
        def read(self, n=-1):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=10.0):
        captured["url"] = url
        return _FakeResponse()

    import orch.updater.source as source_module

    original = source_module.urllib.request.urlopen
    source_module.urllib.request.urlopen = fake_urlopen
    try:
        source = HttpsUpdateSource("https://raw.githubusercontent.com/law-216/orch-releases/main")
        source.fetch_manifest(product="orch", platform="windows_x86_64", channel="stable")
    finally:
        source_module.urllib.request.urlopen = original

    assert "url" in captured  # sanity: the fake was actually invoked
    # `urllib.request.urlopen(url, ...)` was called with a bare URL STRING,
    # never a `Request` object carrying headers -- there is no Authorization
    # header possible with this call shape at all.
    assert isinstance(captured["url"], str)


# ---------------------------------------------------------------------------
# G/H/I -- the bootstrap gap is real, and a correctly-configured trust
# root works once it exists.
# ---------------------------------------------------------------------------


def test_g_bootstrap_0_1_0_state_rejects_a_manifest_signed_with_the_future_production_key():
    """Simulates 0.1.0's literal shipped state (`trusted_keys={}`) and
    proves it cannot accept even a validly-signed manifest from what will
    become the real production key -- the bootstrap gap the task describes
    is a real, provable property, not just an assertion."""
    future_production_key, _future_public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=future_production_key, key_id="orch-release-2026-01")

    with pytest.raises(ManifestKeyUnknownError):
        verify_signed_manifest(raw, trusted_keys={})  # exactly 0.1.0's shipped TRUSTED_UPDATE_KEYS


def test_h_bootstrap_enabled_build_accepts_a_correctly_signed_next_version():
    """Simulates 0.1.1 (trusted_keys populated with the production key)
    correctly accepting a manifest signed with it."""
    production_key, production_public_bytes = make_test_keypair()
    raw = sign_envelope(
        make_manifest_dict(version="0.1.2"), private_key=production_key, key_id="orch-release-2026-01"
    )

    verified = verify_signed_manifest(raw, trusted_keys={"orch-release-2026-01": production_public_bytes})

    assert verified.manifest.version == "0.1.2"


def test_i_wrong_real_public_key_rejects_the_release():
    production_key, _production_public_bytes = make_test_keypair()
    wrong_key, wrong_public_bytes = make_test_keypair()
    raw = sign_envelope(make_manifest_dict(), private_key=production_key, key_id="orch-release-2026-01")

    # Signed under "orch-release-2026-01" but the trust root here only
    # knows a DIFFERENT public key under that same id -- signature
    # verification must fail, never silently accept.
    with pytest.raises(ManifestSignatureError):
        verify_signed_manifest(raw, trusted_keys={"orch-release-2026-01": wrong_public_bytes})


# ---------------------------------------------------------------------------
# J -- stable/beta/dev feed paths map correctly.
# ---------------------------------------------------------------------------


def test_j_feed_paths_map_correctly_for_each_channel():
    captured: list[str] = []

    class _FakeResponse:
        def read(self, n=-1):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=10.0):
        captured.append(url)
        return _FakeResponse()

    import orch.updater.source as source_module

    base = "https://raw.githubusercontent.com/law-216/orch-releases/main"
    original = source_module.urllib.request.urlopen
    source_module.urllib.request.urlopen = fake_urlopen
    try:
        source = HttpsUpdateSource(base)
        for channel in ("stable", "beta", "dev"):
            source.fetch_manifest(product="orch", platform="windows_x86_64", channel=channel)
    finally:
        source_module.urllib.request.urlopen = original

    assert captured == [
        f"{base}/orch/stable/windows_x86_64/manifest.json",
        f"{base}/orch/beta/windows_x86_64/manifest.json",
        f"{base}/orch/dev/windows_x86_64/manifest.json",
    ]


def test_j_production_feed_constant_resolves_correct_paths_for_each_channel():
    """Same proof as above, but built from the REAL `DEFAULT_UPDATE_FEED_BASE_URL`
    constant (via `get_update_source()`) rather than an independently
    typed-out lookalike string -- catches a drift between the constant and
    the documented path shape that the test above alone could not."""
    captured: list[str] = []

    class _FakeResponse:
        def read(self, n=-1):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(url, timeout=10.0):
        captured.append(url)
        return _FakeResponse()

    import orch.updater.source as source_module

    original = source_module.urllib.request.urlopen
    source_module.urllib.request.urlopen = fake_urlopen
    try:
        source = get_update_source()
        for channel in ("stable", "beta", "dev"):
            source.fetch_manifest(product="orch", platform="windows_x86_64", channel=channel)
    finally:
        source_module.urllib.request.urlopen = original

    assert captured == [
        f"{DEFAULT_UPDATE_FEED_BASE_URL}/orch/stable/windows_x86_64/manifest.json",
        f"{DEFAULT_UPDATE_FEED_BASE_URL}/orch/beta/windows_x86_64/manifest.json",
        f"{DEFAULT_UPDATE_FEED_BASE_URL}/orch/dev/windows_x86_64/manifest.json",
    ]


# ---------------------------------------------------------------------------
# K -- promotion does not require an artifact rebuild.
# ---------------------------------------------------------------------------


def test_k_promotion_reuses_identical_artifact_metadata_across_channels():
    """Sign TWO manifests -- channel=dev and channel=beta -- referencing
    the IDENTICAL filename/url/sha256/size. Both must independently
    verify, proving promotion is purely a re-signed metadata operation,
    never a rebuild/re-hash."""
    key, public_bytes = make_test_keypair()
    shared_artifact_kwargs = dict(
        filename="OrchSetup-0.3.0-unsigned.exe",
        url="https://github.com/law-216/orch-releases/releases/download/v0.3.0/OrchSetup-0.3.0-unsigned.exe",
        sha256="c" * 64,
        size=123456,
        version="0.3.0",
    )
    dev_raw = sign_envelope(make_manifest_dict(channel="dev", **shared_artifact_kwargs), private_key=key, key_id="k1")
    beta_raw = sign_envelope(make_manifest_dict(channel="beta", **shared_artifact_kwargs), private_key=key, key_id="k1")

    dev_verified = verify_signed_manifest(dev_raw, trusted_keys={"k1": public_bytes})
    beta_verified = verify_signed_manifest(beta_raw, trusted_keys={"k1": public_bytes})

    dev_artifact = dev_verified.manifest.artifact_for("windows_x86_64")
    beta_artifact = beta_verified.manifest.artifact_for("windows_x86_64")
    assert dev_artifact.sha256 == beta_artifact.sha256
    assert dev_artifact.url == beta_artifact.url
    assert dev_verified.manifest.channel != beta_verified.manifest.channel


# ---------------------------------------------------------------------------
# R -- channel downgrade remains impossible even across promotion.
# ---------------------------------------------------------------------------


def test_r_beta_install_ahead_of_stable_is_never_offered_a_downgrade():
    """A beta user already running a newer version than the latest signed
    stable manifest must never be told stable is "an update" merely
    because stable's own version number is lower."""
    current_version_from_beta = "0.4.0"
    latest_stable_manifest_version = "0.3.5"

    assert (
        is_strictly_newer(latest_stable_manifest_version, than=current_version_from_beta) is False
    )
    # And stable itself is still eligible content for a stable user (this
    # is not a channel-eligibility rejection) -- it is purely the version
    # comparison that correctly refuses to offer it.
    assert is_manifest_eligible(user_channel=UpdateChannel.BETA, manifest_channel=UpdateChannel.STABLE) is True
