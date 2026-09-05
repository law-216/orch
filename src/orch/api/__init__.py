"""Orch's local web dashboard API -- a thin FastAPI adapter over Orch's
EXISTING domain/service layer (`orch.project_registry`, `orch.project_loader`,
`orch.roadmap_orchestrator`, `orch.roadmap_state`, `orch.executor`).

CRITICAL: nothing in this package is authoritative. Every route resolves
inputs (a `project_id` against the registry, a `roadmap_run_id`/`run_id`
against the project's own `.orch/state/`), calls an EXISTING domain
function unchanged, and maps its result/exception to JSON. No permission
decision, billing decision, claim/lock decision, or business rule is ever
made here -- see `orch.permissions`/`orch.executor`/`orch.orchestrator`,
all of which remain the sole authority, exactly as they are for the CLI.

See `orch.ui_server` for how this app is combined with the built frontend
and served locally by `orch ui`.
"""
