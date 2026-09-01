"""Durable, provider-independent representation of blocked/pending analysis work.

When every configured `ProjectAnalyzer` in Orch's provider chain (see
`orch.providers.router.AnalyzerRouter`) fails to produce a usable
`ProjectAnalysis`, Orch does not simply give up and forget: it builds a
`PendingAnalysis` record describing what was attempted, why it stopped, and
whether a future resume attempt looks reasonable.

This module deliberately does NOT implement a scheduler, background
resumption, or `.orch/` project state -- those are future milestones (see
this phase's task description). It only:
  1. Defines the typed, JSON-serializable `PendingAnalysis` shape.
  2. Provides `save_pending_analysis`/`load_pending_analyses` helpers that
     persist it to Orch's own per-user data directory (never inside the
     target project -- see `orch.user_dirs.get_orch_home`).

To keep this "durable" without over-persisting, a `PendingAnalysis` stores
the target project's root path and name (a safe, cheap-to-recompute
reference) rather than the full `ProjectSnapshot` that was sent to
providers -- a future resume system re-builds a fresh snapshot from disk
rather than trusting a stale, potentially large, potentially sensitive
serialized copy sitting in Orch's user data directory.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from orch.errors import OrchError
from orch.providers.base import ProviderStatus
from orch.user_dirs import get_orch_home

SCHEMA_VERSION = 1
PENDING_ANALYSES_FILENAME = "pending_analyses.json"

# Statuses for which a future automatic resume looks reasonable without any
# change from the user (the condition is expected to clear on its own, or
# the provider may simply have had a transient failure).
_RETRY_RECOMMENDED_STATUSES = frozenset(
    {
        ProviderStatus.USAGE_LIMITED,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.FAILED,
    }
)


class PendingAnalysisCorruptionError(OrchError):
    """The pending-analyses file exists but is not valid Orch data."""


class _AttemptLike(Protocol):
    """Structural type for a single provider-attempt record.

    `orch.providers.router.ProviderAttempt` satisfies this without either
    module needing to import the other's concrete dataclass.
    """

    provider_name: str
    attempt_number: int
    status: ProviderStatus
    message: str
    at: str


@dataclass(frozen=True)
class ProviderAttemptRecord:
    """A single, serializable record of one provider analysis attempt."""

    provider_name: str
    attempt_number: int
    status: str
    message: str
    at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "provider_name": self.provider_name,
            "attempt_number": self.attempt_number,
            "status": self.status,
            "message": self.message,
            "at": self.at,
        }

    @staticmethod
    def from_dict(data: object) -> "ProviderAttemptRecord":
        if not isinstance(data, dict):
            raise PendingAnalysisCorruptionError(f"Malformed provider attempt record: {data!r}")
        try:
            return ProviderAttemptRecord(
                provider_name=str(data["provider_name"]),
                attempt_number=int(data["attempt_number"]),  # type: ignore[arg-type]
                status=str(data["status"]),
                message=str(data.get("message", "")),
                at=str(data["at"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise PendingAnalysisCorruptionError(
                f"Provider attempt record is missing/invalid a required field: {exc}"
            ) from exc


@dataclass(frozen=True)
class PendingAnalysis:
    """A durable record of project-analysis work that no provider could complete.

    `pending_id` uniquely identifies this record for a future resume
    system. `project_root`/`project_name` are a lightweight project
    reference -- not the full snapshot -- sufficient for a future resume
    step to re-run `orch.project_snapshot.build_project_snapshot` fresh.
    """

    pending_id: str
    work_type: str
    project_root: str
    project_name: str
    attempts: tuple[ProviderAttemptRecord, ...]
    reason: str
    retry_recommended: bool
    preferred_next_provider: str | None
    on_usage_limit_policy: str
    created_at: str

    @property
    def has_billing_uncertain_attempt(self) -> bool:
        """True if any attempt was blocked on `ProviderStatus.BILLING_UNCERTAIN`
        rather than an ordinary failure -- a future resume/approval system
        needs this to know the blocker requires a human billing decision
        (e.g. explicitly accepting possible paid usage), not just a retry
        once the provider becomes available again.
        """
        return any(a.status == ProviderStatus.BILLING_UNCERTAIN.value for a in self.attempts)

    def to_dict(self) -> dict[str, object]:
        return {
            "pending_id": self.pending_id,
            "work_type": self.work_type,
            "project_root": self.project_root,
            "project_name": self.project_name,
            "attempts": [a.to_dict() for a in self.attempts],
            "reason": self.reason,
            "retry_recommended": self.retry_recommended,
            "preferred_next_provider": self.preferred_next_provider,
            "on_usage_limit_policy": self.on_usage_limit_policy,
            "created_at": self.created_at,
        }

    @staticmethod
    def from_dict(data: object) -> "PendingAnalysis":
        if not isinstance(data, dict):
            raise PendingAnalysisCorruptionError(f"Malformed pending analysis record: {data!r}")
        try:
            raw_attempts = data.get("attempts", [])
            if not isinstance(raw_attempts, list):
                raise PendingAnalysisCorruptionError("'attempts' must be a list.")
            return PendingAnalysis(
                pending_id=str(data["pending_id"]),
                work_type=str(data["work_type"]),
                project_root=str(data["project_root"]),
                project_name=str(data["project_name"]),
                attempts=tuple(ProviderAttemptRecord.from_dict(a) for a in raw_attempts),
                reason=str(data.get("reason", "")),
                retry_recommended=bool(data.get("retry_recommended", False)),
                preferred_next_provider=(
                    None
                    if data.get("preferred_next_provider") is None
                    else str(data["preferred_next_provider"])
                ),
                on_usage_limit_policy=str(data.get("on_usage_limit_policy", "wait_and_resume")),
                created_at=str(data["created_at"]),
            )
        except KeyError as exc:
            raise PendingAnalysisCorruptionError(
                f"Pending analysis record is missing a required field: {exc}"
            ) from exc

    @classmethod
    def from_attempts(
        cls,
        *,
        project_root: str,
        project_name: str,
        attempts: list[_AttemptLike],
        work_type: str = "project_analysis",
        on_usage_limit_policy: str = "wait_and_resume",
    ) -> "PendingAnalysis":
        """Build a `PendingAnalysis` from a completed `AnalyzerRouter` run's attempts.

        Intended for use by `orch.providers.router.AnalyzerRouter` once
        every configured analyzer has failed. `attempts` must be
        non-empty.
        """
        if not attempts:
            raise ValueError("Cannot build a PendingAnalysis from an empty attempt list.")

        records = tuple(
            ProviderAttemptRecord(
                provider_name=a.provider_name,
                attempt_number=a.attempt_number,
                status=a.status.value,
                message=a.message,
                at=a.at,
            )
            for a in attempts
        )
        last = attempts[-1]
        retry_recommended = last.status in _RETRY_RECOMMENDED_STATUSES
        attempted_providers = ", ".join(sorted({a.provider_name for a in attempts}))
        reason = (
            f"All configured analyzers ({attempted_providers}) failed. "
            f"Last status from '{last.provider_name}': {last.status.value}."
        )

        return cls(
            pending_id=uuid.uuid4().hex,
            work_type=work_type,
            project_root=project_root,
            project_name=project_name,
            attempts=records,
            reason=reason,
            retry_recommended=retry_recommended,
            preferred_next_provider=last.provider_name if retry_recommended else None,
            on_usage_limit_policy=on_usage_limit_policy,
            created_at=datetime.now(timezone.utc).isoformat(),
        )


def default_pending_analyses_path() -> Path:
    """Return the default pending-analyses file location under Orch's user data dir."""
    return get_orch_home() / PENDING_ANALYSES_FILENAME


