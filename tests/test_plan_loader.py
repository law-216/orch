from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from orch.errors import PlanNotFoundError, PlanStateCorruptionError
from orch.plan_loader import get_most_recent_plan, list_plans, load_plan, parse_persisted_plan
from orch.plan_model import PLAN_SCHEMA_VERSION_V3, parse_project_plan, parse_project_plan_v1
from orch.plan_permissions import classify_plan_steps
from orch.project_profile import build_project_profile
from orch.project_snapshot import build_project_snapshot
from orch.snapshot_fingerprint import compute_snapshot_fingerprint
from orch.state import build_persisted_plan, plans_dir, save_plan


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "tests").mkdir(parents=True)
    (root / ".orch").mkdir()
    return root


def _plan(goal: str = "Replace the placeholder tests."):
    """A current (v2) plan -- the shape every fresh `orch plan` now saves."""
    data = {
        "summary": "Replace placeholder tests.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Run pytest",
                "description": "Run the test suite.",
                "proposed_action_type": "run_tests",
                "target_paths": [],
                "command_spec": {"argv": ["pytest"], "cwd": ".", "purpose": "Run the test suite."},
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    return parse_project_plan(data, goal=goal)


def _v1_plan(goal: str = "Replace the placeholder tests."):
    """A historical (v1) plan -- the shape every plan saved before this
    milestone has. See test_plan_loader.py's "V1 HISTORICAL COMPATIBILITY"
    section below.
    """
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
    return parse_project_plan_v1(data, goal=goal)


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


def _persisted(project_root: Path, *, goal: str = "Replace the placeholder tests.", plan_id: str | None = None):
    plan = _plan(goal)
    decisions = classify_plan_steps(plan, project_root)
    fingerprint = compute_snapshot_fingerprint(build_project_snapshot(project_root), _profile(project_root))
    return build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal=goal,
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=fingerprint,
        plan_id=plan_id,
    )


def _persisted_v1(project_root: Path, *, goal: str = "Replace the placeholder tests.", plan_id: str | None = None):
    plan = _v1_plan(goal)
    decisions = classify_plan_steps(plan, project_root)
    fingerprint = compute_snapshot_fingerprint(build_project_snapshot(project_root), _profile(project_root))
    return build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal=goal,
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=fingerprint,
        plan_id=plan_id,
    )


# ---------------------------------------------------------------------------
# load_plan: valid plan
# ---------------------------------------------------------------------------


def test_load_plan_round_trips_a_saved_plan(project_root: Path):
    orch_dir = project_root / ".orch"
    persisted = _persisted(project_root)
    save_plan(orch_dir, persisted)

    loaded = load_plan(orch_dir, persisted.plan_id)

    assert loaded.plan_id == persisted.plan_id
    assert loaded.project_name == persisted.project_name
    assert loaded.project_root == persisted.project_root
    assert loaded.goal == persisted.goal
    assert loaded.provider_used == persisted.provider_used
    assert loaded.plan.summary == persisted.plan.summary
    assert loaded.plan.steps[0].step_id == persisted.plan.steps[0].step_id
    assert loaded.fingerprint == persisted.fingerprint
    assert len(loaded.permissions) == len(persisted.permissions)


def test_load_plan_not_found(project_root: Path):
    orch_dir = project_root / ".orch"
    with pytest.raises(PlanNotFoundError):
        load_plan(orch_dir, "does-not-exist")


@pytest.mark.parametrize("bad_id", ["../escape", "..\\escape", "a/b", "a\\b", "..", ".", ""])
def test_load_plan_rejects_path_escaping_ids(project_root: Path, bad_id: str):
    orch_dir = project_root / ".orch"
    with pytest.raises(PlanNotFoundError):
        load_plan(orch_dir, bad_id)


def test_load_plan_never_searches_outside_plans_dir(project_root: Path, tmp_path: Path):
    """A file with a matching name placed outside .orch/state/plans/ must
    never be found, even via a crafted ID that (if unguarded) could walk
    up the directory tree.
    """
    orch_dir = project_root / ".orch"
    outside = tmp_path / "secret.json"
    outside.write_text(json.dumps({"not": "a plan"}), encoding="utf-8")

    # Even a raw relative id that *would* resolve outside the plans dir if
    # concatenated naively must be rejected before any filesystem access.
    with pytest.raises(PlanNotFoundError):
        load_plan(orch_dir, "../../../secret")


# ---------------------------------------------------------------------------
# load_plan: corrupt JSON
# ---------------------------------------------------------------------------


