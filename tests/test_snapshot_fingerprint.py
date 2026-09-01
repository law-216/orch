from __future__ import annotations

import os
from pathlib import Path

import pytest

from orch.project_profile import build_project_profile
from orch.project_snapshot import SnapshotLimits, build_project_snapshot
from orch.snapshot_fingerprint import (
    MAX_FINGERPRINT_FILE_BYTES,
    FingerprintComparison,
    SnapshotFingerprint,
    compare_snapshot_fingerprints,
    compute_snapshot_fingerprint,
)


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "src" / "converter.py").write_text("def to_celsius(f):\n    return (f - 32) * 5 / 9\n", encoding="utf-8")
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def _profile(project_root: Path, **overrides) -> object:
    defaults: dict[str, object] = dict(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
    )
    defaults.update(overrides)
    return build_project_profile(**defaults)


def _fingerprint(project_root: Path, *, limits: SnapshotLimits | None = None, profile=None) -> SnapshotFingerprint:
    snapshot = build_project_snapshot(project_root, limits=limits) if limits else build_project_snapshot(project_root)
    return compute_snapshot_fingerprint(snapshot, profile if profile is not None else _profile(project_root))


# ---------------------------------------------------------------------------
# 1. Same relevant project state -> MATCH.
# ---------------------------------------------------------------------------


def test_same_content_produces_match(project_root: Path):
    fp1 = _fingerprint(project_root)
    fp2 = _fingerprint(project_root)
    assert fp1.coverage_complete is True
    assert compare_snapshot_fingerprints(fp1, fp2) is FingerprintComparison.MATCH


def test_fingerprint_digests_are_deterministic_for_the_same_content(project_root: Path):
    fp1 = _fingerprint(project_root)
    fp2 = _fingerprint(project_root)
    assert fp1.tree_digest == fp2.tree_digest
    assert fp1.profile_digest == fp2.profile_digest


# ---------------------------------------------------------------------------
# 2. Captured file content edit -> CHANGED.
# ---------------------------------------------------------------------------


def test_captured_file_change_produces_changed(project_root: Path):
    before = _fingerprint(project_root)
    (project_root / "src" / "converter.py").write_text(
        "def to_celsius(f):\n    return (f - 32) * 5.0 / 9.0\n", encoding="utf-8"
    )
    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.CHANGED


