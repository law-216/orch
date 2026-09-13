# Update security in Orch

A developer/security reference for Orch's secure-update system (Phase 4B
M8/M9). This documents the trust model, key custody, the bootstrap problem,
key rotation, compromise response, and how this differs from Windows
Authenticode. It never contains actual key material, passphrases, or other
secrets — nothing in this file should ever need to change when a real key
is generated or rotated.

## The trust model, in one sentence

**Updates are code execution.** Orch never trusts a hosting provider for
authenticity — only a cryptographic signature from Orch's own release-signing
key, verified locally, before anything downloaded is ever executed.

## What is trusted, and what isn't

- **Trusted for authenticity**: the Ed25519 private release-signing key,
  held only by the release operator (Lawrence), never committed, never
  bundled into Orch. The corresponding **public** key is embedded in every
  installed Orch build (`orch.updater.trust_root.TRUSTED_UPDATE_KEYS`).
- **Trusted for availability only, never authenticity**: the public
  distribution host (GitHub). A compromised or malicious host can withhold,
  delay, or serve garbage — it cannot forge an update Orch will accept,
  because it never has the private key. See `src/orch/updater/trust_root.py`
  for the verification code this guarantee rests on.
- **Never trusted**: HTTP status codes, filenames, a SHA-256 hosted next to
  an unsigned installer, TLS alone, or GitHub's own authentication (the
  updater never authenticates to GitHub at all — see "No GitHub token in
  the client" below).

## How verification actually works

1. Orch fetches ONE JSON file per channel — `{key_id, signature, manifest}`
   — from a fixed, compiled-in HTTPS URL (`orch.updater.source
   .DEFAULT_UPDATE_FEED_BASE_URL`). See `orch.updater.source.HttpsUpdateSource`.
2. `orch.updater.trust_root.verify_signed_manifest` looks up `key_id` in the
   embedded `TRUSTED_UPDATE_KEYS` registry. An unknown `key_id` is rejected
   immediately — no cryptographic work is even attempted.
3. The signature is verified over the manifest's **canonical** bytes
   (`orch.updater.manifest.canonical_bytes` — sorted keys, no incidental
   whitespace) — never the raw bytes as received, so incidental
   formatting differences can never affect verification either direction.
4. Only after the signature verifies does the manifest get parsed against
   its closed schema (`orch.updater.manifest.ReleaseManifest.from_dict`) —
   a validly-signed-but-malformed manifest (an operator mistake) is still
   refused, but a forged one never reaches schema validation at all.
5. The downloaded installer's exact size and SHA-256 (both from the
   *signed* manifest, never from unauthenticated `Content-Length`) are
   verified before the file is ever renamed out of its in-progress name,
   let alone executed. See `orch.updater.staging.stage_and_verify_artifact`.

## The bootstrap problem

Orch 0.1.0 shipped with `TRUSTED_UPDATE_KEYS = {}` — deliberately, because
no real key existed yet when M8 was built. **An Orch installation cannot be
taught a new trusted key by anything the update mechanism itself delivers**
— there is no code path for that, and there shouldn't be (a remote feed
teaching a client to trust a new key would be exactly the vulnerability this
whole system exists to prevent).

The only way to seed a trust root onto an already-installed 0.1.0 is a
**manual, out-of-band reinstall** — the same download-and-run motion as
installing 0.1.0 itself:

1. **0.1.1 ("bootstrap" release)** — identical source to 0.1.0 plus exactly
   two changes: the real public key is embedded in `TRUSTED_UPDATE_KEYS`,
   and `DEFAULT_UPDATE_FEED_BASE_URL` points at the real feed. Distributed
   manually. This build is *never* delivered through the updater — 0.1.0
   has nothing to verify it with.
2. **0.1.2 (first pipeline-delivered release)** — built and signed through
   the real release pipeline, published to the real host. Only 0.1.1+ can
   check, verify, download, and install this automatically.

Every release after 0.1.2 flows through the ordinary secure-update path.
0.1.1's embedded key/feed URL are the permanent trust anchor until a future
rotation (below).

### Current status (mid-bootstrap)

- The production keypair for `orch-release-2026-01` has been generated and
  backed up per "Key custody" below; only its **public** key is embedded in
  `orch.updater.trust_root.TRUSTED_UPDATE_KEYS`.
- `DEFAULT_UPDATE_FEED_BASE_URL` now points at the real, public
  `law-216/orch-releases` distribution repo (created and still empty — no
  GitHub Release or manifest has been published to it yet — see
  `RELEASE_PROCESS.md`).
- `0.1.1` (the bootstrap candidate described above) has been built and
  manually installed on the release operator's own machine, and has passed
  its installed-build smoke checks (version reporting, `/api/v1/health`,
  provider/billing state surviving install, singleton-instance reuse,
  graceful stop, Start Menu launch, updater status initializing correctly).
  It was distributed manually, exactly as this document requires — never
  through the updater.
- The source tree's version is now `0.1.2` — the first candidate intended
  to be built and signed through the real release pipeline described in
  `RELEASE_PROCESS.md`. It has not yet been signed, published, or installed
  by anyone.
- No `0.1.2` release has been published, and no real remote signed-update
  check/download/install has been exercised end to end yet.
- None of the above changes where the private signing key itself lives —
  it remains entirely outside this repository, exactly as this document
  requires.

## Key custody

**Current stage (private beta, single operator):** the private key lives
only on the release operator's own machine, on an already disk-encrypted
volume, inside its own password-protected container (e.g. a
passphrase-protected PEM file — `orch.updater.sign_release` supports this;
see "Signing tooling" below) — never as a bare plaintext key file at rest.

