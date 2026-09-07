# Credentials in Orch

A short note on where provider credentials live in Orch, and what never
happens to them. This is a developer/security reference. As of Phase 4A
M6, credential entry/replacement/removal, provider-metered billing
authorization, and provider connection/role assignment ARE available
through Orch's local web UI (Providers page) — this file documents both
that GUI flow and the underlying storage/config it writes to.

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
## supported, disabled by default, GUI-configurable as of M6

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

As of Phase 4A M6, a normal user configures all of this through the
Providers page in Orch's local web UI (`orch ui`): declaring a new
Anthropic API connection by name, entering/replacing/removing its
credential, explicitly authorizing provider-metered usage, and assigning
the connection as Primary Worker — no YAML editing required. Remote
validity of the credential is still never checked at any point in this
flow (see "Anthropic API billing gates" below) — saving a key costs $0.

## The credential store

`src/orch/credentials.py` is the one place Orch is allowed to touch a
provider API credential. `AnthropicApiAnalyzer` is its first real
consumer; future `BUSINESS`/`ENTERPRISE` connection types (see
`orch.providers.domain.ProviderConnectionType`) are expected to use it the
same way. The Providers page's credential mutation endpoints
(`orch.api.routes.providers`) are the only HTTP-reachable callers that
write to it — see "The local credential mutation API" below for exactly
how a submitted key gets from the browser into this store and nowhere
else.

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
these must be explicitly true, resolved from `config/global.yaml`'s global
`billing:` section merged with the trusted user-local overlay (see "The
trusted user-local overlay" below) — never from a project's `.orch/`,
`roadmap.yaml`, project rules, or any other project-generated content, and
never settable by an AI provider output of any kind:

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

The Providers page's "Enable"/"Disable provider-metered API usage"
control (Phase 4A M6) always writes a **hard, absolute pair** into the
user-local overlay, never a partial or "remove the override" toggle:
enabling writes `subscription_only=False, provider_metered_api_enabled=
True`; disabling writes the exact opposite pair. This means clicking
"Disable" always deterministically disables API execution — even if
`config/global.yaml` (the layer underneath) happens to already authorize
it — rather than merely reverting to whatever that lower layer says.
`billing.allow_paid_fallback` is never read or written by this control.

## The trusted user-local overlay

`orch.config.load_config()` merges TWO layers: `config/global.yaml` (repo/
default, human-authored) and a trusted, **user-local, machine-written**
overlay at `%LOCALAPPDATA%\Orch\provider-settings.json` on Windows (see
`orch.user_dirs.get_orch_home`, `orch.config.default_user_settings_path`).
This overlay is the ONLY thing the Providers page's mutation endpoints
ever write to — never `config/global.yaml`, never a project's `.orch/`.
It carries no credential field at all (`orch.config.UserProviderOverlay`);
`orch.credentials.CredentialStore` remains the sole secret store.

Precedence is deterministic: repo/default config, then the user-local
overlay on top (only `billing.subscription_only`/
`billing.provider_metered_api_enabled`, independently, and
`providers.connections`/`providers.roles`, always as one complete,
re-validated pair, may be overridden). A caller that passes an explicit
config `path` (as most of Orch's own test suite does) does **not**
ambiently pick up this overlay unless it also explicitly asks for it via
`user_settings_path=` — see `load_config`'s own docstring — so a real
`provider-settings.json` existing on a developer's machine can never make
an isolated test non-deterministic.

Once a user has customized their provider topology (added a connection,
changed the Primary Worker) through the GUI, the overlay's
`connections`/`roles` become authoritative over the repo/default pair —
every subsequent topology mutation is materialized as a new COMPLETE,
internally-consistent pair on top of the current resolved state, atomically
written (tmp-file + `os.replace`, validated before replacement — the same
pattern `orch.project_registry`/`orch.roadmap_write_service` already use).
An absent overlay file is exactly "no overrides" — a fresh install, or a
user who has never opened Providers, behaves identically to before M6.

## The local credential mutation API

`orch.api.routes.providers` exposes the Providers page's mutation surface
(`POST .../connections`, `PUT`/`DELETE .../credential`, `PUT
.../roles/primary-worker`, `PUT /billing/provider-metered-api`). Every one
of these:

- Requires the request's actual TCP peer to be loopback
  (`orch.api.deps.require_loopback_client`, reusing the SAME
  `is_loopback_host` check `orch ui`'s own `--unsafe-allow-remote` bind
  gate uses) — exposing the read-only dashboard to the LAN via that flag
  never exposes these routes; they check the real peer of each request,
  not what host `uvicorn` bound to.
- Rejects a browser `Origin` that doesn't resolve to a loopback host on
  the SAME port the request arrived on (`require_trusted_origin`) —
  present only for cross-origin browser requests, so non-browser clients
  (curl, `orch doctor`, pytest) are unaffected.
- Requires `Content-Type: application/json` (`require_json_content_type`)
  — closes the gap where Starlette's `Request.json()` parses a body
  regardless of its declared content type, which would otherwise let a
  cross-site "simple" request (no CORS preflight) smuggle a JSON body in
  as `text/plain`.
- Refuses to proceed while ANY registered project has a genuinely
  **live** orchestration (`orch.active_run_guard`, reusing the same
  process-liveness signal `orch.crash_recovery` already trusts) — a
  crashed/stale lock never permanently blocks this; an unreadable lock
  fails closed with a distinct, truthful "run `orch recover`" message
  rather than pretending a run is active.

`PUT .../credential` deliberately does **not** use a Pydantic request
model: Pydantic's own validation-error payload echoes the raw submitted
value for any field that fails validation (not just a too-short one — a
wrong-typed submission too), so a malformed credential POST could
otherwise leak the submitted secret back through the normal 422 path.
Instead, the route reads the raw request body itself, bounded to 32 KiB
BEFORE any parsing is attempted, then manually validates the exact shape
`{"api_key": "..."}` (non-empty, ≤4096 characters, no other field) —
every failure returns the SAME fixed, non-secret-bearing error. Credential
removal requires an explicit `{"confirm": true}` body (no default —
omitting or setting it `false` is rejected) on the SAME loopback/Origin/
JSON-content-type boundary as every other mutation route.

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

## The `keyring`/`anthropic` dependencies

```
pip install -e ".[credentials]"     # keyring only
pip install -e ".[api-anthropic]"   # keyring + the official anthropic SDK
```

As of Phase 4A M6, `api-anthropic` **is** installed by the standard
Windows beta workflow (`setup-beta.ps1` now installs
`.[dev,ui,api-anthropic]`, up from `.[dev,ui]`) — the Providers GUI is a
normal, user-facing way to add and use an Anthropic API connection now,
not just an internal seam, so a beta user must never have to discover
this extra manually after clicking "Configure credential". `dev`/`ui`
themselves still do not depend on it directly; the boundary is expressed
through `setup-beta.ps1`'s install command instead.

Both `orch.credentials` and `orch.providers.anthropic_api` still import
their third-party package **lazily** (only inside methods that actually
need it), so importing either module — or even constructing
`AnthropicApiAnalyzer`/`KeyringCredentialStore` — never *requires* the
real packages to be installed; a non-beta / minimal `dev`-only checkout
still works, it simply can't use this feature. Without the extra, a real
credential operation or provider call raises
`CredentialStoreUnavailableError`/returns `ProviderStatus.UNAVAILABLE`
immediately, never falling back to anything insecure.

A future packaged commercial build must bundle these dependencies
properly (an installer, not a `pip install` step) — `setup-beta.ps1`'s
extras list and this file are where that expectation is recorded until
then.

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