def test_new_file_produces_changed(project_root: Path):
    before = _fingerprint(project_root)
    (project_root / "src" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.CHANGED


def test_deleted_file_produces_changed(project_root: Path):
    before = _fingerprint(project_root)
    (project_root / "README.md").unlink()
    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.CHANGED


# ---------------------------------------------------------------------------
# 3. AI-content-budget-skipped eligible file edit -> CHANGED, including the
# same-byte-size case a size-only fingerprint would miss entirely.
# ---------------------------------------------------------------------------


def test_uncaptured_same_size_file_change_produces_changed(project_root: Path):
    (project_root / "src" / "converter.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    limits = SnapshotLimits(max_content_files=1)  # only README.md gets captured for the AI

    snap_before = build_project_snapshot(project_root, limits=limits)
    assert "src/converter.py" not in {f.path for f in snap_before.captured_files}
    before = compute_snapshot_fingerprint(snap_before, _profile(project_root))

    size_before = (project_root / "src" / "converter.py").stat().st_size
    # Same byte length as the original -- a size-only fingerprint would see
    # no difference at all.
    (project_root / "src" / "converter.py").write_text("def g():\n    return 2\n", encoding="utf-8")
    assert (project_root / "src" / "converter.py").stat().st_size == size_before

    snap_after = build_project_snapshot(project_root, limits=limits)
    assert "src/converter.py" not in {f.path for f in snap_after.captured_files}
    after = compute_snapshot_fingerprint(snap_after, _profile(project_root))

    assert before.coverage_complete is True
    assert after.coverage_complete is True
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.CHANGED


# ---------------------------------------------------------------------------
# 4/5. Tree-truncated/coverage-limited state is NEVER an authoritative
# MATCH -- not even comparing an incomplete fingerprint to itself.
# ---------------------------------------------------------------------------


def test_truncated_tree_marks_coverage_incomplete(project_root: Path):
    (project_root / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (project_root / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
    limits = SnapshotLimits(max_tree_entries=2)  # forces truncation partway through the scan

    snap = build_project_snapshot(project_root, limits=limits)
    assert snap.tree_truncated is True
    fp = compute_snapshot_fingerprint(snap, _profile(project_root))
    assert fp.coverage_complete is False
    assert fp.limitations


def test_truncated_tree_change_beyond_the_boundary_is_invisible_to_the_digest(project_root: Path):
    """Reproduces the exact scenario: a file beyond the truncation boundary
    changes, but the path/structure before the boundary is identical and
    tree_truncated is True both times -- the raw digests CAN be identical.
    This is precisely why `compare_snapshot_fingerprints` must not report
    MATCH from digest equality alone when coverage is incomplete.
    """
    (project_root / "src" / "aaa_early.py").write_text("x = 1\n", encoding="utf-8")
    (project_root / "src" / "zzz_late.py").write_text("original content\n", encoding="utf-8")
    # max_dir_listing_per_dir truncates within the "src" directory listing
    # itself, alphabetically -- "zzz_late.py" sorts after the cutoff.
    limits = SnapshotLimits(max_dir_listing_per_dir=1)

    snap_before = build_project_snapshot(project_root, limits=limits)
    assert snap_before.tree_truncated is True
    assert not any(n.path == "src/zzz_late.py" for n in snap_before.tree.children if n.path == "src")
    fp_before = compute_snapshot_fingerprint(snap_before, _profile(project_root))

    (project_root / "src" / "zzz_late.py").write_text("COMPLETELY DIFFERENT content\n", encoding="utf-8")

    snap_after = build_project_snapshot(project_root, limits=limits)
    assert snap_after.tree_truncated is True
    fp_after = compute_snapshot_fingerprint(snap_after, _profile(project_root))

    # The change is invisible to the raw digest -- this is the gap coverage
    # tracking exists to guard against.
    assert fp_before.tree_digest == fp_after.tree_digest
    assert fp_before.coverage_complete is False
    assert fp_after.coverage_complete is False

    # The safety property: comparison must be UNKNOWN, never MATCH.
    assert compare_snapshot_fingerprints(fp_before, fp_after) is FingerprintComparison.UNKNOWN


def test_identical_incomplete_fingerprint_compared_to_itself_is_unknown_not_match(project_root: Path):
    limits = SnapshotLimits(max_tree_entries=1)
    snap = build_project_snapshot(project_root, limits=limits)
    assert snap.tree_truncated is True
    fp = compute_snapshot_fingerprint(snap, _profile(project_root))

    assert compare_snapshot_fingerprints(fp, fp) is FingerprintComparison.UNKNOWN


def test_one_incomplete_one_complete_fingerprint_is_unknown(project_root: Path):
    complete = _fingerprint(project_root)
    incomplete = _fingerprint(project_root, limits=SnapshotLimits(max_tree_entries=1))
    assert incomplete.coverage_complete is False

    assert compare_snapshot_fingerprints(complete, incomplete) is FingerprintComparison.UNKNOWN
    assert compare_snapshot_fingerprints(incomplete, complete) is FingerprintComparison.UNKNOWN


# ---------------------------------------------------------------------------
# 6/7. .orch/state and .orch/logs must never invalidate their own project's
# fingerprint -- .orch/ is excluded from the snapshot entirely.
# ---------------------------------------------------------------------------


def test_new_plan_file_under_orch_state_does_not_change_the_fingerprint(project_root: Path):
    before = _fingerprint(project_root)

    plans_dir = project_root / ".orch" / "state" / "plans"
    plans_dir.mkdir(parents=True)
    (plans_dir / "new-plan.json").write_text('{"plan_id": "abc"}', encoding="utf-8")

    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.MATCH


def test_orch_logs_changes_do_not_change_the_fingerprint(project_root: Path):
    before = _fingerprint(project_root)

    logs_dir = project_root / ".orch" / "logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "run.log").write_text("some log output\n", encoding="utf-8")

    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.MATCH


def test_orch_project_yaml_content_is_not_part_of_the_tree_digest(project_root: Path):
    """`.orch/project.yaml` is excluded from tree scanning entirely (see
    orch.project_snapshot.EXCLUDED_DIR_NAMES) -- it is represented via the
    profile digest instead (see the next section), never via tree hashing.
    """
    before = _fingerprint(project_root)

    orch_dir = project_root / ".orch"
    orch_dir.mkdir()
    (orch_dir / "project.yaml").write_text("schema_version: 1\npurpose: something\n", encoding="utf-8")

    after = _fingerprint(project_root)
    assert before.tree_digest == after.tree_digest


# ---------------------------------------------------------------------------
# 8. Relevant project rule/profile change -> reflected via profile_digest,
# not tree hashing.
# ---------------------------------------------------------------------------


def test_project_rules_change_produces_changed_via_profile_digest(project_root: Path):
    import dataclasses

    profile_a = _profile(project_root)
    profile_b = dataclasses.replace(profile_a, project_rules=("Never modify files under migrations/.",))

    fp_a = compute_snapshot_fingerprint(build_project_snapshot(project_root), profile_a)
    fp_b = compute_snapshot_fingerprint(build_project_snapshot(project_root), profile_b)

    assert fp_a.tree_digest == fp_b.tree_digest  # tree itself is unaffected
    assert fp_a.profile_digest != fp_b.profile_digest
    assert compare_snapshot_fingerprints(fp_a, fp_b) is FingerprintComparison.CHANGED


def test_unchanged_profile_produces_matching_profile_digest(project_root: Path):
    profile_a = _profile(project_root)
    profile_b = _profile(project_root)
    fp_a = compute_snapshot_fingerprint(build_project_snapshot(project_root), profile_a)
    fp_b = compute_snapshot_fingerprint(build_project_snapshot(project_root), profile_b)
    assert fp_a.profile_digest == fp_b.profile_digest


# ---------------------------------------------------------------------------
# 9. Timestamp-only changes remain stable.
# ---------------------------------------------------------------------------


def test_fingerprint_unaffected_by_mtime_only_change(project_root: Path):
    before = _fingerprint(project_root)

    target = project_root / "src" / "converter.py"
    new_time = os.path.getmtime(target) + 3600
    os.utime(target, (new_time, new_time))

    after = _fingerprint(project_root)
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.MATCH


# ---------------------------------------------------------------------------
# 10. Absolute project path differences remain stable.
# ---------------------------------------------------------------------------


def test_fingerprint_is_the_same_across_different_absolute_roots(tmp_path: Path):
    root_a = tmp_path / "clone-a" / "myproject"
    root_b = tmp_path / "some" / "very" / "different" / "path" / "myproject-renamed"
    for root in (root_a, root_b):
        (root / "src").mkdir(parents=True)
        (root / "src" / "converter.py").write_text(
            "def to_celsius(f):\n    return (f - 32) * 5 / 9\n", encoding="utf-8"
        )
        (root / "README.md").write_text("# My Project\n", encoding="utf-8")

    fp_a = compute_snapshot_fingerprint(build_project_snapshot(root_a), _profile(root_a, project_name="a"))
    fp_b = compute_snapshot_fingerprint(build_project_snapshot(root_b), _profile(root_b, project_name="a"))
    assert fp_a.tree_digest == fp_b.tree_digest


def test_fingerprint_unaffected_by_git_branch_state(project_root: Path):
    """git_info (branch/dirty/remotes) must not factor into the fingerprint --
    only actual file content should.
    """
    import dataclasses

    from orch.project_snapshot import GitInfo

    snap = build_project_snapshot(project_root)
    snap_with_git = dataclasses.replace(
        snap, git_info=GitInfo(is_git_repo=True, branch="feature-x", is_dirty=True)
    )
    fp1 = compute_snapshot_fingerprint(snap, _profile(project_root))
    fp2 = compute_snapshot_fingerprint(snap_with_git, _profile(project_root))
    assert compare_snapshot_fingerprints(fp1, fp2) is FingerprintComparison.MATCH


# ---------------------------------------------------------------------------
# 11. Huge binary file does not require an unbounded full-content hash.
# ---------------------------------------------------------------------------


def test_oversized_file_is_not_fully_read(project_root: Path, monkeypatch):
    big = project_root / "src" / "huge.bin"
    # Sparse-ish: write only a small amount but report/patch as if large by
    # using an actually-oversized real file would be slow/wasteful in CI, so
    # instead we lower the bound for this test rather than write 5MB+ of
    # real data, while still exercising the real code path.
    big.write_bytes(b"x" * 1000)

    monkeypatch.setattr("orch.snapshot_fingerprint.MAX_FINGERPRINT_FILE_BYTES", 100)

    snap = build_project_snapshot(project_root)
    fp = compute_snapshot_fingerprint(snap, _profile(project_root))

    assert fp.coverage_complete is False
    assert any("exceeded the local fingerprint size bound" in limitation for limitation in fp.limitations)


def test_oversized_file_content_changes_are_not_detected_but_marked_incomplete(project_root: Path, monkeypatch):
    monkeypatch.setattr("orch.snapshot_fingerprint.MAX_FINGERPRINT_FILE_BYTES", 100)
    big = project_root / "src" / "huge.bin"
    big.write_bytes(b"x" * 1000)

    before = _fingerprint(project_root)
    big.write_bytes(b"y" * 1000)  # same size, different content, still oversized
    after = _fingerprint(project_root)

    assert before.coverage_complete is False
    assert after.coverage_complete is False
    # Never a confident MATCH when coverage is incomplete, even though the
    # oversized file's own content difference was never actually detected.
    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.UNKNOWN


def test_default_fingerprint_size_bound_is_finite_and_bounded(project_root: Path):
    assert 0 < MAX_FINGERPRINT_FILE_BYTES < 1_000_000_000  # sanity: well under a gigabyte


# ---------------------------------------------------------------------------
# 12. Symlink/outside-project content is never followed.
# ---------------------------------------------------------------------------


def test_fingerprint_does_not_follow_a_symlink_into_another_directory(project_root: Path, tmp_path: Path):
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("outside content", encoding="utf-8")
    link = project_root / "src" / "linked.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("Creating symlinks is not permitted in this environment.")

    snap = build_project_snapshot(project_root)
    assert not any(f.path == "src/linked.txt" for f in snap.captured_files)

    before = compute_snapshot_fingerprint(snap, _profile(project_root))
    outside.write_text("outside content CHANGED", encoding="utf-8")
    after = compute_snapshot_fingerprint(build_project_snapshot(project_root), _profile(project_root))

    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.MATCH


# ---------------------------------------------------------------------------
# 13. Secret values never appear in persisted plan/fingerprint data.
# ---------------------------------------------------------------------------


def test_fingerprint_unaffected_by_secret_file_content_changes(project_root: Path):
    secret = project_root / ".env"
    secret.write_text("API_KEY=original-secret-value\n", encoding="utf-8")
    before = _fingerprint(project_root)

    secret.write_text("API_KEY=a-totally-different-secret-value\n", encoding="utf-8")
    after = _fingerprint(project_root)

    assert compare_snapshot_fingerprints(before, after) is FingerprintComparison.MATCH


def test_fingerprint_to_dict_never_contains_raw_secret_text(project_root: Path):
    secret = project_root / ".env"
    secret.write_text("API_KEY=super-secret-value-xyz\n", encoding="utf-8")

    fp = _fingerprint(project_root)
    import json

    serialized = json.dumps(fp.to_dict())
    assert "super-secret-value-xyz" not in serialized


def test_fingerprint_round_trips_through_dict(project_root: Path):
    fp = _fingerprint(project_root)
    round_tripped = SnapshotFingerprint.from_dict(fp.to_dict())
    assert round_tripped == fp


# ---------------------------------------------------------------------------
# Strict from_dict parsing: type-checked, never coerced (audit hardening --
# see orch.execution_preflight's fail-closed reliance on coverage_complete).
# ---------------------------------------------------------------------------


def test_from_dict_rejects_non_dict():
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(["not", "a", "dict"])


def test_from_dict_rejects_unknown_field():
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(
            {"tree_digest": "a" * 64, "profile_digest": "b" * 64, "coverage_complete": True, "extra": 1}
        )


@pytest.mark.parametrize("bad_value", [None, 123, ["a"], {}])
def test_from_dict_rejects_non_string_tree_digest(bad_value):
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(
            {"tree_digest": bad_value, "profile_digest": "b" * 64, "coverage_complete": True}
        )


@pytest.mark.parametrize("bad_value", [None, 123, ["a"], {}])
def test_from_dict_rejects_non_string_profile_digest(bad_value):
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(
            {"tree_digest": "a" * 64, "profile_digest": bad_value, "coverage_complete": True}
        )


def test_from_dict_rejects_empty_string_digests():
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict({"tree_digest": "", "profile_digest": "b" * 64, "coverage_complete": True})


@pytest.mark.parametrize("bad_value", ["false", "true", 0, 1, None, [], "yes"])
def test_from_dict_rejects_non_boolean_coverage_complete_never_coerces(bad_value):
    """The critical regression: `bool("false")` is `True` in Python. A
    corrupted/hand-edited fingerprint with a truthy-but-wrong string value
    must be rejected outright, never silently coerced into
    `coverage_complete=True`.
    """
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(
            {"tree_digest": "a" * 64, "profile_digest": "b" * 64, "coverage_complete": bad_value}
        )


def test_from_dict_missing_required_fields_rejected():
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict({"coverage_complete": True})


def test_from_dict_malformed_limitations_rejected():
    with pytest.raises(ValueError):
        SnapshotFingerprint.from_dict(
            {
                "tree_digest": "a" * 64,
                "profile_digest": "b" * 64,
                "coverage_complete": True,
                "limitations": "not-a-list",
            }
        )


# ---------------------------------------------------------------------------
# 14. Existing snapshot content bounds remain unchanged.
# ---------------------------------------------------------------------------


def test_default_snapshot_limits_are_unchanged():
    limits = SnapshotLimits()
    assert limits.max_file_size_bytes == 200_000
    assert limits.max_total_content_bytes == 2_000_000
    assert limits.max_content_files == 200
    assert limits.max_tree_entries == 2000
    assert limits.max_tree_depth == 12
    assert limits.max_dir_listing_per_dir == 300
