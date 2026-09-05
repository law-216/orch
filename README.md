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
snapshot layer, a global project registry, a complete `orch init`
onboarding flow: local validation/preview, read-only AI project analysis
with automatic provider selection/failover across two providers -- Claude
Code (primary) and Codex (subscription-backed fallback) -- a one-at-a-time
human question flow, a final human-reviewed project profile, and (only on
explicit approval) `.orch/` project-profile generation and global project
registration -- and now `orch plan`, which turns a plain-language task goal
into a read-only, structured, deterministically-permission-classified task
plan for an already-initialized project, plus a bounded manager/worker
orchestration loop and a local `orch ui` web dashboard (read-only project/
roadmap visibility, plus human-question/approval/resume actions on an
already-started roadmap -- see "Web UI" below). There is still no automatic
background resume of blocked analysis/planning work, and no starting or
resuming a project/roadmap from the web UI itself yet -- see "Not yet
implemented" below.

## Command line

Installing Orch (see Setup below) exposes an `orch` console command:

```
orch --help
orch init [PATH]
orch projects
orch plan "GOAL"
orch plan PATH "GOAL"
orch ui [--host 127.0.0.1] [--port 8765] [--no-browser]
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
- `orch plan "GOAL"` (or `orch plan PATH "GOAL"` for a project other than
  the current directory) creates a **read-only task plan** for an
  already-initialized project -- see "Task planning" below. It does not
  run `orch init` automatically: if the target has no `.orch/project.yaml`
  yet, `orch plan` explains that clearly and exits, rather than guessing
  or initializing on your behalf.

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
  `OTHER_PAID_PROVIDER_USAGE`). `orch.providers.codex_account` implements a
  supported, read-only preflight for this: it launches `codex app-server
  --stdio` (a real, documented JSON-RPC interface — confirmed against the
  schema the installed binary itself generates, not documentation) and
  issues exactly `initialize` → `account/read` → `account/rateLimits/read`
  — never `thread/start`/`turn/start`/`codex exec`/any model-invoking
  call. This lets Orch positively identify ChatGPT auth vs. an API key,
  the account's plan type, and every reported rate-limit bucket's
  `usedPercent`/`rateLimitReachedType`/`spendControlReached` state.
  Purchased/flexible credits (and earned `rateLimitResetCredits`, which
  Orch never confuses with them) are never themselves treated as a green
  or red light — OpenAI's documented order is included usage first,
  credits only after — so Orch decides purely from whether every reported
  included-usage bucket looks healthy.

  Orch still fails closed whenever bucket applicability or state is
  ambiguous: if Codex exposes more than one rate-limit bucket (it does,
  as of codex-cli 0.151.0 — a real ChatGPT-authenticated install can
  report both a `codex` bucket and an additional `base_model_inference`
  bucket) with no supported way to know which one a given call would
  actually draw from, Orch requires **every** reported bucket to be
  unambiguously healthy before proceeding, rather than guess. On the
  machine this was verified against, the `codex` bucket itself is fully
  healthy, but the additional bucket reports `spendControlReached: null`
  (the schema's own documented meaning: "unavailable", not "not
  reached") — so Orch still returns `BILLING_UNCERTAIN` there today. This
  is an **upstream observability gap in the currently installed Codex
  CLI**, not a limitation of Orch's orchestration logic: the preflight,
  transport, and conservative decision rule are fully implemented and
  tested (`tests/test_codex_account.py`); the day a released Codex CLI
  reports that field unambiguously for every bucket Orch checks, the exact
  same code proceeds automatically, no further change required. In Orch's
  default strict mode (`subscription_only: true`, `allow_paid_fallback:
  false`) any remaining ambiguity means Codex refuses to run at all —
  returning `BILLING_UNCERTAIN` — rather than risk an unverified charge.
  `billing.allow_paid_fallback` (default `false`) is the explicit,
  user-controlled opt-in to proceed anyway; Orch never flips it
  automatically.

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
project. `orch start` (see "Execution foundation" below) likewise refuses
by default when the target project is Orch's own running source checkout.
`src/orch/self_repository.py` provides the reusable
`is_orch_source_repository()` check both `orch init` and `orch start` rely
on: it identifies Orch's own source tree by confirming a nearby
`pyproject.toml` genuinely describes the code currently running (never by
hard-coding a username or an absolute developer-machine path), and returns
`False` rather than guessing when that can't be confidently determined. An
explicit opt-in flag for intentional self-hosting is future work.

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

## Task planning (`orch plan`)

Once a project is initialized, `orch plan "GOAL"` turns a plain-language
task goal into a **read-only** task plan -- it never edits, creates, or
deletes a project file, never runs a proposed command, and never pushes,
deploys, or performs a financial action. There is no execution engine yet;
planning and doing are deliberately separate milestones.

Conceptually:

```
initialized project (.orch/project.yaml, loaded via orch.project_loader)
    -> your goal
    -> fresh, bounded ProjectSnapshot (rebuilt every run, never the stale
       snapshot from orch init)
    -> AI structured planning (same Claude/Codex provider chain, fallback,
       and billing safeguards as orch init)
    -> deterministic Orch permission classification
    -> local plan state saved under .orch/state/plans/
    -> friendly plan preview
