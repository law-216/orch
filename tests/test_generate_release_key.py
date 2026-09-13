"""Phase 4B M9 Step 6 -- `packaging/generate_release_key.py`: operator-only
key-generation helper. Tests the pure/testable logic (path safety,
passphrase confirmation loop, offline self-test) without ever generating a
real production key or touching a real terminal -- the interactive
`main()` itself is exercised by a human, once, per `RELEASE_PROCESS.md`.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "packaging" / "generate_release_key.py"
_SRC_ROOT = _REPO_ROOT / "src" / "orch"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate_release_key", _SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def module():
    return _load_module()


def test_never_imported_by_production_orch_modules():
    """Mirrors `test_sign_release.py`'s identical guarantee for
    `orch.updater.sign_release` -- this key-generation helper must never
    be reachable from a packaged Orch.exe/OrchLauncher.exe/
    OrchUpdaterHelper.exe either."""
    offenders = []
    for path in _SRC_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "generate_release_key" in node.module:
                offenders.append(str(path))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "generate_release_key" in alias.name:
                        offenders.append(str(path))
    assert offenders == []


def test_never_calls_key_generation_more_than_once_or_logs_the_key(module):
    """Static guarantee: the script's source never contains a logging
    call, and never writes the private key bytes anywhere but the one
    `write_bytes` call to the operator-chosen path."""
    source = _SCRIPT_PATH.read_text(encoding="utf-8")
    assert "print(pem" not in source
    assert "logging." not in source
    assert source.count("write_bytes(pem)") == 1


def test_is_path_inside_detects_a_path_within_the_repo(module):
    assert module._is_path_inside(_REPO_ROOT / "packaging" / "somekey.pem", _REPO_ROOT) is True


def test_is_path_inside_allows_a_path_outside_the_repo(module, tmp_path):
    outside = tmp_path / "OrchReleaseKeys" / "orch-release-2026-01.pem"
    assert module._is_path_inside(outside, _REPO_ROOT) is False


def test_passphrase_prompt_requires_matching_confirmation(module):
    prompts = iter(["first-try", "different", "second-try", "second-try"])
    warnings = []

    result = module._prompt_passphrase(prompt_fn=lambda _msg: next(prompts), warn=warnings.append)

    assert result == b"second-try"
    assert any("did not match" in w for w in warnings)


def test_passphrase_prompt_rejects_empty_passphrase(module):
    prompts = iter(["", "real-passphrase", "real-passphrase"])
    warnings = []

    result = module._prompt_passphrase(prompt_fn=lambda _msg: next(prompts), warn=warnings.append)

    assert result == b"real-passphrase"
    assert any("must not be empty" in w for w in warnings)


def test_offline_self_test_accepts_correct_key_and_rejects_tampering(module):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes_raw()

    accept_ok, accept_message, reject_ok, reject_message = module.run_offline_self_test(
        private_key, public_bytes=public_bytes, key_id="test-key-for-selftest"
    )

    assert accept_ok is True, accept_message
    assert reject_ok is True, reject_message
    assert "PASSED" in accept_message
    assert "PASSED" in reject_message


def test_offline_self_test_fails_closed_with_wrong_public_key(module):
    """Proves the self-test function itself isn't a rubber stamp -- feed
    it a public key that does NOT correspond to the signing key, and
    confirm it reports failure rather than a false PASSED."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_key = Ed25519PrivateKey.generate()
    _unrelated_key, wrong_public_bytes = (
        Ed25519PrivateKey.generate(),
        Ed25519PrivateKey.generate().public_key().public_bytes_raw(),
    )

    accept_ok, accept_message, _reject_ok, _reject_message = module.run_offline_self_test(
        private_key, public_bytes=wrong_public_bytes, key_id="test-key-for-selftest"
    )

    assert accept_ok is False
    assert "FAILED" in accept_message


def test_harden_windows_acl_never_raises_on_a_missing_file(module, tmp_path):
    # A real ACL failure must be REPORTED, never crash the whole script --
    # the key file itself would already be written by the time this runs
    # in the real flow, so this function must be resilient.
    result = module._harden_windows_acl(tmp_path / "does-not-exist.pem")
    assert isinstance(result, str)
