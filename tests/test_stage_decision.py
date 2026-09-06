from __future__ import annotations

import pytest

from orch.decision_kind import DecisionKind
from orch.errors import InvalidStageManagerDecisionError
from orch.stage_decision import StageManagerDecision, StageManagerDecisionType, parse_stage_manager_decision


def _delegate_stage_task_data(**overrides) -> dict:
    data = {
        "decision_type": "delegate_stage_task",
        "summary": "need a worker task",
        "task_id": "t1",
        "objective": "Add tests",
        "instructions": "Replace the placeholder test with a real one",
        "expected_outcome": "",
        "verification_expectations": [],
        "relevant_constraints": [],
        "questions": [],
        "reason": "",
    }
    data.update(overrides)
    return data


def test_parses_valid_delegate_stage_task():
    decision = parse_stage_manager_decision(_delegate_stage_task_data())
    assert decision.decision_type == StageManagerDecisionType.DELEGATE_STAGE_TASK
    assert decision.task_id == "t1"
    assert decision.kind == DecisionKind.DELEGATE


def test_delegate_stage_task_requires_task_id():
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(_delegate_stage_task_data(task_id=""))


def test_delegate_stage_task_requires_objective():
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(_delegate_stage_task_data(objective=""))


def test_delegate_stage_task_requires_instructions():
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(_delegate_stage_task_data(instructions=""))


def test_stage_complete_requires_only_summary():
    decision = parse_stage_manager_decision(
        {"decision_type": "stage_complete", "summary": "done", "task_id": "", "objective": "",
         "instructions": "", "expected_outcome": "", "verification_expectations": [],
         "relevant_constraints": [], "questions": [], "reason": ""}
    )
    assert decision.decision_type == StageManagerDecisionType.STAGE_COMPLETE
    assert decision.kind == DecisionKind.COMPLETE


def test_needs_human_input_requires_a_question():
    data = _delegate_stage_task_data(decision_type="needs_human_input", task_id="", objective="", instructions="", questions=[])
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_needs_human_input_with_question_succeeds():
    data = _delegate_stage_task_data(
        decision_type="needs_human_input", task_id="", objective="", instructions="", questions=["Which approach?"]
    )
    decision = parse_stage_manager_decision(data)
    assert decision.questions == ("Which approach?",)
    assert decision.kind == DecisionKind.NEEDS_HUMAN_INPUT


def test_cannot_proceed_requires_reason():
    data = _delegate_stage_task_data(decision_type="cannot_proceed", task_id="", objective="", instructions="", reason="")
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_cannot_proceed_with_reason_succeeds():
    data = _delegate_stage_task_data(decision_type="cannot_proceed", task_id="", objective="", instructions="", reason="missing capability")
    decision = parse_stage_manager_decision(data)
    assert decision.reason == "missing capability"
    assert decision.kind == DecisionKind.CANNOT_PROCEED


def test_unrecognized_decision_type_rejected():
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(_delegate_stage_task_data(decision_type="do_something_else"))


# ---------------------------------------------------------------------------
# Q/R: the authority boundary lives in the schema itself -- a stage manager
# has NO vocabulary for whole-project completion, under any spelling.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_type", ["goal_complete", "project_complete", "delegate_task"])
def test_freeform_decision_types_are_never_accepted(bad_type):
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(_delegate_stage_task_data(decision_type=bad_type))


def test_stage_manager_decision_type_has_no_project_complete_member():
    values = {t.value for t in StageManagerDecisionType}
    assert "goal_complete" not in values
    assert "project_complete" not in values
    assert values == {"delegate_stage_task", "stage_complete", "needs_human_input", "cannot_proceed"}


def test_missing_summary_rejected():
    data = _delegate_stage_task_data()
    del data["summary"]
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_unexpected_field_rejected():
    data = _delegate_stage_task_data()
    data["approved"] = True
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_non_dict_rejected():
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision("not a dict")


def test_round_trip_to_dict_and_back():
    decision = parse_stage_manager_decision(_delegate_stage_task_data())
    round_tripped = parse_stage_manager_decision(decision.to_dict())
    assert round_tripped == decision


def test_oversized_text_field_is_truncated_not_rejected():
    data = _delegate_stage_task_data(instructions="x" * 100_000)
    decision = parse_stage_manager_decision(data)
    assert len(decision.instructions) < 100_000
    assert decision.instructions.endswith("(truncated)")


def test_list_field_item_count_is_capped():
    data = _delegate_stage_task_data(relevant_constraints=[f"constraint {i}" for i in range(500)])
    decision = parse_stage_manager_decision(data)
    assert len(decision.relevant_constraints) <= 20


# ---------------------------------------------------------------------------
# Structured verification-command contract (`required_commands`/`mutation_allowed`).
# ---------------------------------------------------------------------------


def test_required_commands_and_mutation_allowed_default_to_empty_and_true():
    decision = parse_stage_manager_decision(_delegate_stage_task_data())
    assert decision.required_commands == ()
    assert decision.mutation_allowed is True


def test_parses_required_commands():
    data = _delegate_stage_task_data(
        required_commands=[
            {"action_type": "run_tests", "argv": ["python", "-m", "pytest", "-q"], "cwd": ".", "description": "Full suite."}
        ],
        mutation_allowed=False,
    )
    decision = parse_stage_manager_decision(data)
    assert len(decision.required_commands) == 1
    req = decision.required_commands[0]
    assert req.action_type == "run_tests"
    assert req.argv == ("python", "-m", "pytest", "-q")
    assert decision.mutation_allowed is False


def test_required_commands_must_be_a_list():
    data = _delegate_stage_task_data(required_commands={"not": "a list"})
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_required_commands_entry_must_have_non_empty_argv():
    data = _delegate_stage_task_data(required_commands=[{"action_type": "run_tests", "argv": []}])
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_mutation_allowed_must_be_a_boolean():
    data = _delegate_stage_task_data(mutation_allowed="false")
    with pytest.raises(InvalidStageManagerDecisionError):
        parse_stage_manager_decision(data)


def test_round_trip_with_required_commands_and_mutation_allowed():
    data = _delegate_stage_task_data(
        required_commands=[{"action_type": "run_tests", "argv": ["python", "-m", "pytest", "-q"], "cwd": ".", "description": ""}],
        mutation_allowed=False,
    )
    decision = parse_stage_manager_decision(data)
    round_tripped = parse_stage_manager_decision(decision.to_dict())
    assert round_tripped == decision
