# Credentials in Orch

A short note on where provider credentials live in Orch, and what never
happens to them. This is a developer/security reference, not end-user
setup instructions — there is still no GUI credential-entry flow (that is
M6); everything below is configured through `config/global.yaml` and the
OS credential store directly.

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

## Current status: subscription CLI auth is unaffected; Anthropic API is
## supported but disabled by default

Orch's `LOCAL_SUBSCRIPTION_CLI` connections (Claude Code, Codex CLI)
remain **entirely provider-managed** — `claude login` / `codex login`,
each CLI's own local session storage — and Orch does not store, read, or
touch those credentials itself. `orch.providers.claude`,
`orch.providers.codex`, and `orch.providers.codex_account` do not import
anything from `orch.credentials`, and never will for this connection
type.

As of Phase 4A M5, Orch also supports **Anthropic API**
(`anthropic`+`api_key`) as a `primary_worker`-only connection type,
implemented by `orch.providers.anthropic_api.AnthropicApiAnalyzer` — the
first connection type that actually reads/writes a credential through
this module. See "Anthropic API billing gates" below for exactly what has
to be true before it will ever make a request.

## The credential store

`src/orch/credentials.py` is the one place Orch is allowed to touch a
provider API credential. `AnthropicApiAnalyzer` is its first real
consumer; future `BUSINESS`/`ENTERPRISE` connection types (see
`orch.providers.domain.ProviderConnectionType`) are expected to use it the
same way. Still no GUI form or HTTP endpoint exists to write a credential
— see `M6` in the project roadmap; for now, populating a credential means
calling `orch.credentials.create_default_credential_store().set(...)`
directly (e.g. from a short Python snippet or a future CLI command), not
through Orch's web UI.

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

## Anthropic API billing gates: a credential is never enough by itself

Storing a credential does **not** authorize Orch to spend money with it.
Before `AnthropicApiAnalyzer` will ever make a real request, **both** of
these must be explicitly true in `config/global.yaml`'s global `billing:`
section — never in a project's `.orch/`, `roadmap.yaml`, project rules, or
any other project-generated content, and never settable by an AI provider
output of any kind:

1. `billing.subscription_only: false` — Orch's existing umbrella safety
   flag (default `true`). This is **not** redefined to mean "only applies
   to subscription-CLI connections" — it still means "Orch may not
   knowingly initiate any non-included-plan usage," and a provider-metered
   API call is exactly that.
2. `billing.provider_metered_api_enabled: true` — a new, separate,
   connection-type-specific authorization (default `false`). This is
   deliberately **not** the same flag as `billing.allow_paid_fallback`
   (which remains Codex-CLI-specific: whether to skip Codex's own
   billing-source verification) — assigning Anthropic API as a worker and
   allowing an automatic paid *fallback* are two different human
   decisions, and conflating them was explicitly avoided.

Both default to the fail-closed value, so a fresh install blocks API
execution twice over even with a valid credential configured and even
when Anthropic API is explicitly assigned as `primary_worker`.

Anthropic API can currently only be assigned `primary_worker` — never
`fallback_worker` (this is enforced as a config-time `ConfigError`, not
just a runtime gate) and never `manager`. This means a Claude Code usage
limit or outage can **never** cause Orch to silently reach for a paid
Anthropic API call: that connection is simply never in the fallback
chain unless a human explicitly put it there, and even then both billing
gates above still apply on every single call.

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

## The `keyring`/`anthropic` dependencies are optional, on purpose

```
pip install -e ".[credentials]"     # keyring only
pip install -e ".[api-anthropic]"   # keyring + the official anthropic SDK
```

Neither is included in `dev` or `ui`, and today's beta workflow
(`pip install -e ".[dev,ui]"`, `setup-beta.ps1`) does not install either.
This is deliberate: even with `anthropic` installed, the double billing
gate above keeps API execution off by default, so there is no reason to
add either dependency to every beta install. Both `orch.credentials` and
`orch.providers.anthropic_api` import their third-party package lazily
(only inside methods that actually need it), so importing either module —
or even constructing `AnthropicApiAnalyzer`/`KeyringCredentialStore` — never
requires the real packages to be installed. Only a real credential
operation or provider call does; without it, `CredentialStoreUnavailableError`/
`ProviderStatus.UNAVAILABLE` is returned immediately, never falling back
to anything insecure.

**When a future milestone (M6, or a packaged commercial build) adds a
GUI credential-entry flow,** that milestone must add the `api-anthropic`
extra (or the packages it names) to whatever install/packaging bundle
actually needs it — this file and `pyproject.toml`'s own comments on
these extras are the two places that boundary is recorded.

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
