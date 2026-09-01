from __future__ import annotations

import pytest

from orch.command_spec import CommandSpec
from orch.errors import InvalidCommandSpecError


# ---------------------------------------------------------------------------
# CommandSpec.from_dict / to_dict
# ---------------------------------------------------------------------------


def test_simple_argv_round_trips():
    spec = CommandSpec.from_dict({"argv": ["pytest"], "cwd": "."})
    assert spec.argv == ("pytest",)
    assert spec.cwd == "."
    assert spec.to_dict() == {"argv": ["pytest"], "cwd": ".", "purpose": ""}


def test_multiple_args_preserved_in_order():
    spec = CommandSpec.from_dict({"argv": ["pytest", "-k", "test_foo", "-v"]})
    assert spec.argv == ("pytest", "-k", "test_foo", "-v")


def test_empty_argv_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": []})


def test_missing_argv_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({})


def test_non_string_argv_entry_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest", 123]})


def test_empty_string_argv_entry_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest", ""]})


def test_cwd_dot_accepted():
    spec = CommandSpec.from_dict({"argv": ["pytest"], "cwd": "."})
    assert spec.cwd == "."


def test_cwd_defaults_to_dot():
    spec = CommandSpec.from_dict({"argv": ["pytest"]})
    assert spec.cwd == "."


def test_cwd_relative_subdir_accepted():
    spec = CommandSpec.from_dict({"argv": ["pytest"], "cwd": "src/pkg"})
    assert spec.cwd == "src/pkg"


@pytest.mark.parametrize("cwd", ["/etc", "/tmp/x", "C:/Windows", "C:\\Windows"])
def test_absolute_cwd_rejected(cwd):
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest"], "cwd": cwd})


@pytest.mark.parametrize("cwd", ["..", "../secret", "src/../../escape", "a/b/../../.."])
def test_dotdot_cwd_rejected(cwd):
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest"], "cwd": cwd})


def test_unknown_field_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest"], "shell": True})


def test_permission_field_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict({"argv": ["pytest"], "permission": "automatic"})


def test_not_a_dict_rejected():
    with pytest.raises(InvalidCommandSpecError):
        CommandSpec.from_dict(["pytest"])


# ---------------------------------------------------------------------------
# Shell metacharacters remain literal argv -- never interpreted.
# ---------------------------------------------------------------------------


def test_shell_metacharacters_survive_as_literal_argv_entries():
    spec = CommandSpec.from_dict({"argv": ["echo", "a && rm -rf /", "$(whoami)", "a|b"]})
    assert spec.argv == ("echo", "a && rm -rf /", "$(whoami)", "a|b")


def test_no_shell_execution_path_exists():
    """CommandSpec has no execute()/run() method and no shell=True concept
    anywhere in this module -- it is pure data. This regression-locks that
    fact so a future change cannot quietly add one without a reviewer
    noticing this test needs updating.
    """
    assert not hasattr(CommandSpec, "run")
    assert not hasattr(CommandSpec, "execute")


# ---------------------------------------------------------------------------
# No v1 -> CommandSpec derivation exists anywhere in this module.
#
# orch.command_spec deliberately provides no function that converts a
# PlanStep.proposed_command string into a CommandSpec -- see the module
# docstring's "SCHEMA-VERSION DECISION". This is regression-locked here so
# a future change cannot quietly reintroduce that conversion (even for a
# "safe-looking" string) without a reviewer noticing this test needs
# updating. See tests/test_run_creation.py and
# tests/test_execution_preflight.py for the behavioral consequences (no
# derivation happens, and a command-bearing v1 plan is never eligible).
# ---------------------------------------------------------------------------


def test_no_proposed_command_derivation_function_exists():
    import orch.command_spec as module

    assert not hasattr(module, "derive_command_spec_from_proposed_command")


def test_command_spec_module_has_no_shlex_dependency():
    """Tokenizing a v1 proposed_command string is exactly the behavior this
    module must never perform -- shlex has no legitimate use here anymore.
    """
    import orch.command_spec as module

    assert "shlex" not in vars(module)
