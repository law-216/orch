from __future__ import annotations

from orch.run_model import CommandResult
from orch.test_result_extraction import extract_test_summary


def _result(stdout: str = "", stderr: str = "", *, timed_out: bool = False) -> CommandResult:
    return CommandResult(
        argv=("pytest", "-q"), cwd=".", return_code=0 if not stdout or "failed" not in stdout else 1,
        started_at="t0", completed_at="t1", stdout=stdout, stderr=stderr, timed_out=timed_out,
    )


def test_extracts_all_passed_summary():
    summary = extract_test_summary(_result("...\n23 passed in 0.42s\n"))
    assert summary is not None
    assert summary.passed == 23
    assert summary.failed == 0
    assert summary.all_passed is True


def test_extracts_mixed_summary():
    summary = extract_test_summary(_result("...\n3 passed, 1 failed, 2 skipped in 0.12s\n"))
    assert summary is not None
    assert (summary.passed, summary.failed, summary.skipped) == (3, 1, 2)
    assert summary.all_passed is False


def test_extracts_no_tests_ran():
    summary = extract_test_summary(_result("no tests ran in 0.00s\n"))
    assert summary is not None
    assert summary.passed == 0
    assert summary.collection_error is False


def test_extracts_collection_error():
    summary = extract_test_summary(_result("collected 0 items / 1 error\n"))
    assert summary is not None
    assert summary.collection_error is True
    assert summary.all_passed is False


def test_returns_none_for_unrelated_output():
    assert extract_test_summary(_result("hello world\n")) is None


def test_returns_none_for_timed_out_command():
    assert extract_test_summary(_result("3 passed in 0.1s", timed_out=True)) is None


def test_scans_from_the_end_to_avoid_traceback_false_positives():
    stdout = "Traceback shows 1 failed assertion somewhere\n...\n5 passed in 0.2s\n"
    summary = extract_test_summary(_result(stdout))
    assert summary is not None
    assert summary.passed == 5
    assert summary.failed == 0
