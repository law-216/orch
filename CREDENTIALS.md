# Credentials in Orch

A short note on where provider credentials live in Orch, and what never
happens to them. This is a developer/security reference, not end-user
setup instructions — there is no API-key connection flow to set up yet
(see "Current status" below).

## The boundary

Provider credentials belong on the user's **local machine**, in the
operating system's own secure credential store — never anywhere Orch
itself durably writes as plain data.

Orch credentials are **never** written to:

- `.orch/project.yaml`, `.orch/roadmap.yaml`, `context.md`, `rules.md`
- `config/global.yaml`, or anywhere else in a repository
- the frontend's `localStorage`/`sessionStorage`
- logs, diagnostics, the activity feed, or any API response
- Orch's own future cloud/control-plane
- git, environment dumps, or crash reports

A future Orch cloud/control-plane will never need a user's OpenAI/
Anthropic credential merely to validate an Orch subscription — provider
credentials and Orch account/licensing state are and will remain entirely
separate concerns.

## Current status: subscription CLI auth is unaffected

Today, Orch's only implemented provider connections are
`LOCAL_SUBSCRIPTION_CLI` (Claude Code, Codex CLI). Their authentication is
**entirely provider-managed** — `claude login` / `codex login`, each
CLI's own local session storage — and Orch does not store, read, or touch
those credentials itself. This milestone (Phase 4A M4) does not change
that in any way: `orch.providers.claude`, `orch.providers.codex`, and
`orch.providers.codex_account` do not import anything from
`orch.credentials`.

## The credential store

`src/orch/credentials.py` is the one place Orch is allowed to touch a
provider API credential, in preparation for **future** `API_KEY`/
`BUSINESS`/`ENTERPRISE` connection types (see
`orch.providers.domain.ProviderConnectionType`). Nothing calls it yet — no
API provider, no GUI form, no HTTP endpoint exists in this milestone. A
future milestone (M5) is what will actually read/write a real credential
through it.

- **`SecretValue`** wraps a raw secret string. `repr()`/`str()` always
  return `"<redacted>"`; the only way to get the raw value back is the
  explicit `.reveal()` method, so every place a raw secret is actually
  used is a deliberate, grep-able call. It is not a dataclass, specifically
  so `dataclasses.asdict()` on an enclosing record can never unwrap it
  into a raw string.
- **`CredentialStore`** is a small abstraction (`get`/`set`/`clear`/
  `exists`) that every credential-consuming call site depends on —
  never directly on Windows Credential Manager, macOS Keychain, or Linux
  Secret Service APIs.
- **`KeyringCredentialStore`** is the production backend, built on the
  third-party [`keyring`](https://pypi.org/project/keyring/) package.
  Every entry is stored under the fixed service name
  `"Orch AI Provider Credentials"`, with the **provider connection id**
  (e.g. `openai-api-personal`) as the account/key — never the vendor name
  alone, and never the credential itself. Two connections for the same
  vendor (`openai-api-personal` vs. `openai-api-work`) are always stored
  and retrieved independently.
- **`InMemoryCredentialStore`** is a plain dict-backed implementation used
  by every automated test in this codebase — it never touches a real OS
  credential vault.

## No insecure fallback

If the secure OS credential backend is unavailable — `keyring` not
installed, no backend configured, or a locked vault — every
`CredentialStore` operation raises a clear `orch.errors.CredentialError`
(`CredentialStoreUnavailableError`, specifically). It **never** falls back
to a plaintext file, YAML/JSON blob, `.env` entry, base64 string, or any
other reversible obfuscation. A headless-Linux strategy (no Secret
Service backend running) is a real, expected way to hit this — that
strategy is intentionally left for a future milestone to design, not
silently worked around here.

## Error messages never carry raw text

Every exception this module raises carries a **fixed, non-secret-bearing
message** — optionally naming a connection id, never a credential value —
and is raised with `from None`, which suppresses Python's exception-
chaining traceback entirely. This matters because an underlying OS/
`keyring` exception could, in principle, echo back something sensitive; by
severing the chain, that text can never resurface through a later,
unrelated traceback print, log handler, or error report.

## The `keyring` dependency is optional, on purpose

`keyring` is declared under Orch's `credentials` optional extra:

```
pip install -e ".[credentials]"
```

It is **not** included in `dev` or `ui`, and today's beta workflow
(`pip install -e ".[dev,ui]"`, `setup-beta.ps1`) does not install it. This
is deliberate: no active provider path depends on the credential store
yet, so there is no reason to add a new dependency to every beta
install. `orch.credentials` itself imports `keyring` lazily (only inside
`KeyringCredentialStore`'s methods), so importing the module — or even
constructing `KeyringCredentialStore`/`create_default_credential_store()`
— never requires `keyring` to be installed. Only a real `get`/`set`/
`clear`/`exists` call does; without it, that call raises
`CredentialStoreUnavailableError` immediately, never falling back to
anything insecure.

**When a future milestone (M5/M6, or a packaged commercial build) adds a
real API-key-backed provider connection or GUI credential-entry flow,**
that milestone must add the `credentials` extra (or `keyring` itself) to
whatever install/packaging bundle actually needs it — this file and
`pyproject.toml`'s own comment on the extra are the two places that
boundary is recorded.

## Testing

Automated tests never mutate a real OS credential vault by default. Every
`KeyringCredentialStore` test injects a **fake** `keyring` module into
`sys.modules` (so the class's real logic — namespacing, error mapping — is
fully exercised without the real package even being installed). A single,
separate real-backend smoke test exists, gated behind both
`pytest.importorskip("keyring")` and an explicit
`ORCH_TEST_REAL_KEYRING=1` environment variable, using a distinctive,
never-production service name with guaranteed cleanup in a `finally`
block. It never runs as part of a normal `pytest -q`.
