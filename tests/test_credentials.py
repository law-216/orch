"""Tests for `orch.credentials`.

Every test here uses `InMemoryCredentialStore` or a FAKE `keyring` module
injected into `sys.modules` -- the real OS credential vault (Windows
Credential Manager / macOS Keychain / Linux Secret Service) is NEVER
touched by the default `pytest` run. A separate, explicitly opt-in real-
backend smoke test lives at the bottom of this file, gated behind both
`pytest.importorskip("keyring")` and an `ORCH_TEST_REAL_KEYRING=1`
environment variable, with guaranteed cleanup.

All fake secrets use the unmistakable literal `orch-test-secret-DO-NOT-USE-12345`.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import types

import pytest

from orch.credentials import (
    CREDENTIAL_SERVICE_NAME,
    CredentialStatus,
    CredentialStore,
    InMemoryCredentialStore,
    KeyringCredentialStore,
    SecretValue,
    create_default_credential_store,
)
from orch.errors import (
    CredentialClearError,
    CredentialError,
    CredentialReadError,
    CredentialStoreUnavailableError,
    CredentialWriteError,
)

FAKE_SECRET = "orch-test-secret-DO-NOT-USE-12345"
FAKE_SECRET_2 = "orch-test-secret-DO-NOT-USE-67890"


# ---------------------------------------------------------------------------
# A/B. SecretValue never reveals the raw secret through repr()/str().
# ---------------------------------------------------------------------------


def test_secret_value_repr_never_reveals_secret():
    secret = SecretValue(FAKE_SECRET)
    assert repr(secret) == "<redacted>"
    assert FAKE_SECRET not in repr(secret)


def test_secret_value_str_never_reveals_secret():
    secret = SecretValue(FAKE_SECRET)
    assert str(secret) == "<redacted>"
    assert FAKE_SECRET not in str(secret)


def test_secret_value_fstring_never_reveals_secret():
    secret = SecretValue(FAKE_SECRET)
    assert FAKE_SECRET not in f"{secret}"
    assert FAKE_SECRET not in f"secret={secret!r}"


def test_secret_value_reveal_is_the_explicit_extraction_boundary():
    secret = SecretValue(FAKE_SECRET)
    assert secret.reveal() == FAKE_SECRET


def test_secret_value_rejects_empty_string():
    with pytest.raises(ValueError):
        SecretValue("")


def test_secret_value_equality_and_hash_work_without_exposing_repr():
    assert SecretValue(FAKE_SECRET) == SecretValue(FAKE_SECRET)
    assert SecretValue(FAKE_SECRET) != SecretValue(FAKE_SECRET_2)
    assert hash(SecretValue(FAKE_SECRET)) == hash(SecretValue(FAKE_SECRET))


# K. Serialization helpers (dataclasses.asdict) do not serialize raw
# credential material -- SecretValue stays opaque even nested inside a
# dataclass.
def test_secret_value_survives_dataclasses_asdict_unexposed():
    @dataclasses.dataclass(frozen=True)
    class _Wrapper:
        provider_ref: str
        secret: SecretValue

    wrapper = _Wrapper(provider_ref="openai-api-personal", secret=SecretValue(FAKE_SECRET))
    serialized = dataclasses.asdict(wrapper)

    assert FAKE_SECRET not in str(serialized)
    assert FAKE_SECRET not in repr(serialized)
    # The nested SecretValue is preserved AS AN OBJECT (asdict does not
    # decompose a non-dataclass field), and that object's own repr is safe.
    assert isinstance(serialized["secret"], SecretValue)
    assert repr(serialized["secret"]) == "<redacted>"


# ---------------------------------------------------------------------------
# C/D/E/F. InMemoryCredentialStore contract.
# ---------------------------------------------------------------------------


def test_in_memory_store_set_get_round_trip():
    store = InMemoryCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    result = store.get("openai-api-personal")

    assert result is not None
    assert result.reveal() == FAKE_SECRET


def test_in_memory_store_clear_removes_credential():
    store = InMemoryCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    store.clear("openai-api-personal")

    assert store.get("openai-api-personal") is None


def test_in_memory_store_clear_of_absent_credential_is_a_no_op():
    store = InMemoryCredentialStore()
    store.clear("never-configured")  # must not raise


def test_in_memory_store_exists_reflects_storage_state():
    store = InMemoryCredentialStore()
    assert store.exists("openai-api-personal") is False

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    assert store.exists("openai-api-personal") is True

    store.clear("openai-api-personal")
    assert store.exists("openai-api-personal") is False


def test_in_memory_store_status_reports_credential_status_dataclass():
    store = InMemoryCredentialStore()
    assert store.status("openai-api-personal") == CredentialStatus(
        provider_ref="openai-api-personal", configured=False
    )

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    assert store.status("openai-api-personal") == CredentialStatus(
        provider_ref="openai-api-personal", configured=True
    )


def test_in_memory_store_multiple_refs_are_isolated():
    store = InMemoryCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    store.set("anthropic-api-personal", SecretValue(FAKE_SECRET_2))

    assert store.get("openai-api-personal").reveal() == FAKE_SECRET
    assert store.get("anthropic-api-personal").reveal() == FAKE_SECRET_2

    store.clear("openai-api-personal")
    assert store.get("openai-api-personal") is None
    assert store.get("anthropic-api-personal").reveal() == FAKE_SECRET_2


# G. Two connections from the SAME vendor can have separate credentials --
# credential identity is connection-oriented, never vendor-oriented.
def test_two_connections_same_vendor_have_independent_credentials():
    store = InMemoryCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    store.set("openai-api-work", SecretValue(FAKE_SECRET_2))

    assert store.get("openai-api-personal").reveal() == FAKE_SECRET
    assert store.get("openai-api-work").reveal() == FAKE_SECRET_2

    store.clear("openai-api-personal")
    assert store.get("openai-api-personal") is None
    # Clearing one "openai" connection must never affect the other.
    assert store.get("openai-api-work").reveal() == FAKE_SECRET_2


# H. Unknown credential returns the designed not-found behavior (None, not
# an exception).
def test_unknown_credential_returns_none_not_an_exception():
    store = InMemoryCredentialStore()
    assert store.get("never-configured") is None
    assert store.exists("never-configured") is False


def test_provider_ref_validation_rejects_empty_string():
    store = InMemoryCredentialStore()
    with pytest.raises(ValueError):
        store.get("")
    with pytest.raises(ValueError):
        store.set("", SecretValue(FAKE_SECRET))


def test_credential_store_is_abstract():
    with pytest.raises(TypeError):
        CredentialStore()  # type: ignore[abstract]


# ---------------------------------------------------------------------------
# Fake `keyring` module injection -- exercises KeyringCredentialStore's
# real logic (namespace, error mapping) WITHOUT the real package installed
# and WITHOUT touching the real OS vault.
# ---------------------------------------------------------------------------


class _FakeKeyringErrors:
    class KeyringError(Exception):
        pass

    class NoKeyringError(KeyringError, RuntimeError):
        pass

    class KeyringLocked(KeyringError):
        pass

    class PasswordSetError(KeyringError):
        pass

    class PasswordDeleteError(KeyringError):
        pass


def _install_fake_keyring(monkeypatch, *, raise_on_get=None, raise_on_set=None, raise_on_delete=None):
    """Registers a fake `keyring` module in `sys.modules` for the duration
    of one test. Returns the backing storage dict (keyed by (service,
    account)) so a test can inspect exactly what was written, and the
    fake module itself so a test can override behavior further.
    """
    storage: dict[tuple[str, str], str] = {}
    fake = types.ModuleType("keyring")
    fake.errors = _FakeKeyringErrors

    def get_password(service, username):
        if raise_on_get is not None:
            raise raise_on_get
        return storage.get((service, username))

    def set_password(service, username, password):
        if raise_on_set is not None:
            raise raise_on_set
        storage[(service, username)] = password

    def delete_password(service, username):
        if raise_on_delete is not None:
            raise raise_on_delete
        if (service, username) not in storage:
            raise _FakeKeyringErrors.PasswordDeleteError("not found")
        del storage[(service, username)]

    fake.get_password = get_password
    fake.set_password = set_password
    fake.delete_password = delete_password

    monkeypatch.setitem(sys.modules, "keyring", fake)
    monkeypatch.setitem(sys.modules, "keyring.errors", _FakeKeyringErrors)
    return storage, fake


def test_keyring_store_set_get_round_trip(monkeypatch):
    storage, _fake = _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    assert store.get("openai-api-personal").reveal() == FAKE_SECRET


def test_keyring_store_clear_removes_credential(monkeypatch):
    _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    store.clear("openai-api-personal")

    assert store.get("openai-api-personal") is None


def test_keyring_store_clear_of_absent_credential_is_a_no_op(monkeypatch):
    _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()
    store.clear("never-configured")  # must not raise


# N. Credential refs use Orch's namespace deterministically.
def test_keyring_store_uses_fixed_orch_service_namespace(monkeypatch):
    storage, _fake = _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    assert (CREDENTIAL_SERVICE_NAME, "openai-api-personal") in storage
    assert CREDENTIAL_SERVICE_NAME == "Orch AI Provider Credentials"


def test_keyring_store_never_includes_credential_in_service_or_account_name(monkeypatch):
    storage, _fake = _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    for service, account in storage:
        assert FAKE_SECRET not in service
        assert FAKE_SECRET not in account


# G (keyring backend variant). Two same-vendor connections stay independent
# under the real production backend's call shape too.
def test_keyring_store_isolates_two_connections_same_vendor(monkeypatch):
    _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()

    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    store.set("openai-api-work", SecretValue(FAKE_SECRET_2))

    assert store.get("openai-api-personal").reveal() == FAKE_SECRET
    assert store.get("openai-api-work").reveal() == FAKE_SECRET_2


# I. secure-backend-unavailable is distinct from not-found.
def test_keyring_store_unavailable_when_keyring_not_installed(monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)  # forces `import keyring` to raise ImportError
    store = KeyringCredentialStore()

    with pytest.raises(CredentialStoreUnavailableError):
        store.get("openai-api-personal")


def test_keyring_store_unavailable_when_no_backend_configured(monkeypatch):
    _install_fake_keyring(monkeypatch, raise_on_get=_FakeKeyringErrors.NoKeyringError("no backend"))
    store = KeyringCredentialStore()

    with pytest.raises(CredentialStoreUnavailableError):
        store.get("openai-api-personal")


def test_keyring_store_unavailable_distinct_from_not_found(monkeypatch):
    _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()

    # Not configured -- None, no exception.
    assert store.get("never-configured") is None

    # Backend unavailable -- a distinct, raised exception.
    monkeypatch.setitem(sys.modules, "keyring", None)
    with pytest.raises(CredentialStoreUnavailableError):
        store.get("never-configured")


# ---------------------------------------------------------------------------
# Correction 1: raw backend exception text must never be surfaced.
# ---------------------------------------------------------------------------


def test_read_failure_never_includes_raw_backend_exception_text(monkeypatch):
    backend_exc = _FakeKeyringErrors.KeyringError(f"backend said: {FAKE_SECRET}")
    _install_fake_keyring(monkeypatch, raise_on_get=backend_exc)
    store = KeyringCredentialStore()

    with pytest.raises(CredentialReadError) as exc_info:
        store.get("openai-api-personal")

    assert FAKE_SECRET not in str(exc_info.value)
    assert FAKE_SECRET not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_write_failure_never_includes_raw_backend_exception_text(monkeypatch):
    backend_exc = _FakeKeyringErrors.PasswordSetError(f"failed for secret {FAKE_SECRET}")
    _install_fake_keyring(monkeypatch, raise_on_set=backend_exc)
    store = KeyringCredentialStore()

    with pytest.raises(CredentialWriteError) as exc_info:
        store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    assert FAKE_SECRET not in str(exc_info.value)
    assert FAKE_SECRET not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True


def test_clear_failure_never_includes_raw_backend_exception_text(monkeypatch):
    _install_fake_keyring(monkeypatch)
    store = KeyringCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    backend_exc = _FakeKeyringErrors.PasswordDeleteError(f"could not delete secret {FAKE_SECRET}")

    def raising_delete(service, username):
        raise backend_exc

    keyring_module = sys.modules["keyring"]
    monkeypatch.setattr(keyring_module, "delete_password", raising_delete)

    with pytest.raises(CredentialClearError) as exc_info:
        store.clear("openai-api-personal")

    assert FAKE_SECRET not in str(exc_info.value)
    assert FAKE_SECRET not in repr(exc_info.value)
    assert exc_info.value.__cause__ is None


# J. Storage failures never include the raw credential (the VALUE being
# written, not just the backend's own message) in exception text.
def test_write_failure_never_includes_the_credential_being_written(monkeypatch):
    _install_fake_keyring(monkeypatch, raise_on_set=_FakeKeyringErrors.PasswordSetError("generic failure"))
    store = KeyringCredentialStore()

    with pytest.raises(CredentialWriteError) as exc_info:
        store.set("openai-api-personal", SecretValue(FAKE_SECRET))

    assert FAKE_SECRET not in str(exc_info.value)


def test_all_credential_errors_share_the_common_base_class():
    assert issubclass(CredentialStoreUnavailableError, CredentialError)
    assert issubclass(CredentialWriteError, CredentialError)
    assert issubclass(CredentialReadError, CredentialError)
    assert issubclass(CredentialClearError, CredentialError)


# ---------------------------------------------------------------------------
# create_default_credential_store()
# ---------------------------------------------------------------------------


def test_create_default_credential_store_returns_keyring_backed_store():
    store = create_default_credential_store()
    assert isinstance(store, KeyringCredentialStore)


def test_create_default_credential_store_construction_never_requires_keyring_installed(monkeypatch):
    """Constructing the default store must not itself require `keyring` --
    only a real operation does (see module docstring "lazily, on first
    real operation").
    """
    monkeypatch.setitem(sys.modules, "keyring", None)
    store = create_default_credential_store()  # must not raise
    assert isinstance(store, CredentialStore)


# ---------------------------------------------------------------------------
# M. Logs/diagnostics do not expose a supplied test secret -- simulates a
# realistic call site that would try to log/print a raised credential error.
# ---------------------------------------------------------------------------


def test_credential_error_safe_to_print_or_log_directly(monkeypatch):
    _install_fake_keyring(monkeypatch, raise_on_set=_FakeKeyringErrors.PasswordSetError(FAKE_SECRET))
    store = KeyringCredentialStore()

    try:
        store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    except CredentialWriteError as exc:
        # Mirrors a real call site's `print(f"...: {exc}")`/logger.error(str(exc))-style usage.
        rendered = f"Orch could not save this credential: {exc}"
    else:
        pytest.fail("expected CredentialWriteError")

    assert FAKE_SECRET not in rendered


# ---------------------------------------------------------------------------
# O. No plaintext credential files are created anywhere Orch controls.
# ---------------------------------------------------------------------------


def test_in_memory_store_never_touches_the_filesystem(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = InMemoryCredentialStore()
    store.set("openai-api-personal", SecretValue(FAKE_SECRET))
    store.clear("openai-api-personal")

    written_files = list(tmp_path.rglob("*"))
    assert written_files == []


def test_credentials_module_never_imports_filesystem_write_helpers():
    """Static guard: this module must never import anything that writes
    plaintext files (YAML/JSON dump helpers, `open(..., "w")` wrappers)
    -- storage is exclusively delegated to the OS credential backend or
    kept in memory.
    """
    import orch.credentials as credentials_module

    source = credentials_module.__file__
    with open(source, encoding="utf-8") as f:
        text = f.read()
    for forbidden in ("yaml.dump", "json.dump", "open(", ".write_text(", ".write_bytes("):
        assert forbidden not in text


# ---------------------------------------------------------------------------
# P. LOCAL_SUBSCRIPTION_CLI providers never import the credential store --
# static guard proving zero coupling was introduced.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module_name",
    ["orch.providers.claude", "orch.providers.codex", "orch.providers.codex_account", "orch.providers.openai_manager"],
)
def test_local_subscription_cli_providers_never_import_credentials(module_name):
    import importlib

    module = importlib.import_module(module_name)
    with open(module.__file__, encoding="utf-8") as f:
        text = f.read()
    assert "orch.credentials" not in text
    assert "SecretValue" not in text
    assert "CredentialStore" not in text


# ---------------------------------------------------------------------------
# Real-backend smoke test -- EXPLICIT opt-in only, guaranteed cleanup.
# Never runs as part of a default `pytest -q`.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("ORCH_TEST_REAL_KEYRING") != "1",
    reason="Real-backend keyring smoke test is opt-in only (set ORCH_TEST_REAL_KEYRING=1).",
)
def test_real_keyring_backend_round_trip_with_guaranteed_cleanup():
    keyring_module = pytest.importorskip("keyring")
    del keyring_module

    # A distinctive, clearly-namespaced service name -- never the
    # production `CREDENTIAL_SERVICE_NAME` -- so this test can NEVER
    # collide with (or be mistaken for) a real Orch credential entry.
    store = KeyringCredentialStore(service_name="Orch-Test-Real-Keyring-Smoke-Test-DoNotPersist")
    provider_ref = "orch-test-smoke-connection"
    try:
        assert store.get(provider_ref) is None
        store.set(provider_ref, SecretValue(FAKE_SECRET))
        assert store.exists(provider_ref) is True
        assert store.get(provider_ref).reveal() == FAKE_SECRET
    finally:
        store.clear(provider_ref)
        assert store.exists(provider_ref) is False
