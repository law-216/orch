from __future__ import annotations

from orch.convergence import (
    NO_PROGRESS_THRESHOLD,
    ConvergenceRecord,
    evidence_fingerprint,
    is_equivalent_objective,
    objective_fingerprint,
    should_force_convergence_evaluation,
)


def test_objective_fingerprint_ignores_trivial_formatting():
    a = objective_fingerprint("Add real tests", "Replace the placeholder test.")
    b = objective_fingerprint("add real tests.", "replace the placeholder test")
    assert a == b


def test_objective_fingerprint_differs_for_different_content():
    a = objective_fingerprint("Add real tests", "x")
    b = objective_fingerprint("Investigate README", "y")
    assert a != b


def test_evidence_fingerprint_stable_for_identical_payload():
    payload = {"a": 1, "b": [1, 2, 3]}
    assert evidence_fingerprint(payload) == evidence_fingerprint(dict(payload))


def test_evidence_fingerprint_changes_with_material_content():
    assert evidence_fingerprint({"passed": 1}) != evidence_fingerprint({"passed": 2})


def _record(i: int, *, obj_fp: str = "fp", delta: bool = False) -> ConvergenceRecord:
    return ConvergenceRecord(
        iteration=i, objective_fingerprint=obj_fp, evidence_fingerprint_before="a", evidence_fingerprint_after="a" if not delta else "b",
        material_delta=delta, manager_decision_kind="delegate_task",
    )


def test_should_force_convergence_evaluation_requires_full_threshold():
    log = tuple(_record(i) for i in range(1, NO_PROGRESS_THRESHOLD))  # one short of threshold
    assert should_force_convergence_evaluation(log) is False


def test_should_force_convergence_evaluation_triggers_at_threshold():
    log = tuple(_record(i) for i in range(1, NO_PROGRESS_THRESHOLD + 1))
    assert should_force_convergence_evaluation(log) is True


def test_should_force_convergence_evaluation_false_if_any_material_delta():
    log = tuple(_record(i, delta=(i == 2)) for i in range(1, NO_PROGRESS_THRESHOLD + 1))
    assert should_force_convergence_evaluation(log) is False


def test_should_force_convergence_evaluation_false_if_objectives_differ():
    log = tuple(_record(i, obj_fp=f"fp{i}") for i in range(1, NO_PROGRESS_THRESHOLD + 1))
    assert should_force_convergence_evaluation(log) is False


def test_is_equivalent_objective_matches_recent_repeated_fingerprint():
    log = tuple(_record(i, obj_fp="shared") for i in range(1, NO_PROGRESS_THRESHOLD + 1))
    assert is_equivalent_objective("Add real tests", "x", tuple(
        ConvergenceRecord(iteration=r.iteration, objective_fingerprint=objective_fingerprint("Add real tests", "x"),
                           evidence_fingerprint_before=r.evidence_fingerprint_before, evidence_fingerprint_after=r.evidence_fingerprint_after,
                           material_delta=r.material_delta, manager_decision_kind=r.manager_decision_kind)
        for r in log
    )) is True


def test_is_equivalent_objective_false_for_short_log():
    log = tuple(_record(i) for i in range(1, NO_PROGRESS_THRESHOLD))
    assert is_equivalent_objective("Add real tests", "x", log) is False
