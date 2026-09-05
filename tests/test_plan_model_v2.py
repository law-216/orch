"""Tests for ProjectPlan schema v2 (`orch.plan_model.parse_project_plan_v2`)
-- see `orch.plan_model`'s "SCHEMA VERSIONING". v2 is now HISTORICAL (kept
permanently loadable, per that module's docstring) -- v3
(`orch.plan_model.parse_project_plan_v3`, exported as the plain
`orch.plan_model.parse_project_plan`) is the current schema. v2's own step
schema (structured `command_spec`, command-bearing ActionType rules) is
unchanged and reused verbatim by v3 -- only the top-level question
representation differs (see `test_plan_model_v3.py`) -- so every test below
still exercises real, current behavior via `parse_project_plan_v2` directly.

Mirrors test_plan_model.py's structure (which covers the same generic
ProjectPlan-level rules against the historical v1 schema) but focuses on
what is actually NEW/DIFFERENT in v2: the structured `command_spec` field
replacing `proposed_command`, and the command-bearing ActionType rules.
"""

from __future__ import annotations

import pytest

from orch.command_spec import CommandSpec
from orch.errors import InvalidPlanResponseError
from orch.permissions import ActionType
from orch.plan_model import COMMAND_BEARING_ACTION_TYPES, parse_project_plan_v2


def _step(**overrides) -> dict:
    payload = {
        "step_id": "step_1",
        "title": "Read converter source",
        "description": "Inspect src/converter.py to understand its public functions.",
        "proposed_action_type": "read_file",
        "target_paths": ["src/converter.py"],
        "command_spec": None,
        "rationale": "Need to know what to test.",
        "depends_on": [],
    }
    payload.update(overrides)
    return payload


def _command_step(**overrides) -> dict:
    payload = _step(
        proposed_action_type="run_tests",
        target_paths=[],
        command_spec={"argv": ["pytest"], "cwd": ".", "purpose": "Run the test suite."},
    )
    payload.update(overrides)
    return payload


def _plan(**overrides) -> dict:
    payload = {
        "summary": "Replace placeholder tests with real converter tests.",
        "steps": [_step()],
        "assumptions": [],
        "uncertainties": [],
        "questions": [],
        "verification_strategy": "Run pytest and confirm all tests pass.",
    }
    payload.update(overrides)
    return payload


def test_parses_a_valid_v2_plan_with_no_command():
    plan = parse_project_plan_v2(_plan(), goal="Replace the placeholder tests.")
    assert plan.schema_version == 2
    assert plan.steps[0].command_spec is None
    assert plan.steps[0].proposed_command is None


def test_parses_a_valid_v2_plan_with_a_command_bearing_step():
    plan = parse_project_plan_v2(_plan(steps=[_step(), _command_step(step_id="s2")]), goal="goal")
    step = plan.steps[1]
    assert step.command_spec == CommandSpec(argv=("pytest",), cwd=".", purpose="Run the test suite.")
    assert step.proposed_command is None


# ---------------------------------------------------------------------------
# proposed_command is REJECTED in v2 -- never a harmless legacy echo.
# ---------------------------------------------------------------------------


def test_proposed_command_field_is_rejected():
    data = _plan(steps=[_step(proposed_command="pytest")])
    with pytest.raises(InvalidPlanResponseError, match="proposed_command"):
        parse_project_plan_v2(data, goal="goal")


def test_proposed_command_null_is_still_rejected_as_unknown_field():
    """Even a null proposed_command is rejected -- v2 has no such field at
    all, so its mere presence (regardless of value) is schema drift.
    """
    data = _plan(steps=[_step(proposed_command=None)])
    with pytest.raises(InvalidPlanResponseError, match="proposed_command"):
        parse_project_plan_v2(data, goal="goal")


# ---------------------------------------------------------------------------
# Command-bearing ActionType rules (COMMAND_BEARING_ACTION_TYPES).
# ---------------------------------------------------------------------------


def test_command_bearing_action_types_are_exactly_the_documented_set():
    assert COMMAND_BEARING_ACTION_TYPES == {
        ActionType.RUN_TESTS,
        ActionType.RUN_BUILD,
        ActionType.RUN_LINTER,
        ActionType.RUN_COMMAND,
        ActionType.INSTALL_DEPENDENCY,
        ActionType.RUN_PROJECT_COMMAND,
    }


@pytest.mark.parametrize(
    "action_type", ["run_tests", "run_build", "run_linter", "run_command", "install_dependency"]
)
def test_command_bearing_action_type_missing_command_spec_is_rejected(action_type):
    data = _plan(steps=[_step(proposed_action_type=action_type, target_paths=[], command_spec=None)])
    with pytest.raises(InvalidPlanResponseError, match="command_spec"):
        parse_project_plan_v2(data, goal="goal")


