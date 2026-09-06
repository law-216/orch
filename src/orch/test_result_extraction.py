"""Conservative, best-effort extraction of a bounded `TestResultSummary`
from a `orch.run_model.CommandResult`.

Deliberately NOT a full pytest-output parser -- see this milestone's design
notes "TEST RESULT EXTRACTION". Recognizes the common pytest terminal
summary line shapes (`"3 passed, 1 failed, 2 skipped in 0.12s"`,
`"5 passed in 0.03s"`, `"no tests ran in 0.00s"`, a bare `"1 error"`) and a
couple of collection-error markers. Returns `None` whenever it cannot
confidently parse a result -- the raw bounded `stdout`/`stderr` on
`CommandResult` always remains available as evidence regardless, so a
missed/ambiguous parse never hides information, it only means Orch does not
ALSO have a structured count for it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from orch.run_model import CommandResult

_COUNT_RE = re.compile(r"(?P<count>\d+)\s+(?P<label>passed|failed|skipped|error(?:s)?|xfailed|xpassed)\b")
_NO_TESTS_RE = re.compile(r"\bno tests ran\b", re.IGNORECASE)
_COLLECTION_ERROR_RE = re.compile(r"\berror(?:s)? during collection\b|\bcollected 0 items? / \d+ error", re.IGNORECASE)
# `pytest-subtests` reports its own separate "N subtests passed"/"N subtests
# failed" clause alongside the ordinary pytest summary (e.g. "9 passed, 48
# subtests passed in 0.65s") -- NOT counted by `_COUNT_RE` (that pattern
# requires the label immediately after the count; "subtests" sits between
# them here), so it needs its own bounded pattern. Best-effort, like the
# rest of this module: absent when not present, never required.
_SUBTESTS_RE = re.compile(r"(?P<count>\d+)\s+subtests?\s+(?P<label>passed|failed)\b", re.IGNORECASE)


@dataclass(frozen=True)
class TestResultSummary:
    """A bounded, structured account of one test-command result -- see
    module docstring. `raw_summary_line` is the single line the counts were
    parsed from (bounded, already part of `CommandResult.stdout`) -- kept
    so evidence rendering can show it without re-scanning the full output.
    """

    passed: int = 0
    failed: int = 0
    skipped: int = 0
    errors: int = 0
    collection_error: bool = False
    raw_summary_line: str = ""
    # `pytest-subtests` counts, when present in the SAME summary line --
    # see `_SUBTESTS_RE`. Zero (not None) when absent, like every other
    # count field here; never affects `all_passed` on its own (a subtest
    # failure already surfaces as an ordinary `failed` count on the
    # containing test).
    subtests_passed: int = 0
    subtests_failed: int = 0

    @property
    def all_passed(self) -> bool:
        return self.failed == 0 and self.errors == 0 and self.subtests_failed == 0 and not self.collection_error

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "errors": self.errors,
            "collection_error": self.collection_error,
            "raw_summary_line": self.raw_summary_line,
            "subtests_passed": self.subtests_passed,
            "subtests_failed": self.subtests_failed,
        }


def extract_test_summary(result: CommandResult) -> "TestResultSummary | None":
    """Best-effort, never-raising extraction. Returns `None` if `result`
    doesn't look like a test run's output at all (no recognizable summary
    line, no "no tests ran", no collection-error marker).
    """
    if result.timed_out:
        return None

    text = f"{result.stdout}\n{result.stderr}"

    if _COLLECTION_ERROR_RE.search(text):
        return TestResultSummary(collection_error=True, raw_summary_line=_last_nonblank_line(text))

    if _NO_TESTS_RE.search(text):
        return TestResultSummary(raw_summary_line=_last_nonblank_line(text))

    # Scan from the end -- pytest's own summary line is always the last
    # meaningful line of output; scanning forward could match an earlier,
    # unrelated occurrence of e.g. "1 failed" inside a traceback.
    for line in reversed(text.splitlines()):
        matches = list(_COUNT_RE.finditer(line))
        if not matches:
            continue
        counts = {"passed": 0, "failed": 0, "skipped": 0, "errors": 0}
        for m in matches:
            label = m.group("label").lower()
            count = int(m.group("count"))
            if label == "passed":
                counts["passed"] += count
            elif label == "failed":
                counts["failed"] += count
            elif label == "skipped":
                counts["skipped"] += count
            elif label.startswith("error"):
                counts["errors"] += count
            # xfailed/xpassed are intentionally not counted -- neither a
            # plain pass nor fail signal on their own.
        subtests_passed = 0
        subtests_failed = 0
        for sm in _SUBTESTS_RE.finditer(line):
            if sm.group("label").lower() == "passed":
                subtests_passed += int(sm.group("count"))
            else:
                subtests_failed += int(sm.group("count"))
        return TestResultSummary(
            passed=counts["passed"], failed=counts["failed"], skipped=counts["skipped"], errors=counts["errors"],
            raw_summary_line=line.strip(), subtests_passed=subtests_passed, subtests_failed=subtests_failed,
        )

    return None


def _last_nonblank_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""
