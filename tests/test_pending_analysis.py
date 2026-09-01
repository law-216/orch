from __future__ import annotations

from pathlib import Path

import pytest

from orch.pending_analysis import (
    PendingAnalysis,
    PendingAnalysisCorruptionError,
    ProviderAttemptRecord,
    load_pending_analyses,
    save_pending_analysis,
)
from orch.providers.base import ProviderStatus
from orch.providers.router import ProviderAttempt


def _attempt(provider_name: str, status: ProviderStatus, attempt_number: int = 1) -> ProviderAttempt:
    return ProviderAttempt(
        provider_name=provider_name,
        attempt_number=attempt_number,
        status=status,
        message="some message",
        at="2026-08-31T00:00:00+00:00",
    )


def test_from_attempts_builds_reasonable_record():
    pending = PendingAnalysis.from_attempts(
        project_root="/some/project",
        project_name="myproject",
        attempts=[
            _attempt("claude", ProviderStatus.USAGE_LIMITED),
            _attempt("codex", ProviderStatus.AUTH_REQUIRED),
        ],
    )
    assert pending.project_root == "/some/project"
    assert pending.project_name == "myproject"
    assert pending.work_type == "project_analysis"
    assert len(pending.attempts) == 2
    assert pending.attempts[0].provider_name == "claude"
    assert pending.attempts[1].status == "auth_required"


def test_from_attempts_requires_non_empty_list():
    with pytest.raises(ValueError):
        PendingAnalysis.from_attempts(project_root="/x", project_name="x", attempts=[])


@pytest.mark.parametrize(
    "status,expected_retry",
    [
        (ProviderStatus.USAGE_LIMITED, True),
        (ProviderStatus.UNAVAILABLE, True),
        (ProviderStatus.FAILED, True),
        (ProviderStatus.AUTH_REQUIRED, False),
        (ProviderStatus.INVALID_RESPONSE, False),
    ],
)
def test_retry_recommended_reflects_last_status(status: ProviderStatus, expected_retry: bool):
    pending = PendingAnalysis.from_attempts(
        project_root="/x", project_name="x", attempts=[_attempt("codex", status)]
    )
    assert pending.retry_recommended is expected_retry
    if expected_retry:
        assert pending.preferred_next_provider == "codex"
    else:
        assert pending.preferred_next_provider is None


def test_to_dict_and_from_dict_round_trip():
    pending = PendingAnalysis.from_attempts(
        project_root="/some/project",
        project_name="myproject",
        attempts=[_attempt("claude", ProviderStatus.FAILED), _attempt("codex", ProviderStatus.FAILED)],
    )
    restored = PendingAnalysis.from_dict(pending.to_dict())
    assert restored == pending


def test_from_dict_rejects_malformed_data():
    with pytest.raises(PendingAnalysisCorruptionError):
        PendingAnalysis.from_dict("not a dict")


def test_from_dict_rejects_missing_required_field():
    data = PendingAnalysis.from_attempts(
        project_root="/x", project_name="x", attempts=[_attempt("claude", ProviderStatus.FAILED)]
    ).to_dict()
    del data["project_root"]
    with pytest.raises(PendingAnalysisCorruptionError):
        PendingAnalysis.from_dict(data)


# ---------------------------------------------------------------------------
# Save/load helpers (own user-data directory, injectable path)
# ---------------------------------------------------------------------------


def test_load_returns_empty_list_when_file_missing(tmp_path: Path):
    path = tmp_path / "pending_analyses.json"
    assert load_pending_analyses(path=path) == []


def test_save_then_load_round_trips(tmp_path: Path):
    path = tmp_path / "orch-home" / "pending_analyses.json"
    pending = PendingAnalysis.from_attempts(
        project_root="/some/project",
        project_name="myproject",
        attempts=[_attempt("claude", ProviderStatus.FAILED), _attempt("codex", ProviderStatus.FAILED)],
    )
    saved_path = save_pending_analysis(pending, path=path)
    assert saved_path == path
    assert path.exists()

    loaded = load_pending_analyses(path=path)
    assert len(loaded) == 1
    assert loaded[0] == pending


def test_save_appends_rather_than_overwrites(tmp_path: Path):
    path = tmp_path / "pending_analyses.json"
    first = PendingAnalysis.from_attempts(
        project_root="/a", project_name="a", attempts=[_attempt("claude", ProviderStatus.FAILED)]
    )
    second = PendingAnalysis.from_attempts(
        project_root="/b", project_name="b", attempts=[_attempt("codex", ProviderStatus.FAILED)]
    )
    save_pending_analysis(first, path=path)
    save_pending_analysis(second, path=path)

    loaded = load_pending_analyses(path=path)
    assert len(loaded) == 2
    assert {p.project_name for p in loaded} == {"a", "b"}


def test_save_never_touches_target_project(tmp_path: Path):
    project_root = tmp_path / "myproject"
    project_root.mkdir()
    (project_root / "README.md").write_text("hello", encoding="utf-8")
    before = {p: p.stat().st_mtime for p in project_root.rglob("*") if p.is_file()}

    orch_home = tmp_path / "orch-home"
    pending = PendingAnalysis.from_attempts(
        project_root=str(project_root),
        project_name="myproject",
        attempts=[_attempt("claude", ProviderStatus.FAILED)],
    )
    save_pending_analysis(pending, path=orch_home / "pending_analyses.json")

    after = {p: p.stat().st_mtime for p in project_root.rglob("*") if p.is_file()}
    assert before == after
    assert not (project_root / ".orch").exists()


def test_corrupted_file_raises_controlled_error(tmp_path: Path):
    path = tmp_path / "pending_analyses.json"
    path.write_text("not json at all", encoding="utf-8")
    with pytest.raises(PendingAnalysisCorruptionError):
        load_pending_analyses(path=path)


def test_does_not_persist_full_snapshot_content():
    # Only a lightweight project reference (root/name) is kept -- never the
    # full ProjectSnapshot that was sent to providers.
    pending = PendingAnalysis.from_attempts(
        project_root="/some/project",
        project_name="myproject",
        attempts=[_attempt("claude", ProviderStatus.FAILED)],
    )
    data = pending.to_dict()
    assert set(data.keys()) == {
        "pending_id",
        "work_type",
        "project_root",
        "project_name",
        "attempts",
        "reason",
        "retry_recommended",
        "preferred_next_provider",
        "on_usage_limit_policy",
        "created_at",
    }