@pytest.mark.parametrize(
    "action_type", ["run_tests", "run_build", "run_linter", "run_command", "install_dependency"]
)
def test_command_bearing_action_type_with_valid_command_spec_is_accepted(action_type):
    data = _plan(
        steps=[
            _step(
                proposed_action_type=action_type,
                target_paths=[],
                command_spec={"argv": ["do-the-thing"], "cwd": ".", "purpose": ""},
            )
        ]
    )
    plan = parse_project_plan_v2(data, goal="goal")
    assert plan.steps[0].command_spec.argv == ("do-the-thing",)


@pytest.mark.parametrize(
    "action_type",
    [
        "read_file",
        "search_files",
        "create_file",
        "edit_file",
        "delete_file",
        "git_push",
        "git_commit",
        "deploy",
        "cloud_infrastructure_change",
        "financial_transaction",
        "live_trade",
    ],
)
def test_non_command_bearing_action_type_with_command_spec_is_rejected(action_type):
    """git_push/deploy/financial actions etc. are NOT command-bearing under
    v2 -- see orch.plan_model's COMMAND_BEARING_ACTION_TYPES docstring
    ("do not pretend everything is a shell command"). Attaching a
    command_spec to one is rejected, not silently accepted.
    """
    data = _plan(
        steps=[
            _step(
                proposed_action_type=action_type,
                target_paths=["a.py"] if "file" in action_type else [],
                command_spec={"argv": ["echo", "hi"], "cwd": ".", "purpose": ""},
            )
        ]
    )
    with pytest.raises(InvalidPlanResponseError, match="command_spec"):
        parse_project_plan_v2(data, goal="goal")


def test_non_command_bearing_action_type_with_null_command_spec_is_fine():
    data = _plan(steps=[_step(proposed_action_type="git_push", target_paths=[], command_spec=None)])
    plan = parse_project_plan_v2(data, goal="goal")
    assert plan.steps[0].command_spec is None


# ---------------------------------------------------------------------------
# Malformed CommandSpec -> InvalidPlanResponseError (never a raw traceback,
# never silently coerced).
# ---------------------------------------------------------------------------


def test_command_spec_empty_argv_is_rejected():
    data = _plan(steps=[_command_step(command_spec={"argv": [], "cwd": ".", "purpose": ""})])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_non_string_argv_item_is_rejected():
    data = _plan(steps=[_command_step(command_spec={"argv": ["pytest", 123], "cwd": ".", "purpose": ""})])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_absolute_cwd_is_rejected():
    data = _plan(steps=[_command_step(command_spec={"argv": ["pytest"], "cwd": "/etc", "purpose": ""})])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_dotdot_cwd_is_rejected():
    data = _plan(steps=[_command_step(command_spec={"argv": ["pytest"], "cwd": "..", "purpose": ""})])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_unknown_key_is_rejected():
    data = _plan(
        steps=[
            _command_step(
                command_spec={"argv": ["pytest"], "cwd": ".", "purpose": "", "shell": True}
            )
        ]
    )
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


@pytest.mark.parametrize("bad_key", ["shell", "shell_true", "execute_now", "permission", "approved"])
def test_command_spec_shell_and_permission_style_keys_are_rejected(bad_key):
    data = _plan(steps=[_command_step(command_spec={"argv": ["pytest"], bad_key: True})])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_not_an_object_is_rejected():
    data = _plan(steps=[_command_step(command_spec="pytest")])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_command_spec_shell_metacharacters_in_argv_are_accepted_as_literal_data():
    """argv entries are never shell-interpreted -- a metacharacter-looking
    string is just a literal argument, structurally valid.
    """
    data = _plan(steps=[_command_step(command_spec={"argv": ["echo", "a && b"], "cwd": "."})])
    plan = parse_project_plan_v2(data, goal="goal")
    assert plan.steps[0].command_spec.argv == ("echo", "a && b")


# ---------------------------------------------------------------------------
# AI-supplied permission/approval fields remain rejected in v2 (unchanged
# from v1's rule, re-verified against the v2 parser specifically).
# ---------------------------------------------------------------------------


def test_ai_supplied_permission_field_is_rejected():
    data = _plan()
    data["permission"] = "automatic"
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_ai_supplied_approved_field_on_a_step_is_rejected():
    data = _plan(steps=[_step(approved=True)])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


def test_unknown_step_field_is_rejected():
    data = _plan(steps=[_step(unexpected_field="whatever")])
    with pytest.raises(InvalidPlanResponseError):
        parse_project_plan_v2(data, goal="goal")


# ---------------------------------------------------------------------------
# No shell execution / no tokenization exists anywhere in this parse path.
# ---------------------------------------------------------------------------


def test_v2_parsing_never_invokes_a_subprocess(monkeypatch):
    import subprocess

    def _boom(*args, **kwargs):
        raise AssertionError("parse_project_plan_v2 must never invoke a subprocess")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)

    data = _plan(steps=[_step(), _command_step(step_id="s2")])
    parse_project_plan_v2(data, goal="goal")  # must not raise
