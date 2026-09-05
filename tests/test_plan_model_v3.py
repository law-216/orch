"""Tests for ProjectPlan schema v3 (`orch.plan_model.parse_project_plan_v3`,
exported as the plain `orch.plan_model.parse_project_plan` -- see that
module's "SCHEMA VERSIONING"). This is the CURRENT schema every fresh
provider response and `orch plan` call produces today.

v3's step schema is IDENTICAL to v2 (already covered by
test_plan_model_v2.py) -- this file focuses on what is actually
NEW/DIFFERENT in v3: the top-level `structured_questions` field (classified
`orch.question_classification.PlanQuestion` objects) replacing the raw
string `questions`, and the version-aware `has_blocking_questions`/
`blocking_question_texts` rules.
"""

from __future__ import annotations

import pytest

from orch.errors import InvalidPlanResponseError
from orch.plan_model import (
    PLAN_SCHEMA_VERSION_V2,
    PLAN_SCHEMA_VERSION_V3,
    ProjectPlan,
    parse_project_plan,
    parse_project_plan_v2,
    parse_project_plan_v3,
)
from orch.question_classification import PlanQuestion, QuestionClassification


def _step(**overrides) -> dict:
    payload = {
        "step_id": "step_1",
        "title": "Read converter source",
        "description": "Inspect src/converter.py to understand its public functions.",
        "proposed_action_type": "read_file",
        "target_paths": ["src/converter.py"],
        "command_spec": None,
        "rationale": "",
        "depends_on": [],
    }
    payload.update(overrides)
    return payload


def _plan(**overrides) -> dict:
    payload: dict = {
        "summary": "Replace placeholder tests with real converter tests.",
        "steps": [_step()],
        "assumptions": [],
        "uncertainties": [],
        "verification_strategy": "Run pytest and confirm all tests pass.",
    }
    payload.update(overrides)
    return payload


def test_parse_project_plan_is_the_v3_parser():
    assert parse_project_plan is parse_project_plan_v3


def test_parses_a_valid_v3_plan_with_no_questions():
    plan = parse_project_plan_v3(_plan(), goal="goal")
    assert plan.schema_version == PLAN_SCHEMA_VERSION_V3
    assert plan.structured_questions == ()
    assert plan.questions == ()
    assert plan.has_blocking_questions is False


def test_structured_questions_field_absent_defaults_to_empty():
    data = _plan()
    assert "structured_questions" not in data
    plan = parse_project_plan_v3(data, goal="goal")
    assert plan.structured_questions == ()


def test_parses_classified_questions():
    data = _plan(
        structured_questions=[
            {"question_id": "q1", "text": "Should filenames use snake_case?", "classification": "routine_implementation"},
            {"question_id": "q2", "text": "Deploy to production?", "classification": "human_decision_required", "rationale": "Consequential."},
        ]
    )
    plan = parse_project_plan_v3(data, goal="goal")
    assert len(plan.structured_questions) == 2
    assert plan.structured_questions[0] == PlanQuestion(
        question_id="q1", text="Should filenames use snake_case?", classification=QuestionClassification.ROUTINE_IMPLEMENTATION
    )
    assert plan.structured_questions[1].classification == QuestionClassification.HUMAN_DECISION_REQUIRED
    assert plan.structured_questions[1].rationale == "Consequential."


def test_legacy_questions_field_is_rejected_in_v3():
    """v3 has no top-level `questions` field -- see module docstring
    "SCHEMA VERSIONING". A provider still emitting it is schema drift.
    """
    data = _plan(questions=["some question"])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


def test_duplicate_question_id_is_rejected():
    data = _plan(
        structured_questions=[
            {"question_id": "q1", "text": "A?", "classification": "routine_implementation"},
            {"question_id": "q1", "text": "B?", "classification": "routine_implementation"},
        ]
    )
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


def test_unrecognized_classification_is_rejected():
    data = _plan(structured_questions=[{"question_id": "q1", "text": "A?", "classification": "urgent"}])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


def test_question_missing_required_field_is_rejected():
    data = _plan(structured_questions=[{"question_id": "q1", "classification": "routine_implementation"}])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


def test_unexpected_question_key_is_rejected():
    data = _plan(
        structured_questions=[
            {"question_id": "q1", "text": "A?", "classification": "routine_implementation", "approved": True}
        ]
    )
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


def test_too_many_questions_is_rejected():
    data = _plan(
        structured_questions=[
            {"question_id": f"q{i}", "text": f"Question {i}?", "classification": "routine_implementation"} for i in range(21)
        ]
    )
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v3(data, goal="goal")


# ---------------------------------------------------------------------------
# has_blocking_questions / blocking_question_texts -- version-aware rules.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "classification,expected_blocking",
    [
        ("routine_implementation", False),
        ("capability_limitation", False),
        ("human_decision_required", True),
    ],
)
def test_has_blocking_questions_only_true_for_human_decision_required(classification: str, expected_blocking: bool):
    data = _plan(structured_questions=[{"question_id": "q1", "text": "A?", "classification": classification}])
    plan = parse_project_plan_v3(data, goal="goal")
    assert plan.has_blocking_questions is expected_blocking


def test_blocking_question_texts_only_includes_human_decision_required():
    data = _plan(
        structured_questions=[
            {"question_id": "q1", "text": "Routine one", "classification": "routine_implementation"},
            {"question_id": "q2", "text": "Human required one", "classification": "human_decision_required"},
        ]
    )
    plan = parse_project_plan_v3(data, goal="goal")
    assert plan.blocking_question_texts == ("Human required one",)


def test_v2_legacy_plan_any_question_still_blocks():
    """Unchanged legacy behavior: a v1/v2 plan's raw `questions` list has no
    classification, so ANY non-empty list blocks (fail-closed) -- see
    `orch.plan_model.ProjectPlan.has_blocking_questions`'s docstring.
    """
    data = {
        "summary": "s",
        "steps": [_step()],
        "questions": ["Should floats use pytest.approx?"],
    }
    plan = parse_project_plan_v2(data, goal="goal")
    assert plan.schema_version == PLAN_SCHEMA_VERSION_V2
    assert plan.has_blocking_questions is True
    assert plan.blocking_question_texts == ("Should floats use pytest.approx?",)


# ---------------------------------------------------------------------------
# Serialization round-trip.
# ---------------------------------------------------------------------------


def test_to_dict_round_trip_preserves_structured_questions():
    data = _plan(
        structured_questions=[{"question_id": "q1", "text": "A?", "classification": "capability_limitation", "rationale": "r"}]
    )
    plan = parse_project_plan_v3(data, goal="goal")
    serialized = plan.to_dict()
    assert "questions" not in serialized
    assert serialized["structured_questions"] == [
        {"question_id": "q1", "text": "A?", "classification": "capability_limitation", "rationale": "r"}
    ]
    reparsed = parse_project_plan_v3({k: v for k, v in serialized.items() if k != "schema_version"}, goal="goal")
    assert reparsed.structured_questions == plan.structured_questions


def test_to_dict_for_v2_plan_omits_structured_questions_key():
    """A v2 `ProjectPlan.to_dict()` output is byte-identical to before v3
    existed -- no `structured_questions` key ever appears for it.
    """
    plan = ProjectPlan(schema_version=PLAN_SCHEMA_VERSION_V2, goal="g", summary="s", steps=(), questions=("q?",))
    serialized = plan.to_dict()
    assert "structured_questions" not in serialized
    assert serialized["questions"] == ["q?"]
