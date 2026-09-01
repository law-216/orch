# Orch

Orch is a universal, provider-agnostic AI project orchestrator.

Its long-term goal is to coordinate AI workers (such as Claude Code, Codex,
or other coding agents) so they can work autonomously on arbitrary software
projects: executing commands, editing files, running tests, using Git, and
maintaining persistent project state — while escalating consequential
decisions to a human instead of making them unilaterally.

Orch is designed to be portable between computers and users, and independent
of any specific AI provider or project-specific logic (it has no built-in
knowledge of any particular project, market, or domain).

**Status: early development.** So far Orch has the Python project
foundation, the permission/configuration model, a read-only project
snapshot layer, a global project registry, and a complete `orch init`
onboarding flow: local validation/preview, read-only AI project analysis
with automatic provider selection/failover across two providers -- Claude
Code (primary) and Codex (subscription-backed fallback) -- a one-at-a-time
human question flow, a final human-reviewed project profile, and (only on
explicit approval) `.orch/` project-profile generation and global project
registration. There is still no agent loop, no autonomous project
execution, and no automatic background resume of blocked analysis work
yet -- see "Not yet implemented" below.

## Command line

Installing Orch (see Setup below) exposes an `orch` console command:

```
orch --help
orch init [PATH]
orch projects
```

