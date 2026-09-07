"""Local, OS-native secure credential storage (Phase 4A M4).

This module is the ONE place Orch is allowed to touch a provider API
credential. It exists to prepare for FUTURE `API_KEY`/`BUSINESS`/
`ENTERPRISE` provider connections (see `orch.providers.domain
.ProviderConnectionType`) -- it is not wired into any provider transport,
API route, or GUI flow yet. No code in this milestone reads or writes a
real credential; M5 is what will actually call this.

CORE SECURITY PRINCIPLE: a provider credential belongs on the user's LOCAL
machine, in the OS's own secure credential store, never anywhere Orch
itself durably writes as plain data -- never `.orch/project.yaml`,
`.orch/roadmap.yaml`, `context.md`, `rules.md`, `config/global.yaml`, a
repository file, frontend `localStorage`/`sessionStorage`, a log, a
telemetry event, or Orch's own future cloud/control-plane. Orch's cloud
account/licensing layer (not built yet) will never need a user's OpenAI/
Anthropic credential merely to validate an Orch subscription.

NO INSECURE FALLBACK: if the secure OS credential backend is unavailable
(not installed, not configured, locked), every `CredentialStore` operation
here fails with a clear, controlled `orch.errors.CredentialError` -- it
NEVER silently writes a plaintext file, YAML/JSON blob, `.env` entry,
base64 string, or any other reversible obfuscation instead. See
`CredentialStoreUnavailableError`.

LOCAL_SUBSCRIPTION_CLI CONNECTIONS DO NOT USE THIS MODULE: Claude Code and
Codex CLI authentication remain entirely provider-managed (`claude login`/
`codex login`, their own local session storage) -- see
`orch.providers.claude`/`orch.providers.codex`/`orch.providers.codex_account`,
none of which import anything from here. `CredentialStore` exists
exclusively for connection types with no other auth mechanism.

RAW BACKEND ERROR TEXT IS NEVER SURFACED: every exception raised here
carries a FIXED, non-secret-bearing message (optionally naming a
`provider_ref` connection id, never a credential value) and is raised
`from None`, deliberately suppressing Python's exception-chaining
traceback -- an underlying `keyring`/OS backend exception could in
principle echo back sensitive material (e.g. an OS error message quoting
part of a request), so neither the secret NOR unsanitized backend
exception text may ever reach a caller, log, or persisted diagnostic
through this module.

OPTIONAL DEPENDENCY: the production backend (`KeyringCredentialStore`)
lazily imports the third-party `keyring` package (declared under Orch's
`credentials` optional extra -- see `pyproject.toml` -- NOT installed by
today's `pip install -e ".[dev,ui]"` beta workflow, since no active
provider path needs it yet). `keyring` missing is simply one more form of
"secure backend unavailable" -- `CredentialStoreUnavailableError`, never a
fallback. See `CREDENTIALS.md` for exactly when a future milestone must
add this extra to a real install/packaging bundle.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from orch.errors import (
    CredentialClearError,
    CredentialReadError,
    CredentialStoreUnavailableError,
    CredentialWriteError,
)

# Fixed, deterministic Orch-specific namespace for every credential entry
# this module ever writes -- never derived from, or including, the
# credential itself. Keeps Orch's entries clearly identifiable (and never
# colliding with an unrelated application) in the OS credential manager's
# own UI. `provider_ref` (a provider CONNECTION id, e.g. "openai-api-personal"
# -- see `orch.config.ProviderConnectionConfig.id`) is used directly as the
# per-entry account/key name, so two connections for the SAME vendor never
# share, overwrite, or infer each other's credential -- see module
# docstring "CREDENTIAL IDENTITY".
CREDENTIAL_SERVICE_NAME = "Orch AI Provider Credentials"


class SecretValue:
    """An immutable wrapper around one raw secret string.

    The ONLY way to get the raw value back out is `reveal()` -- a
    deliberately named, grep-able method, never a plain attribute/property
    a casual `f"{secret}"` or `dataclasses.asdict()` could stumble into.
    `__repr__`/`__str__` are both hardcoded to a fixed redacted marker, so
    printing, logging, or an f-string interpolation of a `SecretValue`
    NEVER reveals the secret.

    Deliberately NOT a dataclass: `dataclasses.asdict()` recursively
    unwraps nested dataclass instances into their raw field values,
    bypassing a nested dataclass's own custom `__repr__` entirely. A plain
    class stays opaque to `asdict()` -- an enclosing dataclass's `asdict()`
    call includes this object as-is, and printing/serializing THAT still
    only ever produces the redacted marker below.

    This does not (and cannot, in pure Python) guarantee the secret is
    scrubbed from process memory or protected against a debugger/memory
    dump -- it exists to prevent ACCIDENTAL serialization/logging/display,
    not to defend against an attacker with process memory access.
    """

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("SecretValue requires a non-empty string.")
        self._value = value

    def reveal(self) -> str:
        """The raw secret. Every call site is a deliberate, auditable act."""
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    def __str__(self) -> str:
        return "<redacted>"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SecretValue):
            return NotImplemented
        return self._value == other._value

    def __hash__(self) -> int:
        return hash(self._value)


@dataclass(frozen=True)
class CredentialStatus:
    """Safe-to-display credential metadata -- never the secret itself, and
    never a second copy of it merely to compute a display suffix (see
    module docstring's "CREDENTIAL METADATA" design note: minimal is
    preferred).
    """

    provider_ref: str
    configured: bool


class CredentialStore(ABC):
    """Storage for provider API credentials, keyed by an opaque, stable
    `provider_ref` (a provider connection id -- never the raw credential,
    never a vendor name, never a display name).

    Implementations must never fall back to an insecure storage mechanism
    when their real backend is unavailable -- see module docstring "NO
    INSECURE FALLBACK". `get()` returns `None` for an ordinary "not
    configured yet" condition (never raises for that); every OTHER failure
    (backend unavailable, or a real read/write/clear error) raises a
    distinct `orch.errors.CredentialError` subclass instead.
    """

    @abstractmethod
    def get(self, provider_ref: str) -> SecretValue | None:
        """Return the stored credential for `provider_ref`, or `None` if
        none is configured. Raises `CredentialStoreUnavailableError`/
        `CredentialReadError` for a real failure -- never for "not found".
        """

    @abstractmethod
    def set(self, provider_ref: str, secret: SecretValue) -> None:
        """Store (overwriting any existing) credential for `provider_ref`."""

    @abstractmethod
    def clear(self, provider_ref: str) -> None:
        """Remove the credential for `provider_ref`, if any.

        Idempotent: clearing an already-absent credential is a successful
        no-op, never an error.
        """

    @abstractmethod
    def exists(self, provider_ref: str) -> bool:
        """Whether a credential is currently configured for `provider_ref`."""

    def status(self, provider_ref: str) -> CredentialStatus:
        """Convenience wrapper around `exists()` -- the safe, minimal
        metadata shape a future API/GUI layer can return as-is (see module
        docstring "FRONTEND / API BOUNDARY"). Not itself exposed by any
        route in this milestone.
        """
        return CredentialStatus(provider_ref=provider_ref, configured=self.exists(provider_ref))


def _validate_provider_ref(provider_ref: str) -> None:
    if not isinstance(provider_ref, str) or not provider_ref:
        raise ValueError("provider_ref must be a non-empty string.")


class InMemoryCredentialStore(CredentialStore):
    """A `CredentialStore` backed by a plain in-process dict.

    Never touches the OS credential backend, a file, or the network -- the
    default (and, in every automated test in this codebase, the ONLY)
    implementation exercised by `pytest`. Two `InMemoryCredentialStore`
    instances never share state; state lives only as long as the instance
    does.
    """

    def __init__(self) -> None:
        self._entries: dict[str, SecretValue] = {}

    def get(self, provider_ref: str) -> SecretValue | None:
        _validate_provider_ref(provider_ref)
        return self._entries.get(provider_ref)

    def set(self, provider_ref: str, secret: SecretValue) -> None:
        _validate_provider_ref(provider_ref)
        self._entries[provider_ref] = secret

    def clear(self, provider_ref: str) -> None:
        _validate_provider_ref(provider_ref)
        self._entries.pop(provider_ref, None)

    def exists(self, provider_ref: str) -> bool:
        _validate_provider_ref(provider_ref)
        return provider_ref in self._entries


class KeyringCredentialStore(CredentialStore):
    """Orch's production `CredentialStore`: OS-native secure storage via
    the third-party `keyring` package (Windows Credential Manager / macOS
    Keychain / Linux Secret Service, whichever `keyring` resolves as the
    active backend on this machine).

    `keyring` is imported LAZILY, inside each method -- never at module
    import time -- so importing `orch.credentials` itself never requires
    the optional `credentials` extra to be installed (see module
    docstring "OPTIONAL DEPENDENCY"). Every `keyring`-raised exception is
    caught and re-raised as one of this module's own, FIXED-message
    `orch.errors.CredentialError` subclasses `from None` -- see module
    docstring "RAW BACKEND ERROR TEXT IS NEVER SURFACED".
    """

    def __init__(self, *, service_name: str = CREDENTIAL_SERVICE_NAME) -> None:
        self._service_name = service_name

    @staticmethod
    def _require_keyring():
        try:
            import keyring
            import keyring.errors  # noqa: F401 -- accessed via the `keyring` module below.
        except ImportError:
            raise CredentialStoreUnavailableError(
                "Secure credential backend is unavailable: the 'keyring' package is not installed. "
                "Install Orch's 'credentials' optional extra to enable it."
            ) from None
        return keyring

    def get(self, provider_ref: str) -> SecretValue | None:
        _validate_provider_ref(provider_ref)
        keyring = self._require_keyring()
        try:
            raw = keyring.get_password(self._service_name, provider_ref)
        except (keyring.errors.NoKeyringError, keyring.errors.KeyringLocked):
            raise CredentialStoreUnavailableError("Secure credential backend is unavailable.") from None
        except keyring.errors.KeyringError:
            raise CredentialReadError(f"Credential could not be read for connection '{provider_ref}'.") from None
        if raw is None:
            return None
        return SecretValue(raw)

    def set(self, provider_ref: str, secret: SecretValue) -> None:
        _validate_provider_ref(provider_ref)
        keyring = self._require_keyring()
        try:
            keyring.set_password(self._service_name, provider_ref, secret.reveal())
        except (keyring.errors.NoKeyringError, keyring.errors.KeyringLocked):
            raise CredentialStoreUnavailableError("Secure credential backend is unavailable.") from None
        except keyring.errors.KeyringError:
            raise CredentialWriteError(f"Credential could not be written for connection '{provider_ref}'.") from None

    def clear(self, provider_ref: str) -> None:
        _validate_provider_ref(provider_ref)
        keyring = self._require_keyring()
        try:
            existing = keyring.get_password(self._service_name, provider_ref)
        except (keyring.errors.NoKeyringError, keyring.errors.KeyringLocked):
            raise CredentialStoreUnavailableError("Secure credential backend is unavailable.") from None
        except keyring.errors.KeyringError:
            raise CredentialClearError(f"Credential could not be cleared for connection '{provider_ref}'.") from None
        if existing is None:
            return  # Already absent -- idempotent no-op, never an error.
        try:
            keyring.delete_password(self._service_name, provider_ref)
        except (keyring.errors.NoKeyringError, keyring.errors.KeyringLocked):
            raise CredentialStoreUnavailableError("Secure credential backend is unavailable.") from None
        except keyring.errors.KeyringError:
            raise CredentialClearError(f"Credential could not be cleared for connection '{provider_ref}'.") from None

    def exists(self, provider_ref: str) -> bool:
        return self.get(provider_ref) is not None


def create_default_credential_store() -> CredentialStore:
    """Orch's production `CredentialStore`: OS-native secure storage via
    `keyring`. Availability is checked lazily, on first real operation --
    constructing this never itself requires `keyring` to be installed;
    the first `get`/`set`/`clear`/`exists` call raises
    `CredentialStoreUnavailableError` if it is not, and NEVER falls back
    to a less-secure mechanism.
    """
    return KeyringCredentialStore()
