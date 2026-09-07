# Orch Private Beta Setup (Windows 11)

This is a guide for setting up Orch on a **second, external Windows 11
machine** during private beta — not the eventual commercial installer.
It assumes a technically capable user with their own Windows account,
their own GitHub account, and their own Claude and ChatGPT/Codex accounts.

Orch never bundles or shares AI-provider access between users. You must
authenticate with **your own** Claude account and **your own**
ChatGPT/Codex account — see "Authenticating providers" below.

## 1. Get repository access

Ask the repo owner to add your GitHub account as a collaborator on the
private `orch` repository. You'll receive an email/GitHub notification to
accept the invitation before you can clone it.

## 2. Clone Orch

```powershell
git clone https://github.com/<owner>/orch.git
cd orch
```

(Use the actual repository URL from the GitHub invitation — it isn't
repeated here since it's private.)

## 3. Open PowerShell in the repo

If you didn't clone from PowerShell, open a PowerShell window and `cd` into
the cloned `orch` folder before continuing.

## 4. Run the setup script

```powershell
.\setup-beta.ps1
```

This checks Git/Python/Node/npm/Claude/Codex, creates a repo-local Python
virtual environment (`.venv/`, never a system-wide install), installs Orch
in editable mode with its dev, UI, and API-provider extras (the latter --
`keyring` plus the `anthropic` SDK -- is what lets the Providers GUI add
and use an Anthropic API connection; see `CREDENTIALS.md`), builds the web
frontend, verifies the `orch` command resolves, and runs a **read-only**
diagnostic (`orch doctor`) of your Claude/Codex authentication status. The
setup script itself never installs system-wide software on its own, never
touches your other repositories, never handles or asks for credentials,
and never makes an AI provider call -- entering an Anthropic API key is
always a separate, later, explicit step you take in the Orch GUI itself.

It is **safe to run more than once** — it reuses your existing virtual
environment and `node_modules`/build output rather than deleting them.

## 5. If PowerShell blocks the script

Windows may refuse to run local `.ps1` scripts by default. Rather than
permanently loosening your execution policy, use one of these
narrower options:

**Run just this one script, in its own process (recommended — no lasting change):**

```powershell
powershell -ExecutionPolicy Bypass -File .\setup-beta.ps1
```

**Or, if you'd rather adjust policy for your current shell session only**
(reverts automatically when you close the window):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
.\setup-beta.ps1
```

Do not run `.\setup-beta.ps1` with `.` (dot-source it) — run it as shown
above so it can't accidentally close your interactive shell.

Avoid `Set-ExecutionPolicy -Scope CurrentUser` or `-Scope LocalMachine`
unless you specifically want that change to persist beyond this session.

## 6. Authenticate Claude with your own account

If the setup script reported Claude as not authenticated (or the `claude`
CLI wasn't found at all), install it and log in:

```powershell
npm install -g @anthropic-ai/claude-code
claude login
```

This opens Anthropic's own login flow in your browser. Orch never sees your
password, and never stores anything beyond what the `claude` CLI itself
already manages on your machine.

## 7. Authenticate Codex with your own account

If Codex was reported as not authenticated (or the `codex` CLI wasn't found):

```powershell
npm install -g @openai/codex
codex login
```

This opens OpenAI's own ChatGPT-account login flow. Same as above: Orch
never sees or stores your credentials.

**Before logging in, know what Orch's billing policy does and does not
guarantee:** Orch defaults to `subscription_only: true` /
`allow_paid_fallback: false` — it uses only usage already included in your
plan and never knowingly initiates a paid request, an automatic credit
purchase, or a plan upgrade. It cannot see or control your account's own
auto-reload/auto-top-up setting — if you're unsure, check that setting in
your own ChatGPT/Claude account before running real Orch workflows.

## 8. Re-run the setup check

Re-running the same script after logging in confirms readiness without
reinstalling anything (it's idempotent):

```powershell
.\setup-beta.ps1
```

Or, faster, run just the diagnostic:

```powershell
.\.venv\Scripts\orch.exe doctor
```

You should see `Overall: ready` once both providers report `available`.

## 9. Start Orch

```powershell
.\.venv\Scripts\orch.exe ui
```

(Or activate the virtual environment first — `. .\.venv\Scripts\Activate.ps1`
— and then just run `orch ui`. Activation is a convenience for a shell
session, not a requirement; the full path above always works.)

## 10. Open the GUI

Orch opens `http://127.0.0.1:8765` in your browser automatically (pass
`--no-browser` to skip that). It only binds to `127.0.0.1` — it is never
exposed to your network by default.

## 11. Point Orch at your existing project

From the GUI's project creation flow, choose **Existing Folder** and select
your existing Kalshi Bitcoin project directory. Orch does not contain any
Kalshi-specific code or logic — it is a universal, provider-agnostic
orchestrator; nothing about that project is special-cased.

**Financial/live-trading actions remain human-controlled.** Orch's default
permission policy classifies anything that could spend money, place a live
trade, or touch a remote/production system as `HUMAN_APPROVAL_REQUIRED` —
see `config/global.yaml`'s `permissions` section and `src/permissions.py`.
Nothing in this beta setup changes, narrows, or bypasses that policy.

## 12. Updating during private beta

```powershell
git pull origin main
.\setup-beta.ps1
orch ui
```

Re-running `setup-beta.ps1` after a pull refreshes whatever actually
changed (Python deps, frontend build) — it does not blindly rebuild
everything from scratch, and it never deletes your existing `.venv` or
`node_modules`.

## 13. What NOT to share

When reporting anything back, never share:

- Provider credentials, passwords, or API keys.
- Claude/Codex session or auth files (e.g. anything under your CLI's own
  config/session directories).
- Any `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` value, if you ever set one for
  unrelated purposes.

Orch itself never writes credentials into `.orch/project.yaml`, roadmap
files, logs, or anywhere else — but a screen recording or copy-pasted
terminal output could still accidentally include something typed nearby, so
double-check before sending anything.

## 14. Reporting a beta failure

Please include:

- The exact Orch error message shown in the terminal or the GUI.
- The relevant `setup-beta.ps1` output (PASS/WARNING/FAIL lines).
- The output of `.\.venv\Scripts\orch.exe doctor` (provider status —
  safe to share; it never includes credentials).

Never include anything listed in "What NOT to share" above.
