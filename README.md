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
snapshot layer, and the local foundation for `orch init` (read-only
validation/preview) plus a global project registry. There is no agent loop,
provider integration, AI project analysis, `.orch/` config generation, or
persistent runtime state yet.

## Command line

Installing Orch (see Setup below) exposes an `orch` console command:

```
orch --help
orch init [PATH]
orch projects
```

- `orch init [PATH]` validates the target directory (defaulting to the
  current directory) and builds a read-only initialization preview: it
  resolves project identity, refuses if `.orch/` already exists, builds the
  project snapshot described below, and prints a summary. **`orch init` is
  currently read-only** — it does not create `.orch/`, does not call any AI
  provider, and does not register the project. Those steps are future work;
  see `src/orch/project_init.py`.
- `orch projects` lists projects Orch already knows about, from its global
  project registry (`src/orch/project_registry.py`). Projects are only
  added to this registry by a future, approved initialization flow — not by
  running `orch init` today.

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

This is inspection only; `orch init` and AI-provider integration are not
implemented yet.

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
