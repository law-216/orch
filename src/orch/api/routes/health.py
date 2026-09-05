from __future__ import annotations

from fastapi import APIRouter

from orch import __version__

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}
