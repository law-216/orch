from __future__ import annotations

from orch.roadmap_model import (
    ROADMAP_SCHEMA_VERSION,
    parse_roadmap_definition,
    validate_roadmap_definition,
)


def _valid_roadmap() -> dict:
    return {
        "schema_version": ROADMAP_SCHEMA_VERSION,
        "name": "My Roadmap",
        "goal": "Ship the thing.",
        "stages": [
            {
                "id": "foundation",
                "title": "Foundation",
                "objective": "Set up the project.",
                "acceptance_criteria": ["Repo exists"],
                "constraints": [],
                "notes": "",
            },
            {
                "id": "core-model",
                "title": "Core Model",
                "objective": "Build the core model.",
            },
        ],
    }


def test_valid_roadmap_matches_parse_roadmap_definition():
    data = _valid_roadmap()

    result = validate_roadmap_definition(data)

    assert result.ok is True
    assert result.errors == ()
    assert result.definition == parse_roadmap_definition(data)


def test_root_not_a_mapping_returns_single_fatal_error():
    result = validate_roadmap_definition("not a mapping")

    assert result.ok is False
    assert result.definition is None
    assert len(result.errors) == 1
    assert result.errors[0].code == "invalid_type"


def test_stages_not_a_list_returns_single_fatal_error():
    data = {"name": "x", "goal": "y", "stages": "not-a-list"}

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert len(result.errors) == 1
    assert result.errors[0].path == "stages"
    assert result.errors[0].code == "invalid_type"


def test_collects_multiple_stage_errors_instead_of_stopping_at_first():
    data = _valid_roadmap()
    data["stages"] = [
        {"id": "BAD ID", "title": "", "objective": "ok"},
        {"id": "also-bad", "title": "x" * 500, "objective": "ok"},
    ]

    result = validate_roadmap_definition(data)

    assert result.ok is False
    codes = {(e.path, e.code) for e in result.errors}
    assert ("stages[0].id", "invalid_stage_id") in codes
    assert ("stages[0].title", "required") in codes
    assert ("stages[1].title", "too_long") in codes


def test_duplicate_stage_id_reported():
    data = _valid_roadmap()
    data["stages"][1]["id"] = data["stages"][0]["id"]

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.code == "duplicate_stage_id" for e in result.errors)


def test_missing_top_level_fields_reported_together():
    data = {"stages": _valid_roadmap()["stages"]}

    result = validate_roadmap_definition(data)

    assert result.ok is False
    paths = {e.path for e in result.errors}
    assert "name" in paths
    assert "goal" in paths


def test_unexpected_top_level_field_reported():
    data = _valid_roadmap()
    data["bogus"] = "nope"

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.code == "unexpected_field" and e.path == "bogus" for e in result.errors)


def test_unsupported_schema_version_reported():
    data = _valid_roadmap()
    data["schema_version"] = 999

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.code == "unsupported_schema_version" for e in result.errors)


def test_empty_stages_list_reported():
    data = _valid_roadmap()
    data["stages"] = []

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.path == "stages" and e.code == "required" for e in result.errors)


def test_too_many_stages_reported():
    data = _valid_roadmap()
    stage_template = data["stages"][0]
    data["stages"] = [
        {**stage_template, "id": f"stage-{i}"} for i in range(60)
    ]

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.path == "stages" and e.code == "too_many_items" for e in result.errors)


def test_acceptance_criteria_item_errors_reported():
    data = _valid_roadmap()
    data["stages"][0]["acceptance_criteria"] = ["", "x" * 3000]

    result = validate_roadmap_definition(data)

    assert result.ok is False
    paths = {e.path for e in result.errors}
    assert "stages[0].acceptance_criteria[0]" in paths
    assert "stages[0].acceptance_criteria[1]" in paths


def test_unexpected_stage_field_reported():
    data = _valid_roadmap()
    data["stages"][0]["bogus"] = "nope"

    result = validate_roadmap_definition(data)

    assert result.ok is False
    assert any(e.code == "unexpected_field" and e.path == "stages[0].bogus" for e in result.errors)