```

The AI produces a provider-independent `ProjectPlan`
(`src/orch/plan_model.py`): a summary, an ordered list of `PlanStep`s (each
with a `proposed_action_type`, optional `target_paths`, and an optional
`command_spec`), files likely affected, assumptions, uncertainties,
questions, and a verification strategy. A step's `proposed_action_type`
must be one of Orch's known `ActionType` values (`src/orch/permissions.py`)
-- an unrecognized value fails validation outright rather than being
treated as safe.

**ProjectPlan schema v2 (current):** every new plan is schema v2. Instead
of a raw, free-text `proposed_command` string, a step whose action
genuinely requires running a command (`run_tests`, `run_build`,
`run_linter`, `run_command`, `install_dependency` -- the single,
provider-independent `COMMAND_BEARING_ACTION_TYPES` set) must carry a
structured `command_spec`: a shell-free argument vector (`argv`), a
project-relative working directory (`cwd`), and a descriptive `purpose`
(`src/orch/command_spec.py`). No shell syntax (`|`, `&&`, `$(...)`, `*`,
etc.) has any special meaning inside `argv` -- each entry is a literal
argument, never shell-interpreted -- and providers are explicitly told
never to wrap a command in `powershell -Command`/`cmd /c`/`bash -c` to
regain shell behavior. A non-command-bearing action type (including
`git_push`, `git_commit`, `deploy`, and other consequential actions that
are not literally "run a command") must have `command_spec = null`; those
actions get their normal permission classification but no execution
contract of any kind yet -- see "Execution foundation" below for why they
are deliberately not force-fit into `CommandSpec`. Plans saved under the
older schema v1 (`proposed_command: string | null`) remain permanently
loadable for historical display (`orch.plan_model.parse_project_plan_v1`)
but are never silently upgraded, and a v1 plan with any command-bearing
step can never become execution-eligible -- see below.

**The AI never decides permissions.** `proposed_action_type` is a
proposal; whether a step ends up AUTOMATIC, requires human approval, or is
DENIED is decided entirely afterward by Orch's own `PermissionEngine` --
the exact same policy `orch init` records in `project.yaml`, unmodified
(`src/orch/plan_permissions.py`). A plan to "deploy this to production" is
perfectly valid to *create*; the resulting `deploy`/`git_push` steps are
simply classified as requiring human approval, same as any other
consequential action. Project-specific rules (`project.yaml`'s
`project_rules`) may only narrow what the AI is asked to propose -- they
have no code path into classification, so they can never weaken it.

Trust hierarchy inside the planning prompt (highest to lowest): Orch's own
security rules, your direct goal (trusted intent, never a permission
grant), the project's already human-reviewed metadata, the project's
restrictive-only rules, and finally the fresh project snapshot -- treated
as untrusted third-party content, exactly like `orch init`'s analysis
prompt, so nothing in a README or source file can talk its way into an
automatic classification.

A successful plan is saved to
`.orch/state/plans/<plan-id>.json` (already gitignored, like everything
under `.orch/state/`) with enough metadata for execution: the goal,
timestamp, provider used, the structured plan, Orch's permission
classifications, and a deterministic content fingerprint of the snapshot
it was built from (`src/orch/snapshot_fingerprint.py`) -- what `orch
start` (see below) compares against a fresh fingerprint to detect that a
project has changed since it was planned, before ever acting on a saved
plan. If every configured provider fails, no plan is saved, and Orch says
so plainly.

### Execution foundation

Beneath `orch start` (below), Orch has the read-only contracts, state
model, and eligibility checks its first executor is built on: strict
`.orch/state/plans/` loading and discovery, version-aware across both
schema v1 and v2 (`src/orch/plan_loader.py`); `ExecutionPreflight`
(`src/orch/execution_preflight.py`), which compares a saved plan's
fingerprint against a fresh one, reclassifies its permissions against
Orch's *current* policy (a more-restrictive result always wins over what
was recorded at planning time), fails closed if the project has any
human-defined `project_rules` in effect, and checks command-schema
readiness (version-aware): a v1 plan with any command-bearing step is
always blocked (`proposed_command` has no execution-safe contract, so
re-planning under v2 is the only way to clear it), while a v2 plan's
command-bearing steps are already structurally guaranteed safe by strict
parsing -- the one thing preflight still has to check for v2 is whether
each `command_spec.cwd` actually resolves inside the current project root
(catching a symlink/junction escape a syntax-only check can't see); and
fails closed if the plan has any unresolved `questions` left over from
planning -- Orch never decides those on the human's behalf, so the only
way to clear this blocker is to answer them and re-plan (this is separate
from, and does not apply to, the plan's own free-text `assumptions`/
`uncertainties`, which never block execution). Every blocker is exposed as
a structured `PreflightBlockerCode` (e.g. `REPLAN_REQUIRED_COMMAND_SCHEMA`,
`COMMAND_CWD_ESCAPES_PROJECT`, `UNRESOLVED_PLAN_QUESTIONS`) alongside
friendly text, so a future GUI never has to parse English to know what to
show. A `RunRecord`/`RunStepState` state machine with centralized
valid-transition tables (`src/orch/run_model.py`), only ever built from an
eligible preflight (`src/orch/run_creation.py`, which copies an
already-validated v2 `command_spec` verbatim into the run -- never
derived, tokenized, or reinterpreted) and persisted under
`.orch/state/runs/` (`src/orch/run_state.py`, `src/orch/run_loader.py`); a
structured `ApprovalRequest` model, exactly bound to one run/plan/step/
action-type/target-set (and `CommandSpec`, where applicable), that
`orch approve`/`orch reject`/`orch resume` act on and a future GUI can
render directly (`src/orch/approval_model.py`); and a `ChangeSet`/`FileChange` contract
and deterministic validator (`src/orch/change_set.py`,
`src/orch/change_set_validator.py`) that every mutation `orch start`
applies must pass first.

### `orch start` -- Orch's first controlled executor

```
orch start PLAN_ID
orch start PATH PLAN_ID
```

Executes a previously-saved plan (see `orch plan` above) -- the first
Orch command that can actually change a project or run a command
(`src/orch/executor.py`). It is deliberately narrow:

- **Schema**: only a `ProjectPlan` schema v2 plan can start; a v1 plan is
  always refused (re-plan it first).
- **Unresolved questions block execution**: a plan with any outstanding
  `questions` from planning is refused before anything runs -- Orch never
  answers them on the human's behalf; answer them and re-plan first.
- **Supported actions only**: `read_file`, `create_file`, `edit_file`,
  `delete_file`, `run_tests`, `run_build`, `run_linter`. A plan containing
  `run_command`, `install_dependency`, or any other action type (git
  operations, deployment, financial actions, etc.) is refused before any
  mutation -- never silently skipped or reinterpreted as a shell command.
  These are deliberately deferred to a later milestone.
- **A step requiring human approval durably pauses the run, never
  auto-approves it.** If a step's CURRENT permission classification is
  `HUMAN_APPROVAL_REQUIRED`, `orch start` executes every automatic
  predecessor and then durably pauses (`WAITING_FOR_APPROVAL`) at that
  step, creating a structured `ApprovalRequest` and returning control to
  the human -- see "`orch approve`/`orch reject`/`orch resume`" below.
  It never guesses, never proceeds without an explicit decision, and
  never treats a `DENIED` step this way (that always refuses outright,
  before any mutation).
- **Self-modification blocked**: `orch start` refuses to execute against
  Orch's own source repository, exactly like `orch init`'s equivalent
  safeguard.
- **One active execution per project.** Before creating any `RunRecord` or
  touching a project file, `orch start` atomically acquires a project-local
  execution lock (`.orch/state/locks/execution.json`,
  `src/orch/execution_lock.py`) using an OS-level exclusive-create -- never
  a separate "check, then write" that a second concurrent `orch start`
  could race. A second `orch start` against the same project while the
  lock is held is refused outright (`PROJECT_EXECUTION_LOCKED`, naming the
  owning run) before any provider call, `RunRecord`, or mutation. The lock
  is released once the run finishes (success, handled failure, or
  cancellation) -- see `orch recover` below for what happens if the
  process is killed before that can happen.
- **The AI never writes a file or runs a command.** For a mutating step,
  Claude (then Codex as fallback, same subscription-only/billing-safety
  policy as `orch plan`) is asked for a strictly-scoped `ChangeSet` --
  bounded, read-only file context in, a `ChangeSet` JSON object out, no
  filesystem/command tool access (`src/orch/providers/change_generation.py`).
  Orch validates it (`orch.change_set_validator`) before writing anything,
  backs up every affected file's exact original bytes under
  `.orch/state/run-artifacts/<run_id>/backups/`, and only then applies it
  atomically (`src/orch/file_application.py`). A command step's
  `CommandSpec` was already produced and validated at planning time --
  `orch start` executes it directly and exclusively via `subprocess`,
  always `shell=False`, argv as a literal list, never a shell string
  (`src/orch/command_execution.py`).
- **Rollback on failure/cancellation**: if a later step fails (validation,
  a failed apply, a non-zero/timed-out command) or the run is
  cancelled (Ctrl-C), every file Orch itself changed during that run is
  restored to its exact original bytes, in reverse order, before `orch
  start` returns. Rollback only ever undoes Orch's own successful
  mutations -- it never overwrites a file an external process changed
  concurrently, and it cannot undo an arbitrary side effect of a command
  a test/build step itself ran.
- **Time-of-check/time-of-use safety**: the project's fingerprint is
  re-checked immediately before every mutating or command step (not just
  once at the start) against an "expected" fingerprint that Orch's own
  successful edits advance -- an external change between two steps stops
  the run before the next step touches anything.
- **Subprocesses are not sandboxed.** `shell=False` and a revalidated,
  in-project working directory prevent shell-injection and cwd-escape --
  they do not confine what the launched process itself can do with the
  current user's OS permissions. This milestone is for projects a human
  has chosen to run on their own machine, not an isolation boundary.

### `orch recover` -- crash recovery

```
orch recover RUN_ID
orch recover PROJECT_PATH RUN_ID
```

`orch start` already handles every IN-PROCESS failure mode (a failed
step, Ctrl-C) by rolling back its own applied changes before returning.
What it cannot handle is the process itself being killed -- a hard crash,
a closed terminal, a power loss -- mid-execution. `orch recover`
(`src/orch/crash_recovery.py`) is what makes THAT recoverable, using
exactly the durable pre-mutation journal and exact-byte backups `orch
start` already wrote before touching any project file:

- **Never reruns the plan.** Recovery never calls Claude or Codex, never
  generates another `ChangeSet`, and never executes a `CommandSpec` --
  it is exclusively about making the project's filesystem state safe
  again, never about resuming plan work.
- **A `RUNNING` `RunRecord` does not mean crashed -- it might mean an
  `orch start` is still healthily in progress.** Before treating a run
  as recoverable, Orch checks whether the process recorded on the
  execution lock (`process_id`, and `host` if set) is still alive
  (`src/orch/process_liveness.py`) -- non-destructively (no signal is
  sent on POSIX; a read-only query handle is used on Windows, never a
  termination-capable one). If that process is still alive, or its
  liveness cannot be confidently determined (permission denied, a
  different host, an unexpected error), recovery refuses OUTRIGHT --
  nothing is read from or written to any project file, the `RunRecord`
  is untouched, and the execution lock is untouched. The AGE of the lock
  is never used as evidence of a crash. A lock recorded on a different
  machine's hostname -- OR one whose `host` is missing entirely (the
  recording process could not determine its own hostname) -- can
  currently only be resolved by a human; a missing `host` is
  deliberately never treated as "assume this machine," because a
  project can live on shared/removable/networked storage accessed from
  more than one machine, and matching a `None` host against this
  machine's own PID namespace could produce a false DEAD verdict from a
  coincidentally-reused PID on a completely different machine. A PID
  can, in principle, eventually be reused by an unrelated process even
  on the SAME machine; Orch has no way to fully rule this out yet, and
  any ambiguity here always resolves toward refusing recovery, never
  toward proceeding.
- **A MISSING or mismatched execution lock is not treated as crash
  evidence either.** `RunRecord.status` alone (e.g. `RUNNING`) never
  proves a crash. Automatic recovery of anything still unresolved
  requires a lock that actually matches the run being recovered
  (`lock.run_id == run_id`) with a proven-dead owner; a project whose
  lock is missing entirely, or currently held by a DIFFERENT run,
  refuses outright (`NO_MATCHING_EXECUTION_LOCK` /
  `PROJECT_OWNED_BY_ANOTHER_EXECUTION`) rather than guess -- and the
  other run's lock, if any, is never touched. A `SUCCEEDED` run is the
  one exception: it never has anything to write regardless, so a
  `SUCCEEDED` run with no lock at all simply reports nothing needed,
  without requiring any ownership evidence.
- **A normal (in-process) rollback failure leaves the project locked
  exactly like a hard crash would.** `orch start`'s own execution lock
  release is conditional, not unconditional: if a run fails or is
  cancelled and its own in-process rollback does not fully complete
  (some `FileChangeRecord` is left `RollbackStatus.FAILED`), the lock is
  deliberately retained -- a subsequent `orch start` still refuses
  (`PROJECT_EXECUTION_LOCKED`) until `orch recover` resolves it, the same
  as after a real crash. A successful run, and a failure/cancellation
  whose rollback DID fully complete, still release the lock immediately.
- **Only one `orch recover` operates on a project at a time.** A second,
  independent atomic lock (`.orch/state/locks/recovery.json`,
  `src/orch/recovery_claim.py` -- deliberately not sharing code with the
  execution lock) serializes recovery attempts themselves. A concurrent
  `orch recover` refuses (`RECOVERY_ALREADY_IN_PROGRESS`) while another
  is genuinely active; if a PRIOR recovery attempt itself crashed, the
  same liveness discipline applies to reclaim it -- only once ITS owning
  process is proven dead, never merely because its claim looks old.
- **An interrupted external command blocks automatic file recovery for
  the whole run.** If Orch was hard-killed while a `run_tests`/
  `run_build`/`run_linter` step's subprocess was active, that child
  process may still be running (and touching project files)
  independently of Orch's own process -- this milestone does not yet
  persist a durably-checkable child-process identity, so it cannot prove
  the child has stopped. Rather than invent a false guarantee, recovery
  reports every applied file from that run as needing manual attention
  and leaves the execution lock in place, without reading, hashing, or
  restoring any of them.
- **Only restores a file when Orch can prove it is still safe to.** For
  every file Orch applied, recovery re-hashes the file's CURRENT content
  and compares it against what Orch itself wrote (`after_hash`) and the
  original (`pre_change_hash`) before touching anything -- see
  `src/orch/crash_recovery.py`'s module docstring for the exact rule
  applied uniformly to created/edited/deleted files. A backup is only
  ever trusted after its own integrity is verified (inside the run's own
  backup directory, not a symlink, hashes to `pre_change_hash`).
- **A user's post-crash edit is never knowingly overwritten.** If a
  file's current content matches neither what Orch wrote nor the
  original, something else touched it since the crash -- recovery leaves
  it exactly alone and reports it as needing manual attention, instead of
  guessing.
- **Idempotent and interruptible.** `orch recover` is safe to run more
  than once, and safe to interrupt itself -- every decision is re-derived
  from the current file content plus the durable journal, and state is
  persisted after each individual file, not batched to the end.
- **Incomplete recovery blocks another `orch start`.** The SAME execution
  lock `orch start` uses is only released once recovery has nothing left
  requiring manual attention (or, for a run that was already terminal --
  e.g. `SUCCEEDED`, or already fully rolled back -- once any merely-stale
  lock is safely reconciled without touching a single project file). A
  `SUCCEEDED` run's changes are never rolled back just because `orch
  recover` was run against it.
- **What this does not cover.** A test/build/lint command a step ran
  before the crash may already have caused its own external side effects
  (writing other files, network calls, anything the launched process
  itself did) -- recovery only ever reconciles Orch's own `ChangeSet`
  file mutations, never a command's side effects, and never proves a
  launched child process has actually stopped (see above).

### `orch approve` / `orch reject` / `orch resume` -- human approval + durable pause

```
orch approve RUN_ID [--note "..."]
orch reject RUN_ID [--note "..."]
orch resume RUN_ID
```

A step whose CURRENT permission classification is `HUMAN_APPROVAL_REQUIRED`
no longer refuses `orch start` outright -- automatic predecessor steps
execute normally, and the run durably PAUSES (`RunStatus.WAITING_FOR_APPROVAL`)
at the first such step, exactly like a real crash would look on disk,
except this one is intentional (`src/orch/executor.py`,
`src/orch/approval_model.py`).

The mechanism exists now; what triggers it is still narrow. The executor
only ever supports `read_file`/`create_file`/`edit_file`/`delete_file`/
`run_tests`/`run_build`/`run_linter` (see "Not yet implemented" below),
and today's default `PermissionEngine` policy does not classify any of
those as `HUMAN_APPROVAL_REQUIRED` in ordinary use -- a target path
outside the project root is the one realistic way to hit it today, and
that also fails `ChangeSet` validation regardless of approval, so it is
not a useful demonstration of a step that can actually succeed once
approved. No artificial trigger was added just to exercise this feature;
tests instead inject a custom `action_policy` to exercise the full
pause/approve/resume cycle. A future milestone that adds executor support
for a genuinely consequential action type (Git push, deployment, a cloud
infrastructure change) is what will make `HUMAN_APPROVAL_REQUIRED` common
in practice -- an unsupported action type stays refused outright
regardless of approval, never silently made executable by it:

- **Approval is never permission escalation.** An `ApprovalRequest` is
  bound EXACTLY to one run/plan/step/action-type/target-set (and
  `CommandSpec`, where applicable) -- it can satisfy `HUMAN_APPROVAL_REQUIRED`
  for that EXACT step and nothing else. It can never convert a `DENIED`
  step into an allowed one, make an executor-unsupported action type
  supported, authorize a changed step/targets/command, or bypass path
  safety, project rules, billing safeguards, self-repository protection,
  or current permission recomputation.
- **`orch approve`/`orch reject` never execute anything.** They only
  durably record the human's decision (`orch.run_model.decide_approval`)
  -- a step never starts editing files or running commands just because
  it was approved. Both are idempotent: repeating the SAME decision is a
  harmless no-op; a decision, once `APPROVED` or `REJECTED`, is final and
  can never flip via a later opposite command.
- **`orch reject`** rolls back this run's own prior Orch-applied file
  changes (reusing the same rollback machinery as a normal failed run)
  and finalizes the run as `CANCELLED`. If that rollback cannot fully
  complete, the execution lock is deliberately left in place -- exactly
  like an incomplete rollback after a normal failure -- until `orch
  recover` resolves it.
- **`orch resume` revalidates everything before touching anything**:
  project identity, self-repository safety, the approval's EXACT
  binding against the live plan step, whether the action type is still
  executor-supported, current project rules, the step's freshly
  recomputed permission (a prior approval can satisfy a step that is
  STILL `HUMAN_APPROVAL_REQUIRED`, or one that has since relaxed to
  `AUTOMATIC` -- but a newer `DENIED` always wins, never overridden by an
  old approval), and a durable PAUSE fingerprint captured right before
  the pause (deliberately distinct from the plan's original
  pre-execution fingerprint, since Orch's own predecessor steps may
  already have changed the project). If the project changed while
  waiting, resume refuses outright -- the human's change is never
  touched, and the approved step is never executed.
- **The project stays reserved while waiting.** The SAME execution lock
  `orch start` uses remains associated with the paused run for as long as
  it is `WAITING_FOR_APPROVAL` -- a second `orch start` still refuses. On
  `orch resume`, process ownership of that lock is atomically handed off
  to the resuming process (never a bare overwrite) under this project's
  shared operation claim (the SAME claim `orch recover` uses -- see
  above), which is also what stops two simultaneous `orch resume`
  attempts, or a resume and a recovery, from racing each other.
- **Exactly-once, multiple gates.** A resumed run continues from exactly
  the persisted step states -- an already-`SUCCEEDED` step never reruns,
  and the AI is never re-asked for a `ChangeSet` it already generated. If
  a LATER step also requires approval, a brand-new `ApprovalRequest` and
  pause checkpoint are created -- an earlier approval never satisfies a
  different step.
- **After a resumed run crashes, normal crash recovery applies.** Once
  `orch resume` reclaims execution and the run is back to `RUNNING`, a
  hard crash from that point on is recovered exactly like any other
  interrupted run -- there is no special, weaker recovery path for a
  previously-paused run. Conversely, `orch recover` itself is taught to
  recognize a coherent `WAITING_FOR_APPROVAL` pause (a valid pending/
  approved approval, a durable pause fingerprint, a matching execution
  lock) and reports "nothing to recover" without ever touching a file,
  the lock, or the `RunRecord` -- an intentional pause's owning process
  exiting normally is not a crash. A genuinely inconsistent
  `WAITING_FOR_APPROVAL` state (e.g. a `REJECTED` approval left behind by
  a crash mid-`orch reject`) is never mistaken for a clean pause; it
  falls through to the same liveness-gated crash-recovery path,
  unweakened.

### `orch orchestrate` -- bounded, automatic manager/worker orchestration

```
orch orchestrate "GOAL" [--max-iterations N]
orch orchestrate PATH "GOAL" [--max-iterations N]
orch orchestrate-resume SESSION_ID
orch orchestrate-resume PATH SESSION_ID
orch orchestrate-answer SESSION_ID --answer "..." [--answer "..." ...]
orch orchestrate-answer PATH SESSION_ID --answer "..." [--answer "..." ...]
```

Automatic manager -> worker -> execution -> manager mediation
(`src/orch/orchestrator.py`, `orch.manager_decision`, `orch.worker_task`,
`orch.worker_result`, `orch.orchestration_session`,
`orch.providers.manager_base`, `orch.providers.openai_manager`), now
BOUNDED and REPEATED, not limited to one cycle:

    high-level goal
        -> manager decides the next bounded task (or that the goal is
           already complete, or that a human must clarify something, or
           that it cannot proceed)
        -> Orch derives a structured WorkerTask (never the manager's raw
           text concatenated into a prompt)
        -> Claude (the worker) proposes an implementation through the
           EXISTING task-planning pipeline -- the TRUE original human
           goal unchanged, the manager's decomposition as separate,
           explicitly lower-trust advisory context
        -> Orch validates/persists/executes through the EXISTING executor
           -- permissions, ChangeSet validation, the execution lock,
           approval gates, rollback: all unchanged and automatically
           enforced, on EVERY iteration
        -> Orch packages the REAL, OBSERVED result and sends it to the
           manager for evaluation
        -> IF the manager delegates ANOTHER task and budget remains:
           repeat (this is also how a failed iteration can be followed by
           a bounded repair attempt -- see below)
        -> otherwise: STOP

Default cap: **5 iterations** (`OrchestrationSession.max_iterations`,
overridable with `--max-iterations`, hard-capped at **20** regardless of
what is requested -- a manager can never raise its own budget). Every
delegated task that actually starts an iteration consumes exactly one,
whether it succeeds, fails-then-repairs, or is the goal's very first
step. Stop conditions: `GOAL_COMPLETE`, `NEEDS_HUMAN_INPUT`,
`CANNOT_PROCEED`, a pending human approval, a pending provider wait, the
iteration limit, an exact repeated task, an execution failure, or an
incomplete rollback. **No unbounded/infinite loop exists anywhere in this
design.**

- **The human goal always remains authoritative -- never blended with
  manager text, on ANY iteration.** `orch.orchestrator` passes the TRUE,
  original, human-provided goal straight to the planning pipeline's
  `goal` parameter, byte-for-byte unchanged, every time. The manager's
  `objective`/`instructions`/`expected_outcome`/etc. -- AI-generated
  advisory content -- travel through a SEPARATE `advisory_decomposition`
  channel (`orch.providers.base.PlanRequest.advisory_decomposition`),
  rendered in its own explicitly-advisory prompt block: it may help
  decompose the human goal, but can never override it, expand scope,
  bypass permission/approval/billing checks, authorize outside-project
  access, authorize modifying Orch's own source, or turn a `DENIED`
  action into an allowed one. `orch.manager_decision.parse_manager_decision`
  bounds every manager-generated free-text field (length and
  list-item-count caps) so a runaway response can never balloon a
  persisted `WorkerTask` or a future prompt.
- **Human answers are a THIRD, equally authoritative channel.** `orch
  orchestrate-answer SESSION_ID --answer "..."` durably records a human's
  answer(s) to a `NEEDS_HUMAN_INPUT` question as
  `orch.project_profile.HumanAnswer` entries (never injected into the
  original goal) -- pure state recording, exactly like `orch approve`,
  never executes anything itself. `orch orchestrate-resume` then passes
  them to the manager in their own trusted-but-not-permission-granting
  prompt block: a human answer can direct the manager, exactly like the
  original goal, but still cannot expand a permission, bypass approval or
  billing, or authorize self-modification.
- **Bounded autonomous repair, not a hidden repair engine.** If an
  iteration's execution FAILS and rollback COMPLETES, the manager still
  receives the real, observed failure and MAY delegate another attempt --
  this is allowed, and IS the bounded loop itself, not a separate
  mechanism: every repair attempt is explicit in session history, consumes
  an iteration, and passes all normal planning/execution safety. If
  rollback is INCOMPLETE, the manager is never even asked --
  `ROLLBACK_INCOMPLETE` stops the session immediately and the project
  stays execution-locked/recovery-required.
- **Repeated identical task protection.** An exact structural repeat of
  the previous iteration's task (same objective/instructions/expected
  outcome/constraints) stops the session at `DUPLICATE_TASK_DETECTED`
  rather than burning further iterations on a stuck manager -- exact
  comparison only, deliberately never semantic/embedding similarity.
- **Provider usage limits pause, never spend paid usage.** If the manager
  or worker reports `USAGE_LIMITED`/`BILLING_UNCERTAIN`/`AUTH_REQUIRED`/
  `UNAVAILABLE`, the session durably pauses at `WAITING_FOR_PROVIDER`
  (never silently converted into a generic failure, and never an excuse to
  fall back to paid usage -- no such code path exists). A malformed
  response (`INVALID_RESPONSE`) is different: never auto-retried, a hard
  stop like any other invalid-schema failure.
- **Approval pauses integrate with `orch orchestrate-resume`.** If
  delegated work reaches `WAITING_FOR_APPROVAL`, the manager is never
  called; a human resolves it via the EXISTING `orch approve`/`orch
  reject`/`orch resume` commands (unchanged), then `orch orchestrate-resume`
  continues the loop -- inspecting the now-resolved `RunRecord`, building
  the execution summary, and sending it to the manager, WITHOUT ever
  repeating the worker/planning/execution for that iteration.
- **Exactly-once stages, durable crash safety.** Each iteration's progress
  is tracked via an explicit `orch.orchestration_session.IterationRecord`
  stage (`DELEGATED` -> `WORKER_TASK_CREATED` -> `WORKER_COMPLETED` ->
  `RUN_STARTED` -> `RUN_TERMINAL`/`RUN_WAITING_FOR_APPROVAL` ->
  `EVALUATED`), persisted before every advance. A driver-process crash at
  any point leaves the session resumable from exactly where it stopped --
  `orch orchestrate-resume` never re-asks the worker for an
  already-produced plan and never re-executes an already-run plan
  (`orch.executor.start_run`'s own execution-lock exclusivity additionally
  guarantees a crash mid-execution can never be double-executed by a
  retry).
- **Orch's observed state is authoritative, every iteration.** The
  session's final status is always derived from Orch's own observation of
  what actually happened -- never from what the manager merely claims. A
  manager saying `GOAL_COMPLETE` after a failed final iteration still
  yields `EXECUTION_FAILED`, never a false success.
- **One active orchestration driver at a time.** `orch orchestrate-resume`/
  `orch orchestrate-answer` (and a fresh `orch orchestrate`, for the rare
  case it starts at the exact moment another control operation is active)
  share the SAME project-wide operation claim `orch recover`/`orch
  approve`/`orch reject`/`orch resume` already use -- a second concurrent
  resume attempt refuses cleanly; no duplicate manager/worker/execution
  call is ever possible.
- **Durable, GUI-ready state.** `orch.orchestration_session.OrchestrationSession`
  (manager decisions, worker tasks/results, iteration records, provider
  wait info, human answers, a bounded event history, provider-usage
  metadata) is saved under `.orch/state/orchestrations/<orchestration_id>.json`.
  Plans/runs remain referenced by ID (`.orch/state/plans/`,
  `.orch/state/runs/`), never duplicated inline.
- **The OpenAI/ChatGPT manager adapter still fails closed on billing.**
  `orch.providers.openai_manager.OpenAIManagerProvider` shares the exact
  same `orch.providers.codex_account.run_billing_preflight` (and its
  app-server account/rate-limit check -- see "AI providers" above) that
  `CodexAnalyzer` uses, so there is exactly one place that decides this
  for both roles. In Orch's default `subscription_only=True,
  allow_paid_fallback=False` mode, a real manager call still returns
  `BILLING_UNCERTAIN` on this machine, because the installed Codex CLI
  reports an ambiguous (`spendControlReached: null`) state on one of two
  reported rate-limit buckets, and Orch's conservative multi-bucket rule
  requires every bucket to be unambiguous before proceeding. This is a
  real, current, upstream observability limitation -- not a demonstration
  artifact and not an orchestration-logic gap -- automated tests exercise
  the bounded loop entirely with fake/scripted providers.
- **Unsupported executor actions remain unsupported.** Approval, resume,
  and now bounded iteration never make `run_command`/`install_dependency`
  or any other executor-unsupported action type executable -- the
  worker's proposed plan is still checked against the SAME narrow
  `EXECUTOR_SUPPORTED_ACTION_TYPES` every `orch start` call already
  enforces.

`orch orchestrate`/`orch orchestrate-resume`/`orch orchestrate-answer` do
not replace `orch plan`/`orch start`/`orch approve`/`orch reject`/`orch
resume`/`orch recover` -- all remain valid, directly-controlled
lower-level workflows, unregressed by this milestone.

## Web UI

```
cd web
npm install
npm run build     # produces web/dist/, a local build artifact (gitignored)
cd ..
orch ui            # serves the API + the built frontend at http://127.0.0.1:8765
```

`orch ui` (`src/orch/ui_server.py`, `src/orch/api/`) is a **thin client**
over Orch's existing project registry and roadmap-orchestration services --
it never contains business logic of its own. Every route under
`/api/v1/*` (`src/orch/api/routes/`) resolves inputs, calls an
already-existing, UI-agnostic domain function (`describe_roadmap_run`,
`resume_roadmap_run`, `submit_roadmap_human_answers`,
`orch.executor.approve_run`/`reject_run`), and maps the result to a
Pydantic response model -- the same permission, billing, claim, and
crash-safety systems the CLI already enforces apply identically here, since
the API never bypasses them.

**Local-only by default.** `orch ui` binds to `127.0.0.1` unless you pass
`--host` with an explicit non-loopback address AND `--unsafe-allow-remote`
-- otherwise it refuses to start rather than silently exposing this
project's data and action endpoints (answers, approvals, resume) to your
network. `--port` (default `8765`) and `--no-browser` (skip auto-opening a
browser tab) are also available; see `orch ui --help`.

**Frontend development.** The commands above build once and serve
statically -- the production-like local experience this milestone targets.
For active frontend iteration instead, run the API and the Vite dev server
as two separate processes (`orch ui --no-browser` in one terminal, `cd web
&& npm run dev` in another -- `web/vite.config.ts` proxies `/api` to
`http://127.0.0.1:8765`).

**Status: foundation only.** The Projects list and a Project Detail page
(Overview/Roadmap/Activity tabs) are fully implemented against real backend
data; Providers/Settings are placeholders that never fake data. There is no
"start a new project/roadmap" action from the UI yet -- see "Not yet
implemented" below.

## Not yet implemented

`orch init` completes project onboarding, `orch plan` creates read-only
task plans, `orch start` executes a narrow, automatic-only subset of one
(now including a durable pause/resume/reject cycle for approval-required
steps -- see above), `orch recover` conservatively repairs a hard-crashed
run's filesystem state, and `orch orchestrate`/`orch orchestrate-resume`/
`orch orchestrate-answer` run a BOUNDED (default 5, hard-capped 20),
durable, resumable manager/worker/execution/manager loop, including a
bounded repair attempt after a failed-but-rolled-back iteration (see
above) -- but Orch does not yet autonomously manage a project end to end
without limit. In particular, none of the following exist yet:
`run_command`/`install_dependency` execution or any other
executor-unsupported action type (approval never makes an unsupported
action type executable), UNBOUNDED/unlimited orchestration (the iteration
cap always applies and is never raisable by a manager), persistent
Claude/Codex coding sessions carried across iterations (each iteration's
worker call is independent), semantic/embedding-based duplicate-task or
goal-alignment detection (only exact structural duplicate detection
exists), a real OpenAI/ChatGPT manager call succeeding under strict
default billing policy (still `BILLING_UNCERTAIN` on the currently
installed Codex CLI -- an upstream observability limitation, not an
orchestration-logic gap; see "AI providers" above), Git commit/push
automation, `orch reinit`, a
background provider scheduler, starting or resuming a project/roadmap from
the web UI (read-only visibility plus human-question/approval/resume
actions on an already-started roadmap only -- see "Web UI" above),
VM/container sandboxing for command execution, deployment, or any
financial or trading actions.
`orch recover` is a command a human (or a future GUI) runs explicitly
against a specific run ID -- Orch never automatically detects and
recovers a crashed run on the next `orch start` invocation; a project left
locked by a crash stays refused until `orch recover` is run.

## Requirements

- Python 3.13+
- Node.js 20+ (only needed to build/develop the web UI -- see "Web UI" above)

## Setup

```
python -m pip install -e ".[dev]"
```

Add `ui` to develop the web UI's backend (`orch ui`) alongside the CLI:

```
python -m pip install -e ".[dev,ui]"
```

## Running tests

```
python -m pytest
```