- `orch init [PATH]` runs Orch's full project onboarding flow against the
  target directory (defaulting to the current directory):

  1. **Local validation + read-only snapshot.** Validates the target,
     refuses if it already has an `.orch/` directory, and builds the
     read-only project snapshot described below. Nothing is written yet.
  2. **AI project analysis.** Sends the snapshot to Orch's configured
     analyzer chain for a structured, read-only analysis: inferred
     purpose, languages, proposed test/build/run commands, uncertainties,
     and questions for a human. **Claude Code is the default (primary)
     analyzer; Codex is the subscription-backed fallback** (see
     `config/global.yaml`'s `providers` section and `src/orch/config.py`).
     Both require a locally installed and authenticated CLI (`claude` /
     `codex`) and are invoked only through that existing subscription
     session -- neither uses a provider's API SDK, neither requires an API
     key (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`), and **no paid API
     fallback ever happens automatically** (see `billing` in
     `config/global.yaml`). If Claude fails with `INVALID_RESPONSE`, Orch
     retries it once before falling back; any other Claude failure
     (unavailable, auth required, usage-limited, or a generic failure)
     falls back to Codex immediately (see `src/orch/providers/router.py`).
     If both providers fail, Orch saves a durable `PendingAnalysis` record
     (see `src/orch/pending_analysis.py`) noting that this work is
     eligible to be resumed later -- **there is no automatic background
     resume running yet**; only the record is saved, and `orch init` exits
     non-zero without asking any questions or writing anything.
  3. **Human questions, one at a time.** If analysis succeeds, Orch asks
     each question from the analysis one at a time (`[N/total]`, with
     `[S]` to skip/mark unknown and `[Q]` to cancel outright). A skipped
     question is preserved as a remaining uncertainty rather than guessed
     at. Answers are kept as structured question/answer records, never
     concatenated into prose (see `src/orch/project_profile.py`'s
     `HumanAnswer`).
  4. **Final review and approval.** Orch builds a proposed, provider-
     independent `ProjectProfile` (see `src/orch/project_profile.py`) from
     the analysis, the human answers, and Orch's current global permission
     defaults, and shows a concise review screen: name, purpose, type,
     languages/frameworks, proposed test/build/run commands (still
     proposals only -- **nothing is ever executed**), a permissions
     summary, and remaining uncertainties. You choose:
     - **`[Y]` Yes** -- approve and finalize.
     - **`[E]` Edit** -- change the project name, purpose, test/build/run
       commands, remaining uncertainties, or project-specific rules
       through a small numbered menu (see `src/orch/interactive_init.py`),
       then see the review again. The permission policy itself is never
       editable here -- an initialization can only ever reflect Orch's
       current global safety policy, never weaken it.
     - **`[N]` Cancel** -- stop immediately; the target project is left
       completely untouched and nothing is registered.
  5. **Finalization (only after `[Y]`).** Orch stages all `.orch/` content
     in memory, writes it to a disposable staging directory, and only then
     atomically moves it into place as `.orch/` (see
     `src/orch/project_finalize.py`) -- so a failure partway through never
     leaves a half-written profile behind. Only after `.orch/` exists on
     disk does Orch add the project to its global registry
     (`src/orch/project_registry.py`). If registration itself then fails,
     `.orch/` is left in place (it is a valid profile) and `orch init`
     reports a distinct partial-completion state rather than silently
     discarding it or destroying the profile.

  **Self-repository safety:** when the target is confidently detected as
  Orch's own source checkout (see "Self-hosting safety" below), steps 1-2
  still run (useful for testing the analyzer against Orch's own code), but
  Orch never proceeds past that point -- no questions are asked, no
  `.orch/` is created, and Orch is never registered as a managed project.

  **Exit codes:** `0` for a successful finalized initialization, or for a
  self-repository run where analysis succeeded but finalization was
  correctly blocked; `1` for a general failure (invalid input, every
  configured analyzer failed, or `.orch/` could not be written); `2` if
  you cancelled during questions or the final review; `3` if `.orch/` was
  created but registering the project afterward failed.

  `orch init` still does not implement autonomous project execution --
  see "Not yet implemented" below.
- `orch projects` lists projects Orch already knows about, from its global
  project registry (`src/orch/project_registry.py`). Projects are added to
  this registry only by a completed, approved `orch init` run.

## Project snapshot

Before Orch ever sends anything to an AI worker, it can build a read-only,
compact **snapshot** of an arbitrary existing project: a bounded directory
tree, detected documentation/AI-instruction/build-config files, likely
source and test directories, selected text file contents, and (if present)
read-only Git metadata such as branch and clean/dirty status.

The snapshot builder never modifies the target project. It automatically
excludes VCS, dependency, and build-output directories (e.g. `.git/`,
`node_modules/`, `.venv/`), and it never reads the contents of files that
look like secrets (e.g. `.env`, `*.pem`, `*.key`, private SSH keys) —
those are reported as excluded rather than read. Binary/media/archive
files are never included as text. See `src/orch/project_snapshot.py` and
`tests/test_project_snapshot.py`.

This is inspection only; the snapshot never executes anything or leaves
the project directory.

## AI providers

Orch is provider-agnostic: `src/orch/providers/base.py` defines a small
`ProjectAnalyzer` interface (availability check, structured analysis
request/response, and a handful of controlled outcome statuses --
success, unavailable, usage-limited, auth-required, invalid response,
billing-uncertain, failed). Two providers implement it today:

- **Claude Code** (`src/orch/providers/claude.py`), Orch's default
  analyzer, invoked non-interactively through the local `claude` CLI using
  the user's existing subscription session — never the Anthropic API.
- **Codex** (`src/orch/providers/codex.py`), Orch's subscription-backed
  fallback analyzer, invoked non-interactively through `codex exec` using
  the user's existing ChatGPT-subscription-backed Codex session — never
  the OpenAI API. Before every analysis call, Orch runs `codex doctor
  --json` as a safety preflight and refuses to invoke Codex at all unless
  it can confidently confirm ChatGPT-mode credentials (not an API key) and
  a default `openai` model provider (not e.g. an Amazon Bedrock
  configuration) — see the module docstring in `src/orch/providers/codex.py`
  for exactly what this can and cannot guarantee.

  **Being signed in with ChatGPT is not, by itself, proof that a Codex
  request stays within your subscription's included usage** — a ChatGPT
  plan can also draw on purchased/flexible credits or an auto-top-up you
  enabled, with no API key involved at all. `orch.billing.BillingCategory`
  makes this distinction explicit (`INCLUDED_SUBSCRIPTION_USAGE` vs.
  `PAID_API_USAGE` / `PAID_CREDIT_USAGE` / `AUTOMATIC_CREDIT_PURCHASE` /
  `OTHER_PAID_PROVIDER_USAGE`). As of the installed codex-cli (0.151.0),
  there is no machine-readable signal that confirms which category the
  next request would fall into, so in Orch's default strict mode
  (`subscription_only: true`, `allow_paid_fallback: false`) Codex refuses
  to run at all in that case — returning `BILLING_UNCERTAIN` — rather than
  risk an unverified charge. `billing.allow_paid_fallback` (default
  `false`) is the explicit, user-controlled opt-in to proceed anyway; Orch
  never flips it automatically.

Neither is a permanent hard dependency of Orch's architecture --
`orch.providers.PROVIDERS` is the one place mapping a provider name to an
implementation, and `orch.config.load_config` (backed by
`config/global.yaml`'s `providers` section) decides the default/fallback
order at runtime. `orch.providers.router.AnalyzerRouter` runs a request
through that chain generically: on success it stops; on
`INVALID_RESPONSE` it retries the same provider once before moving on; on
any other failure it moves to the next provider immediately; if every
provider fails, it builds a durable `PendingAnalysis` record (see
`orch.pending_analysis`) instead of just giving up.

The project snapshot is serialized and sent as explicitly untrusted data,
clearly delimited from Orch's own trusted instructions, so that content
inside the target project (a malicious README or CLAUDE.md, for example)
cannot be mistaken for a directive to either analyzer. See
`tests/test_provider_claude.py` and `tests/test_provider_codex.py` for the
behavior this is expected to uphold, including prompt-injection regression
tests, and `tests/test_provider_router.py` for the selection/failover
behavior described above.

## Permission philosophy

> Automate execution. Escalate consequential decisions.

Every action Orch might take is classified as one of:

- **AUTOMATIC** — safe, reversible, routine actions performed without asking.
- **HUMAN_APPROVAL_REQUIRED** — consequential, costly, remote, or
  production-affecting actions that pause for a human to approve.
- **DENIED** — explicitly disallowed actions.

By default, routine work inside the registered project root (reading,
searching, creating, and editing files, running local dev commands, tests,
builds, linters, and local Git operations) is automatic. Anything bulk or
destructive, anything that touches a remote system, anything that could
spend money, anything production-related, and anything outside the
registered project root requires human approval. See
`src/permissions.py` for the implementation and `config/global.yaml` for the
declarative policy summary.

Orch also never silently falls back to paid API usage — see the `billing`
section of `config/global.yaml`.

### Self-hosting safety

**Orch may inspect itself read-only for testing, but autonomous
self-modification is blocked by default.** When `orch init`'s target is
confidently detected as Orch's own source repository (`orch init .` run
from inside this checkout, for example), the read-only local snapshot and
AI analysis still run -- useful for testing the analyzer against Orch's own
code -- but `orch init` stops there: it never asks initialization
questions, never creates `.orch/`, and never registers Orch as a managed
project. Future autonomous *execution* commands (e.g. `orch start` — not
implemented yet) must likewise refuse by default when the target project
is Orch's own running source checkout. `src/orch/self_repository.py`
provides the reusable `is_orch_source_repository()` check both `orch init`
and those future commands rely on: it identifies Orch's own source tree by
confirming a nearby `pyproject.toml` genuinely describes the code currently
running (never by hard-coding a username or an absolute developer-machine
path), and returns `False` rather than guessing when that can't be
confidently determined. An explicit opt-in flag for intentional
self-hosting is future work, to be added alongside the autonomous
execution command it protects.

## The `.orch/` project profile

Once a human approves the final review screen, `orch init` creates:

```
<project>/.orch/
    project.yaml   # machine-readable project profile (commit-friendly)
    context.md     # human/AI-readable project summary (commit-friendly)
    rules.md       # project-specific Orch guidance (commit-friendly)
    .gitignore     # ignores state/ and logs/ only
    state/         # local runtime state (not commit-friendly, gitignored)
    logs/          # local logs (not commit-friendly, gitignored)
```

`project.yaml`, `context.md`, and `rules.md` are meant to be committed to
the target project's own repository; `.orch/.gitignore` keeps `state/` and
`logs/` out of version control without ever touching the target project's
own root `.gitignore`. None of these files ever contain secrets, API keys,
raw environment variables, or the full raw project snapshot -- only what
was shown on the final review screen. `rules.md` always states that
project-specific rules may further restrict Orch's behavior but can never
weaken Orch's global safety or approval policy; project-provided text
(README.md, CLAUDE.md, AGENTS.md, source comments) is recorded in
`context.md` as clearly-labeled, untrusted project context, never
auto-promoted into an authoritative rule. See `src/orch/project_profile.py`
and `src/orch/project_finalize.py`.

## Not yet implemented

`orch init` completes project onboarding, but Orch does not yet
autonomously act on a registered project. In particular, none of the
following exist yet: `orch start`, an autonomous project-manager loop,
coding workers, a shell execution engine for autonomous work, persistent
Claude/Codex coding sessions, automatic test/build execution on managed
projects, Git commit/push automation, `orch reinit`, a background provider
scheduler, a web dashboard, VM management, deployment, or any financial or
trading actions. `orch init` never executes a command any analysis
proposes, and an initialized project's `project.yaml` commands remain
proposals reviewed (and optionally edited) by a human, not something Orch
has run.

## Requirements

- Python 3.13+

## Setup

```
python -m pip install -e ".[dev]"
```

## Running tests

```
python -m pytest
```
