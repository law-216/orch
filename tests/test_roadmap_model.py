from __future__ import annotations

import pytest

from orch.errors import InvalidRoadmapDefinitionError
from orch.roadmap_model import RoadmapDefinition, parse_roadmap_definition, roadmap_fingerprint


def _valid_data(**overrides) -> dict:
    data = {
        "name": "TaskFlow",
        "goal": "Build TaskFlow into a complete Python command-line task manager.",
        "stages": [
            {"id": "foundation", "title": "Foundation", "objective": "Create the basic source and test structure."},
            {"id": "core-model", "title": "Core Task Model", "objective": "Implement the validated task data model."},
        ],
    }
    data.update(overrides)
    return data


def test_parses_valid_roadmap():
    roadmap = parse_roadmap_definition(_valid_data())
    assert roadmap.name == "TaskFlow"
    assert roadmap.stage_ids == ("foundation", "core-model")
    assert roadmap.stage_index("core-model") == 1


def test_stages_must_be_non_empty():
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(stages=[]))


def test_duplicate_stage_id_rejected():
    data = _valid_data(stages=[
        {"id": "a", "title": "A", "objective": "x"},
        {"id": "a", "title": "A again", "objective": "y"},
    ])
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(data)


@pytest.mark.parametrize("bad_id", ["", "Foo", "foo bar", "foo_bar", "-foo", "foo!"])
def test_malformed_stage_id_rejected(bad_id):
    data = _valid_data(stages=[{"id": bad_id, "title": "T", "objective": "o"}])
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(data)


def test_stage_requires_title_and_objective():
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(stages=[{"id": "a", "title": "", "objective": "x"}]))
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(stages=[{"id": "a", "title": "T", "objective": ""}]))


def test_unexpected_top_level_field_rejected():
    data = _valid_data()
    data["stage_order_override"] = ["core-model", "foundation"]
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(data)


def test_unexpected_stage_field_rejected():
    data = _valid_data(stages=[{"id": "a", "title": "T", "objective": "o", "priority": 1}])
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(data)


def test_unsupported_schema_version_rejected():
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(schema_version=99))


def test_too_many_stages_rejected():
    stages = [{"id": f"s{i}", "title": f"S{i}", "objective": "o"} for i in range(51)]
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(stages=stages))


def test_acceptance_criteria_and_constraints_are_optional_lists():
    data = _valid_data(stages=[
        {"id": "a", "title": "A", "objective": "o", "acceptance_criteria": ["tests pass"], "constraints": ["no new deps"]},
    ])
    roadmap = parse_roadmap_definition(data)
    assert roadmap.stages[0].acceptance_criteria == ("tests pass",)
    assert roadmap.stages[0].constraints == ("no new deps",)


def test_non_dict_rejected():
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition("not a dict")


def test_bounded_text_fields_rejected_when_oversized():
    with pytest.raises(InvalidRoadmapDefinitionError):
        parse_roadmap_definition(_valid_data(goal="x" * 10_000))


def test_round_trip_to_dict_and_back():
    roadmap = parse_roadmap_definition(_valid_data())
    round_tripped = parse_roadmap_definition(roadmap.to_dict())
    assert round_tripped == roadmap


# ---------------------------------------------------------------------------
# T: fingerprint covers ALL human authority -- not just ids/order/objective.
# ---------------------------------------------------------------------------


def test_fingerprint_stable_for_identical_input():
    a = parse_roadmap_definition(_valid_data())
    b = parse_roadmap_definition(_valid_data())
    assert roadmap_fingerprint(a) == roadmap_fingerprint(b)


def test_fingerprint_changes_with_stage_order():
    data = _valid_data()
    reordered = dict(data, stages=list(reversed(data["stages"])))
    a = parse_roadmap_definition(data)
    b = parse_roadmap_definition(reordered)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)


def test_fingerprint_changes_with_objective_text():
    a = parse_roadmap_definition(_valid_data())
    data = _valid_data()
    data["stages"][0]["objective"] += " (updated)"
    b = parse_roadmap_definition(data)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)


def test_fingerprint_changes_with_acceptance_criteria():
    base = _valid_data()
    base["stages"][0]["acceptance_criteria"] = ["x"]
    a = parse_roadmap_definition(base)

    changed = _valid_data()
    changed["stages"][0]["acceptance_criteria"] = ["x", "y"]
    b = parse_roadmap_definition(changed)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)


def test_fingerprint_changes_with_constraints():
    base = _valid_data()
    base["stages"][0]["constraints"] = ["no new deps"]
    a = parse_roadmap_definition(base)

    changed = _valid_data()
    changed["stages"][0]["constraints"] = ["no new deps", "no schema changes"]
    b = parse_roadmap_definition(changed)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)


def test_fingerprint_changes_with_notes():
    base = _valid_data()
    base["stages"][0]["notes"] = "note one"
    a = parse_roadmap_definition(base)

    changed = _valid_data()
    changed["stages"][0]["notes"] = "note two"
    b = parse_roadmap_definition(changed)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)


def test_fingerprint_changes_with_roadmap_name_or_goal():
    a = parse_roadmap_definition(_valid_data())
    b = parse_roadmap_definition(_valid_data(name="Different"))
    c = parse_roadmap_definition(_valid_data(goal="A different goal entirely."))
    assert roadmap_fingerprint(a) != roadmap_fingerprint(b)
    assert roadmap_fingerprint(a) != roadmap_fingerprint(c)
