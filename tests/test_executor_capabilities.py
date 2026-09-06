from __future__ import annotations

from orch.executor_capabilities import (
    EXECUTOR_SUPPORTED_ACTION_TYPES,
    executor_capability_lines,
    executor_capability_values,
)


def test_capability_lines_cover_every_supported_action_type():
    """See `executor_capability_lines`'s own docstring: this dict is
    asserted complete here, so a future addition to
    `EXECUTOR_SUPPORTED_ACTION_TYPES` can never silently ship without a
    matching capability description.
    """
    lines = executor_capability_lines()
    assert len(lines) == len(EXECUTOR_SUPPORTED_ACTION_TYPES)


def test_capability_values_are_bare_action_type_strings_sorted():
    values = executor_capability_values()
    assert values == tuple(sorted(a.value for a in EXECUTOR_SUPPORTED_ACTION_TYPES))


def test_run_tests_description_documents_trusted_interpreter_form():
    """See this milestone's "CAPABILITY MANIFEST DETAIL": the description
    must show the actual required form (trusted interpreter + '-m pytest'/
    '-m unittest'), not merely name the action type, and explicitly rule
    out depending on a standalone test-runner executable.
    """
    lines = executor_capability_lines()
    run_tests_line = next(line for line in lines if line.startswith("run_tests"))
    assert "-m" in run_tests_line
    assert "pytest" in run_tests_line
    assert "no standalone" in run_tests_line.lower()
