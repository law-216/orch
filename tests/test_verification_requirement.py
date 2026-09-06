from __future__ import annotations

import sys

import pytest

from orch.errors import OrchestrationStateCorruptionError
from orch.verification_requirement import (
    RequiredVerificationCommand,
    any_command_satisfies_requirement,
    command_satisfies_requirement,
)

PYTHON = sys.executable


def test_round_trip_to_dict_and_back():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"), description="Full suite.")
    round_tripped = RequiredVerificationCommand.from_dict(req.to_dict())
    assert round_tripped == req


def test_from_dict_rejects_empty_argv():
    with pytest.raises(OrchestrationStateCorruptionError):
        RequiredVerificationCommand.from_dict({"action_type": "run_tests", "argv": []})


def test_from_dict_rejects_unexpected_field():
    with pytest.raises(OrchestrationStateCorruptionError):
        RequiredVerificationCommand.from_dict({"action_type": "run_tests", "argv": ["python"], "extra": 1})


def test_from_dict_requires_non_empty_action_type():
    with pytest.raises(OrchestrationStateCorruptionError):
        RequiredVerificationCommand.from_dict({"action_type": "", "argv": ["python", "-m", "pytest"]})


# ---------------------------------------------------------------------------
# MATCHING RULE: only argv[0] is interpreter-identity-normalized; every
# remaining argument must match exactly (never weakened) -- see module
# docstring "MATCHING RULE (never weaken)".
# ---------------------------------------------------------------------------


def test_exact_argv_match_satisfies():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert command_satisfies_requirement((PYTHON, "-m", "pytest", "-q"), req, python_executable=PYTHON)


def test_bare_python_satisfies_when_it_resolves_to_the_same_trusted_interpreter():
    """A worker may spell the interpreter as a bare `python` (resolving via
    PATH to the SAME real file as `python_executable`) and still satisfy a
    requirement authored with a different interpreter spelling -- only
    argv[0] identity is normalized.
    """
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    import shutil

    resolved = shutil.which("python")
    if resolved is None or __import__("os").path.realpath(resolved) != __import__("os").path.realpath(PYTHON):
        pytest.skip("bare 'python' does not resolve to the same interpreter running this test")
    assert command_satisfies_requirement(("python", "-m", "pytest", "-q"), req, python_executable=PYTHON)


def test_different_module_does_not_satisfy():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement((PYTHON, "-m", "unittest", "-q"), req, python_executable=PYTHON)


def test_dropped_flag_does_not_satisfy():
    """A worker cannot satisfy a requirement by proposing a materially
    different (here: missing '-q') command -- argument matching is never
    weakened, only the interpreter spelling is normalized.
    """
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement((PYTHON, "-m", "pytest"), req, python_executable=PYTHON)


def test_extra_flag_does_not_satisfy():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement((PYTHON, "-m", "pytest", "-q", "--extra"), req, python_executable=PYTHON)


def test_untrusted_interpreter_does_not_satisfy():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement(("some-other-python", "-m", "pytest", "-q"), req, python_executable=PYTHON)


def test_python_dash_c_does_not_satisfy_a_pytest_requirement():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement((PYTHON, "-c", "pass"), req, python_executable=PYTHON)


def test_empty_argv_never_satisfies():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    assert not command_satisfies_requirement((), req, python_executable=PYTHON)


def test_any_command_satisfies_requirement_true_when_one_candidate_matches():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    candidates = ((PYTHON, "-m", "unittest"), (PYTHON, "-m", "pytest", "-q"))
    assert any_command_satisfies_requirement(candidates, req, python_executable=PYTHON)


def test_any_command_satisfies_requirement_false_when_no_candidate_matches():
    req = RequiredVerificationCommand(action_type="run_tests", argv=(PYTHON, "-m", "pytest", "-q"))
    candidates = ((PYTHON, "-m", "unittest"), (PYTHON, "-c", "pass"))
    assert not any_command_satisfies_requirement(candidates, req, python_executable=PYTHON)