def test_load_plan_corrupt_json_rejected(project_root: Path):
    orch_dir = project_root / ".orch"
    directory = plans_dir(orch_dir)
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("{not valid json", encoding="utf-8")

    with pytest.raises(PlanStateCorruptionError):
        load_plan(orch_dir, "bad")


def test_load_plan_non_object_json_rejected(project_root: Path):
    orch_dir = project_root / ".orch"
    directory = plans_dir(orch_dir)
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(PlanStateCorruptionError):
        load_plan(orch_dir, "bad")


# ---------------------------------------------------------------------------
# parse_persisted_plan: unknown fields / unsupported schema
# ---------------------------------------------------------------------------


def test_parse_rejects_unknown_top_level_field(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["extra_field"] = "surprise"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_unsupported_schema_version(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["schema_version"] = 999
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_unsupported_nested_plan_schema_version(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["plan"]["schema_version"] = 999
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


@pytest.mark.parametrize("key", ["plan_id", "project_name", "project_root", "goal", "created_at"])
def test_parse_rejects_missing_required_field(project_root: Path, key: str):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    del data[key]
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_malformed_permissions(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["permissions"] = [{"step_id": "s1"}]  # missing required fields
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_malformed_fingerprint(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["fingerprint"] = {"tree_digest": "x"}
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_non_dict(project_root: Path):
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(["not", "a", "dict"])


def test_parse_project_rules_defaults_and_type_checked(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    del data["project_rules"]
    parsed = parse_persisted_plan(data)
    assert parsed.project_rules == ()

    data["project_rules"] = "not-a-list"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


# ---------------------------------------------------------------------------
# Wrong project: loader never validates project identity itself (that is
# orch.execution_preflight's job) -- but the loaded record still carries
# whatever project_root it was saved with, unmodified.
# ---------------------------------------------------------------------------


def test_loaded_plan_preserves_original_project_root_even_if_dir_moved(project_root: Path, tmp_path: Path):
    orch_dir = project_root / ".orch"
    persisted = _persisted(project_root)
    save_plan(orch_dir, persisted)

    other_root = tmp_path / "otherproject"
    other_root.mkdir()
    (other_root / ".orch").mkdir()
    (other_root / ".orch" / "state" / "plans").mkdir(parents=True)
    saved_path = plans_dir(orch_dir) / f"{persisted.plan_id}.json"
    (other_root / ".orch" / "state" / "plans" / f"{persisted.plan_id}.json").write_text(
        saved_path.read_text(encoding="utf-8"), encoding="utf-8"
    )

    loaded = load_plan(other_root / ".orch", persisted.plan_id)
    # The record still says it belongs to the ORIGINAL project root -- a
    # mismatch orch.execution_preflight is responsible for catching.
    assert loaded.project_root == str(project_root)
    assert loaded.project_root != str(other_root)


# ---------------------------------------------------------------------------
# Deterministic listing / recent lookup
# ---------------------------------------------------------------------------


def test_list_plans_empty_when_no_plans_dir(project_root: Path):
    orch_dir = project_root / ".orch"
    assert list_plans(orch_dir) == ()
    assert get_most_recent_plan(orch_dir) is None


def test_list_plans_returns_oldest_first(project_root: Path):
    orch_dir = project_root / ".orch"
    p1 = dataclasses.replace(_persisted(project_root, goal="first"), created_at="2026-01-01T00:00:00+00:00")
    p2 = dataclasses.replace(_persisted(project_root, goal="second"), created_at="2026-01-02T00:00:00+00:00")
    save_plan(orch_dir, p1)
    save_plan(orch_dir, p2)

    plans = list_plans(orch_dir)
    assert [p.goal for p in plans] == ["first", "second"]


def test_get_most_recent_plan_returns_latest(project_root: Path):
    orch_dir = project_root / ".orch"
    p1 = dataclasses.replace(_persisted(project_root, goal="first"), created_at="2026-01-01T00:00:00+00:00")
    p2 = dataclasses.replace(_persisted(project_root, goal="second"), created_at="2026-01-02T00:00:00+00:00")
    save_plan(orch_dir, p1)
    save_plan(orch_dir, p2)

    recent = get_most_recent_plan(orch_dir)
    assert recent is not None
    assert recent.goal == "second"


def test_list_plans_skips_tmp_files(project_root: Path):
    orch_dir = project_root / ".orch"
    persisted = _persisted(project_root)
    save_plan(orch_dir, persisted)
    (plans_dir(orch_dir) / "stray.json.tmp").write_text("garbage", encoding="utf-8")

    plans = list_plans(orch_dir)
    assert len(plans) == 1


def test_list_plans_raises_on_corrupt_file_among_valid_ones(project_root: Path):
    orch_dir = project_root / ".orch"
    persisted = _persisted(project_root)
    save_plan(orch_dir, persisted)
    (plans_dir(orch_dir) / "corrupt.json").write_text("{not valid", encoding="utf-8")

    with pytest.raises(PlanStateCorruptionError):
        list_plans(orch_dir)


# ---------------------------------------------------------------------------
# V1 HISTORICAL COMPATIBILITY: a plan saved under ProjectPlan schema v1
# (proposed_command, no command_spec) must remain loadable for read-only
# display, without being silently upgraded or mutated.
# ---------------------------------------------------------------------------


def test_v1_plan_loads_correctly_as_historical(project_root: Path):
    orch_dir = project_root / ".orch"
    persisted = _persisted_v1(project_root)
    save_plan(orch_dir, persisted)

    loaded = load_plan(orch_dir, persisted.plan_id)

    assert loaded.plan.schema_version == 1
    assert loaded.plan.steps[0].proposed_command == "pytest"
    assert loaded.plan.steps[0].command_spec is None


def test_v1_plan_is_never_upgraded_to_v2_on_load(project_root: Path):
    """Loading a v1 plan must never mutate the saved JSON or silently
    convert its proposed_command into a CommandSpec.
    """
    orch_dir = project_root / ".orch"
    persisted = _persisted_v1(project_root)
    path = save_plan(orch_dir, persisted)
    before = path.read_text(encoding="utf-8")

    loaded = load_plan(orch_dir, persisted.plan_id)

    after = path.read_text(encoding="utf-8")
    assert before == after
    assert loaded.plan.schema_version == 1
    assert loaded.plan.steps[0].command_spec is None


def test_v1_and_current_plans_coexist_in_the_same_plans_directory(project_root: Path):
    orch_dir = project_root / ".orch"
    v1 = dataclasses.replace(_persisted_v1(project_root, goal="v1 goal"), created_at="2026-01-01T00:00:00+00:00")
    current = dataclasses.replace(_persisted(project_root, goal="current goal"), created_at="2026-01-02T00:00:00+00:00")
    save_plan(orch_dir, v1)
    save_plan(orch_dir, current)

    plans = list_plans(orch_dir)
    assert [p.plan.schema_version for p in plans] == [1, PLAN_SCHEMA_VERSION_V3]


# ---------------------------------------------------------------------------
# Historical permission cross-check hardening: a saved permission record
# that could not possibly correspond to the saved plan is itself treated
# as corruption -- see orch.plan_loader._cross_check_permissions_against_plan.
# ---------------------------------------------------------------------------


def test_parse_rejects_unrecognized_historical_action_type(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["permissions"][0]["action_type"] = "totally_fake_action"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_permission_referencing_unknown_step_id(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["permissions"][0]["step_id"] = "does-not-exist-in-plan"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_permission_action_type_mismatching_the_steps_actual_type(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    assert data["permissions"][0]["action_type"] == "run_tests"
    data["permissions"][0]["action_type"] = "edit_file"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_duplicate_permission_records_for_the_same_step(project_root: Path):
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    data["permissions"].append(dict(data["permissions"][0]))
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_parse_rejects_permission_target_path_not_among_step_targets(project_root: Path):
    plan_data = {
        "summary": "Edit a file.",
        "steps": [
            {
                "step_id": "s1",
                "title": "Edit",
                "description": "Edit a file.",
                "proposed_action_type": "edit_file",
                "target_paths": ["a.py"],
                "command_spec": None,
                "rationale": "",
                "depends_on": [],
            }
        ],
    }
    plan = parse_project_plan(plan_data, goal="goal")
    decisions = classify_plan_steps(plan, project_root)
    fingerprint = compute_snapshot_fingerprint(build_project_snapshot(project_root), _profile(project_root))
    persisted = build_persisted_plan(
        project_name="myproject",
        project_root=str(project_root),
        goal="goal",
        provider_used="claude",
        plan=plan,
        permissions=decisions,
        fingerprint=fingerprint,
    )
    data = persisted.to_dict()
    data["permissions"][0]["target_permissions"][0]["target_path"] = "not-a-planned-target.py"
    with pytest.raises(PlanStateCorruptionError):
        parse_persisted_plan(data)


def test_permission_cross_check_still_allows_a_valid_matching_record(project_root: Path):
    """Regression guard: the hardening above must not become so strict it
    rejects an ordinary, correctly-saved plan.
    """
    persisted = _persisted(project_root)
    data = persisted.to_dict()
    parsed = parse_persisted_plan(data)  # must not raise
    assert parsed.permissions[0].step_id == "s1"