This is proportionate to the current stage: releases are manual, occasional,
and single-operator. Heavier infrastructure is a deliberate *future* step,
not a gap:

- **Next step, once releases move to CI**: a GitHub Actions secret scoped
  to a release workflow, never exposed to any other job or to the
  customer.
- **Only if release volume/stakes justify it**: a dedicated secrets-
  management or signing service (e.g. cloud KMS, sigstore).
- **A further hardening option later**: hardware-backed signing (e.g. a
  hardware token with Ed25519 support).

None of the above are needed while a single operator cuts occasional,
manual releases — building them now would be complexity with no present
benefit.

### Backup / recovery

- **Two independent encrypted copies, in two different places, encrypted
  two different ways.** For example: (1) the primary encrypted container
  on the operator's main machine, and (2) a second, independently-encrypted
  copy on offline physical media kept separately (or in a password
  manager's encrypted-attachment feature). Never a raw file copy of the
  same encrypted blob passed off as a second "backup," never plaintext
  cloud sync, never email.
- **The passphrase is stored separately from the encrypted key material** —
  e.g. in a password manager entry that isn't sitting next to the backup
  media itself.
- **If the key is lost with no working backup**: there is no way to
  publish another update trusted under that `key_id`. Recovery is a fresh
  keypair plus a new bootstrap-style manual release (same procedure as
  0.1.1) trusted by future installs. Every existing install keeps working
  on its last-received version but cannot auto-update again under the old
  key. This is an accepted, real consequence — not something solved after
  the fact.

## Key ID scheme

`orch-release-<YYYY>-<NN>` — e.g. `orch-release-2026-01` for the first
production key. `NN` increments per key generated in that calendar year
(not per rotation event). The id is a plain lookup label; security never
depends on it being secret (`TRUSTED_UPDATE_KEYS` is a small, hard-coded
public registry baked into the binary — see `orch/updater/trust_root.py`).

## Key rotation

M8 already supports trusting **multiple** keys simultaneously
(`TRUSTED_UPDATE_KEYS: dict[key_id, public_key_bytes]`) specifically so
rotation never requires a client to already trust something signed by the
new key before it can learn about it.

**Routine rotation:**

1. Generate a new keypair with a new `key_id` (e.g. `orch-release-2027-01`).
2. Ship a normal release **signed with the OLD key**, whose only special
   property is that its *code* now embeds `TRUSTED_UPDATE_KEYS` with
   **both** the old and new id/key. Installs update to it exactly like any
   other release.
3. Once that release has had time to reach the active install base (a
   manual, time-based judgment call — there is no telemetry, and building
   one is explicitly out of scope), later releases may be signed with
   **either** key.
4. A still-later release drops the old `key_id` once confidence is high
   nobody needs it anymore.

**Emergency compromise response** (realistic, not automated — Orch has no
remote kill switch by design):

1. Generate a new keypair immediately.
2. Publish one more release **signed with the compromised key** (still the
   only key most installs trust) whose sole job is adding the new key/id to
   `TRUSTED_UPDATE_KEYS`.
3. Communicate out-of-band to the (small, private-beta) user base that the
   old key is retired, and why.
4. Stop signing anything else with the compromised key from that point.
5. **Accept the real limitation**: between compromise and this response, an
   attacker holding the leaked key could also publish a malicious update —
   for a small private beta, fast direct outreach is the practical
   mitigation. A remote kill switch was explicitly rejected as a design
   choice (see M8), and this document doesn't revisit that.

## Signing tooling

`orch.updater.sign_release` is dev/release tooling only — never imported
by any runtime/production module (`tests/test_sign_release.py` proves
this). It:

- Never generates, defaults, or commits a key. The private key is supplied
  externally via `ORCH_RELEASE_SIGNING_KEY_PATH`, pointing at a file this
  repository never contains a copy of.
- Accepts a PEM-encoded Ed25519 key (optionally password-protected) or a
  raw 32-byte seed. A password-protected key's passphrase is read via an
  interactive, non-echoed prompt by default, with a CI-only environment
  variable escape hatch (`ORCH_RELEASE_SIGNING_KEY_PASSPHRASE`) — document
  that variable as a CI secret only, never something a developer types
  into their own shell/history.
- **Self-verifies** every signature it produces (via the exact same
  `verify_signed_manifest` code path a real client uses) before ever
  returning it — a corrupted or incorrect signature is caught here, never
  discovered after publishing.

## No GitHub token in the client

The installed Orch client authenticates to **nothing** when checking for
updates. `orch.updater.source.HttpsUpdateSource` issues plain,
unauthenticated `GET` requests — no `Authorization` header, no token, no
GitHub session. Trust comes entirely from the Ed25519 signature.
`tests/test_updater_production_trust.py` includes a permanent scan proving
no `GITHUB_TOKEN`/`GH_TOKEN`/`PAT`/`Authorization` reference exists anywhere
in the updater's runtime code path. Release *publishing* uses the release
operator's own `gh` CLI session or a future scoped CI token — entirely
separate from, and never reachable by, the customer's Orch installation.

## Authenticode is a separate concern

Ed25519 manifest signing (this document) establishes **Orch's own update
authenticity** — it does not make Windows trust the installer binary
itself. Windows Authenticode code-signing establishes **publisher identity
and SmartScreen reputation** and requires a purchased certificate. Orch's
private-beta update flow works correctly without it (the installer is
labeled honestly as unsigned — see `packaging/installer.iss`). A future
public commercial launch will need a Windows code-signing strategy
separately; this document does not resolve that, and M9 does not purchase
a certificate.
