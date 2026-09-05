from __future__ import annotations

from fastapi import APIRouter, Depends

from orch.api.deps import ResolvedProject, get_registry, resolve_project
from orch.api.schemas import ApprovalActionRequest, ApprovalActionResponse, RefusalSchema
from orch.executor import approve_run, reject_run
from orch.project_registry import ProjectRegistry

router = APIRouter(prefix="/projects/{project_id}/runs", tags=["runs"])


def _resolve(project_id: str, registry: ProjectRegistry = Depends(get_registry)) -> ResolvedProject:
    return resolve_project(project_id, registry=registry)


@router.post("/{run_id}/approve", response_model=ApprovalActionResponse)
def approve(run_id: str, body: ApprovalActionRequest, resolved: ResolvedProject = Depends(_resolve)) -> ApprovalActionResponse:
    """Thin call-through to `orch.executor.approve_run` -- the SAME
    already-UI-agnostic function `orch approve` uses. Never executes
    anything itself (see that function's own "APPROVE DOES NOT EXECUTE"
    docstring); it only records the decision.
    """
    outcome = approve_run(resolved.loaded.root, run_id, note=body.note)
    return ApprovalActionResponse(
        decided=outcome.decided,
        already_decided=outcome.already_decided,
        refusals=tuple(RefusalSchema(code=r.code.value, message=r.message) for r in outcome.refusals),
        run_status=outcome.run.status.value if outcome.run is not None else None,
    )


@router.post("/{run_id}/reject", response_model=ApprovalActionResponse)
def reject(run_id: str, body: ApprovalActionRequest, resolved: ResolvedProject = Depends(_resolve)) -> ApprovalActionResponse:
    """Thin call-through to `orch.executor.reject_run`, including its
    real rollback/manual-attention evidence -- the SAME function `orch
    reject` uses."""
    outcome = reject_run(resolved.loaded.root, run_id, note=body.note)
    return ApprovalActionResponse(
        decided=outcome.rejected,
        already_decided=outcome.already_decided,
        refusals=tuple(RefusalSchema(code=r.code.value, message=r.message) for r in outcome.refusals),
        run_status=outcome.run.status.value if outcome.run is not None else None,
        rolled_back_paths=outcome.rolled_back_paths,
        manual_attention_paths=outcome.manual_attention_paths,
    )
