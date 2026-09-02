from __future__ import annotations

import pytest

from orch.errors import InvalidManagerDecisionError
from orch.manager_decision import ManagerDecision, ManagerDecisionType, parse_manager_decision


def _delegate_task_data(**overrides) -> dict:
    data = {
        "decision_type": "delegate_task",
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


def test_parses_valid_delegate_task():
    decision = parse_manager_decision(_delegate_task_data())
    assert decision.decision_type == ManagerDecisionType.DELEGATE_TASK
    assert decision.task_id == "t1"
    assert decision.objective == "Add tests"


def test_delegate_task_requires_task_id():
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(_delegate_task_data(task_id=""))


def test_delegate_task_requires_objective():
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(_delegate_task_data(objective=""))


def test_delegate_task_requires_instructions():
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(_delegate_task_data(instructions=""))


def test_goal_complete_requires_only_summary():
    decision = parse_manager_decision(
        {"decision_type": "goal_complete", "summary": "done", "task_id": "", "objective": "",
         "instructions": "", "expected_outcome": "", "verification_expectations": [],
         "relevant_constraints": [], "questions": [], "reason": ""}
    )
    assert decision.decision_type == ManagerDecisionType.GOAL_COMPLETE


def test_needs_human_input_requires_a_question():
    data = _delegate_task_data(decision_type="needs_human_input", task_id="", objective="", instructions="", questions=[])
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_needs_human_input_with_question_succeeds():
    data = _delegate_task_data(
        decision_type="needs_human_input", task_id="", objective="", instructions="", questions=["Which auth provider?"]
    )
    decision = parse_manager_decision(data)
    assert decision.questions == ("Which auth provider?",)


def test_cannot_proceed_requires_reason():
    data = _delegate_task_data(decision_type="cannot_proceed", task_id="", objective="", instructions="", reason="")
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_cannot_proceed_with_reason_succeeds():
    data = _delegate_task_data(decision_type="cannot_proceed", task_id="", objective="", instructions="", reason="no test framework detected")
    decision = parse_manager_decision(data)
    assert decision.reason == "no test framework detected"


def test_unrecognized_decision_type_rejected():
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(_delegate_task_data(decision_type="do_something_else"))


def test_missing_summary_rejected():
    data = _delegate_task_data()
    del data["summary"]
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_unexpected_field_rejected():
    data = _delegate_task_data()
    data["approved"] = True
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_execute_now_field_rejected():
    """No permission/execution-mode field can ever be smuggled through --
    see module docstring "MANAGER OUTPUT IS ADVISORY, NEVER EXECUTABLE
    AUTHORITY". There is no such field in the closed schema at all.
    """
    data = _delegate_task_data()
    data["execute_now"] = True
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_non_dict_rejected():
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision("not a dict")


def test_verification_expectations_must_be_string_list():
    data = _delegate_task_data(verification_expectations=[1, 2])
    with pytest.raises(InvalidManagerDecisionError):
        parse_manager_decision(data)


def test_round_trip_to_dict_and_back():
    decision = parse_manager_decision(_delegate_task_data())
    round_tripped = parse_manager_decision(decision.to_dict())
    assert round_tripped == decision


# ---------------------------------------------------------------------------
# Bounded AI-generated data -- an oversized/runaway manager response must
# never balloon a persisted ManagerDecision/WorkerTask or a future prompt.
# ---------------------------------------------------------------------------


def test_oversized_text_field_is_truncated_not_rejected():
    data = _delegate_task_data(instructions="x" * 100_000)
    decision = parse_manager_decision(data)
    assert len(decision.instructions) < 100_000
    assert decision.instructions.endswith("(truncated)")
    # Still a usable decision -- an oversized field does not fail the
    # whole response.
    assert decision.decision_type.value == "delegate_task"


def test_oversized_task_id_is_truncated_to_a_short_identifier_bound():
    data = _delegate_task_data(task_id="t" * 10_000)
    decision = parse_manager_decision(data)
    assert len(decision.task_id) < 1000


def test_list_field_item_count_is_capped():
    data = _delegate_task_data(relevant_constraints=[f"constraint {i}" for i in range(500)])
    decision = parse_manager_decision(data)
    assert len(decision.relevant_constraints) <= 20


def test_list_field_item_length_is_bounded():
    data = _delegate_task_data(verification_expectations=["y" * 100_000])
    decision = parse_manager_decision(data)
    assert len(decision.verification_expectations[0]) < 100_000


def test_needs_human_input_questions_are_bounded_in_count_and_length():
    data = _delegate_task_data(
        decision_type="needs_human_input", task_id="", objective="", instructions="",
        questions=[f"question {i}" * 1000 for i in range(500)],
    )
    decision = parse_manager_decision(data)
    assert len(decision.questions) <= 20
    assert all(len(q) < 5000 for q in decision.questions)
