# Releasing Orch

Operator workflow for cutting and publishing an Orch release. See
`UPDATE_SECURITY.md` for the trust model, key custody, and bootstrap/
rotation procedures this workflow depends on.

## Distribution architecture (summary)

- **Source repo** (`law-216/orch`, private) never changes as part of a
  release — nothing here pushes source code anywhere public.
- **Public distribution repo** (`law-216/orch-releases`, public — created,
  and currently empty: no GitHub Release or manifest has been published to
  it yet) holds only: one GitHub Release per version (one immutable
  installer asset each), and small signed manifest JSON files served via
  `raw.githubusercontent.com` at fixed per-channel paths:
  ```
  https://raw.githubusercontent.com/law-216/orch-releases/main/orch/stable/windows_x86_64/manifest.json
  https://raw.githubusercontent.com/law-216/orch-releases/main/orch/beta/windows_x86_64/manifest.json
  https://raw.githubusercontent.com/law-216/orch-releases/main/orch/dev/windows_x86_64/manifest.json
  ```
  This exact shape matches `orch.updater.source.HttpsUpdateSource
  .fetch_manifest`'s URL construction unmodified.
- Release notes: plain Markdown in the GitHub Release body, linked from the
  manifest's `release_notes_url` field, opened by the Orch GUI as an
  external link only (never rendered inline).

## Channel policy

- **stable** — default for every install, including current beta testers,
  unless they explicitly opt in elsewhere. Never changed silently.
- **beta** — private testers who want pre-release builds. Opt in yourself
  via Orch's own Updates page (Settings → Updates → switch channel,
  confirm) — there is no code path that changes another user's channel for
  them.
- **dev** — Lawrence's own development/testing builds.

For the current private-beta period, leave every existing install's
default at `stable`. If you or a tester want to try a beta/dev build, open
the Updates page and switch channels there — a normal, confirm-gated user
action, not a release-tooling step.

## Cutting a release

1. Ensure `main` is clean and pushed (`git status --porcelain` empty).
2. Ensure the full regression is green:
   ```
   python -m pytest -q
   cd web && npm test && npm run build && cd ..
   ```
3. Decide the version and channel. Bump `pyproject.toml`'s
   `[project].version`, `src/orch/__init__.py`'s `__version__`, and
   `packaging/installer.iss`'s `MyAppVersion` together — `build-release.ps1`
   refuses to proceed if these three disagree.
4. Commit the version bump.
5. Run the release script:
   ```
   powershell -ExecutionPolicy Bypass -File packaging\build-release.ps1 -Channel <stable|beta|dev>
   ```
   This refuses to proceed if the tree is dirty, if versions disagree, or
   if the expected installer is missing. It builds the deterministic
   Windows binaries (`build-windows.ps1`), builds the installer
   (`build-installer.ps1`), computes the real installer's sha256/size, and
   records a local build-identity sidecar
   (`packaging\Output\release-<version>.json` — your own audit trail,
   containing the exact git commit; never published).
6. Perform the packaged smoke by hand (see `packaging/build-windows.ps1`'s
   own smoke checklist from M7/M8: `doctor`, `ui`, `/health`, `/providers`,
   singleton-instance reuse, graceful `stop`) against the freshly built
   `dist\Orch\`.
7. Sign the manifest:
   ```
   $env:ORCH_RELEASE_SIGNING_KEY_PATH = "<path to your encrypted key>"
   powershell -ExecutionPolicy Bypass -File packaging\build-release.ps1 -Channel <channel> -SkipBuild -Sign -KeyId <key-id>
   ```
   You'll be prompted for the key's passphrase if it's encrypted (or set
   `ORCH_RELEASE_SIGNING_KEY_PASSPHRASE` — CI use only, never your own
   shell). `orch.updater.sign_release` self-verifies the signature it
   produces before this step reports success — a broken signature is
   caught here, not after publishing.
8. Inspect `packaging\Output\manifest-<channel>-<version>.json` by hand.
   Nothing has been published yet — everything so far is local files.

## Publishing (a separate, explicit step — never bundled into step 7)

1. Create the GitHub Release for this version (once, per version — never
   re-run for the same version):
   ```
   gh release create v<version> "packaging\Output\OrchSetup-<version>-unsigned.exe" \
     --repo law-216/orch-releases --title "Orch <version>" --notes-file <release-notes.md>
   ```
2. Publish the signed manifest to the channel's fixed path — clone/pull the
   public repo locally, copy
   `packaging\Output\manifest-<channel>-<version>.json` to
   `orch/<channel>/windows_x86_64/manifest.json`, commit, and push. The
   installer asset URL referenced inside the manifest must exactly match
   the GitHub Release asset URL from step 1.
3. Verify the public download works: fetch the manifest URL directly and
   confirm it matches what you just signed; download the installer asset
   and confirm its hash matches the manifest.
4. Optionally announce the release to testers.

## Promoting a release between channels (no rebuild)

The installer is built and hashed **once** per version. To promote
(`dev → beta → stable`), sign a **new** manifest whose `artifacts` block
references the **identical** `filename`/`url`/`sha256`/`size` as the
already-published manifest, with only the `channel` field changed, and
publish it to that channel's own fixed path. Re-run step 7 above with a
different `-Channel` value and the *same* already-built
`packaging\Output\OrchSetup-<version>-unsigned.exe` (pass `-SkipBuild`) —
never rebuild for a promotion.

## Fail-before-publish checklist

`build-release.ps1` already refuses to proceed on: a dirty working tree
(`-AllowDirtyTree` exists for local iteration only — never use it for a
real release), version inconsistency across
pyproject.toml/`__init__.py`/installer.iss, a missing installer, and a
missing signing key when `-Sign` is passed. It self-verifies its own
signature before reporting success. Before the separate publish step,
manually confirm: the manifest's `channel` matches what you intend, and the
artifact URL you're about to publish actually resolves to the file you just
hashed.

## Who can publish

Release operator: `gh` CLI authenticated as the repo owner (or, in the
future, a scoped GitHub Actions token) — entirely separate from anything
the customer's installed Orch does. The customer's Orch never authenticates
to GitHub at all (see `UPDATE_SECURITY.md`).