def load_pending_analyses(*, path: Path | str | None = None) -> list[PendingAnalysis]:
    """Return all durable pending-analysis records, or an empty list if none exist yet.

    Raises `PendingAnalysisCorruptionError` (a controlled `OrchError`,
    never a raw traceback) if the file exists but is not valid Orch data.
    """
    resolved_path = Path(path) if path is not None else default_pending_analyses_path()
    if not resolved_path.exists():
        return []

    try:
        raw = resolved_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PendingAnalysisCorruptionError(f"Could not read pending-analyses file: {exc}") from exc

    if not raw.strip():
        return []

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PendingAnalysisCorruptionError(f"Pending-analyses file is not valid JSON: {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("pending"), list):
        raise PendingAnalysisCorruptionError(
            "Pending-analyses file does not have the expected structure "
            "(a JSON object with a 'pending' list)."
        )

    return [PendingAnalysis.from_dict(entry) for entry in data["pending"]]


def save_pending_analysis(
    pending: PendingAnalysis, *, path: Path | str | None = None
) -> Path:
    """Append `pending` to Orch's durable pending-analyses file and return its path.

    Never touches the target project -- this only ever writes inside
    Orch's own per-user data directory (or an injected `path`, for tests).
    """
    resolved_path = Path(path) if path is not None else default_pending_analyses_path()
    existing = load_pending_analyses(path=resolved_path)
    existing.append(pending)

    resolved_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "pending": [p.to_dict() for p in existing],
    }
    tmp_path = resolved_path.with_name(resolved_path.name + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp_path, resolved_path)
    return resolved_path
