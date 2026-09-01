from __future__ import annotations

import json
from pathlib import Path

import pytest

# orch.state (PersistedPlan/save_plan) is version-agnostic -- these tests
# use a v1-shaped plan purely as convenient fixture data; see
# test_plan_loader.py for v1/v2-specific save+reload coverage.
from orch.plan_model import parse_project_plan_v1 as parse_project_plan
from orch.plan_permissions import classify_plan_steps
from orch.project_profile import build_project_profile
from orch.snapshot_fingerprint import SnapshotFingerprint, compute_snapshot_fingerprint
from orch.project_snapshot import build_project_snapshot
from orch.state import PLANS_SUBDIR, build_persisted_plan, plans_dir, save_plan


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "tests").mkdir(parents=True)
    orch_dir = root / ".orch"
    orch_dir.mkdir()
    return root


def _plan():
    data = {
        "summary": "Replace placeholder tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "proposed_command": "pytest",
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    return parse_project_plan(data, goal="Replace the placeholder tests.")


def _profile(project_root: Path, **overrides):
    defaults: dict[str, object] = dict(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=(),
        test_directories=("tests",),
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


def _fingerprint(project_root: Path) -> SnapshotFingerprint:
    return compute_snapshot_fingerprint(build_project_snapshot(project_root), _profile(project_root))


# ---------------------------------------------------------------------------
# 16. Saved plan includes plan ID, project identity, goal, timestamp,
# provider, structured plan, permission classifications, fingerprint.
# ---------------------------------------------------------------------------


def test_build_persisted_plan_includes_expected_metadata(project_root: Path):
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    fingerprint = _fingerprint(project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="Replace the placeholder tests.",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=fingerprint,
    )
    assert persisted.plan_id
    assert persisted.project_name == "myproject"
    assert persisted.project_root == str(project_root)
    assert persisted.goal == "Replace the placeholder tests."
    assert persisted.created_at
    assert persisted.provider_used == "claude"
    assert persisted.plan is plan
    assert persisted.permissions == decisions
    assert persisted.fingerprint == fingerprint


def test_persisted_plan_to_dict_is_json_serializable(project_root: Path):
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    json.dumps(persisted.to_dict())  # must not raise


def test_persisted_plan_never_stores_secrets_field(project_root: Path):
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    data = persisted.to_dict()
    assert "secret" not in json.dumps(data).lower()
    assert "api_key" not in json.dumps(data).lower()


# ---------------------------------------------------------------------------
# 27. Successful plan persists only under .orch/state/.
# ---------------------------------------------------------------------------


def test_save_plan_writes_under_orch_state_plans(project_root: Path):
    orch_dir = project_root / ".orch"
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )

    path = save_plan(orch_dir, persisted)

    assert path == orch_dir / "state" / PLANS_SUBDIR / f"{persisted.plan_id}.json"
    assert path.is_file()
    assert path.is_relative_to(orch_dir / "state")


def test_save_plan_does_not_touch_project_source_files(project_root: Path):
    orch_dir = project_root / ".orch"
    before_listing = sorted(p.relative_to(project_root) for p in project_root.rglob("*") if ".orch" not in p.parts)

    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    save_plan(orch_dir, persisted)

    after_listing = sorted(p.relative_to(project_root) for p in project_root.rglob("*") if ".orch" not in p.parts)
    assert before_listing == after_listing


def test_saved_plan_file_round_trips_expected_content(project_root: Path):
    orch_dir = project_root / ".orch"
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="Replace the placeholder tests.",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    path = save_plan(orch_dir, persisted)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["plan_id"] == persisted.plan_id
    assert data["goal"] == "Replace the placeholder tests."
    assert data["provider_used"] == "claude"
    assert data["plan"]["summary"] == plan.summary
    assert data["fingerprint"]["tree_digest"] == persisted.fingerprint.tree_digest
    assert data["fingerprint"]["coverage_complete"] is True


def test_plans_dir_helper(project_root: Path):
    orch_dir = project_root / ".orch"
    assert plans_dir(orch_dir) == orch_dir / "state" / "plans"


# ---------------------------------------------------------------------------
# AUDIT A: project rules in effect at planning time are recorded on the
# persisted record (informational -- not deterministically enforced; see
# orch.plan_permissions's "HONESTY REQUIREMENT").
# ---------------------------------------------------------------------------


def test_persisted_plan_records_project_rules_in_effect_at_planning_time(project_root: Path):
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
        project_rules=("Never modify files under migrations/.",),
    )
    assert persisted.project_rules == ("Never modify files under migrations/.",)
    assert persisted.to_dict()["project_rules"] == ["Never modify files under migrations/."]


def test_persisted_plan_project_rules_defaults_to_empty(project_root: Path):
    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    assert persisted.project_rules == ()


# ---------------------------------------------------------------------------
# 28. State plan files remain gitignored by initialized projects.
# ---------------------------------------------------------------------------


def test_orch_gitignore_covers_state_directory_where_plans_live():
    """`orch.project_finalize.ORCH_GITIGNORE_CONTENT` is what makes
    `.orch/state/` (where plans live -- see `save_plan` above) gitignored
    for every initialized project. This regression-locks that plans
    specifically live under the ignored `state/` subdirectory, not
    somewhere `.orch/.gitignore` doesn't cover.
    """
    from orch.project_finalize import ORCH_GITIGNORE_CONTENT

    ignored_patterns = ORCH_GITIGNORE_CONTENT.splitlines()
    assert "state/" in ignored_patterns
    assert PLANS_SUBDIR == "plans"
    # plans_dir always resolves under "state/", which the pattern above covers.


def test_plans_directory_is_actually_ignored_by_git(project_root: Path):
    pytest.importorskip("subprocess")
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=project_root, check=True)
    (project_root / ".orch" / ".gitignore").write_text("state/\nlogs/\n", encoding="utf-8")

    plan = _plan()
    decisions = classify_plan_steps(plan, project_root)
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=_fingerprint(project_root),
    )
    save_plan(project_root / ".orch", persisted)

    result = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"],
        cwd=project_root,
        capture_output=True,
        text=True,
        check=True,
    )
    # The plan JSON file must appear as ignored ("!!"), never as untracked
    # ("??") -- i.e. it must never be a candidate for accidental commit.
    assert "?? .orch/state/" not in result.stdout
    assert "!! .orch/state/" in result.stdout
