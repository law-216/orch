from __future__ import annotations

import pytest

from orch.execution_order import PlanDependencyCycleError, compute_execution_order
from orch.permissions import ActionType
from orch.plan_model import PlanStep, ProjectPlan


def _step(step_id: str, *, depends_on: tuple[str, ...] = ()) -> PlanStep:
    return PlanStep(
        step_id=step_id,
        title=step_id,
        description=step_id,
        proposed_action_type=ActionType.READ_FILE,
        depends_on=depends_on,
    )


def _plan(steps: tuple[PlanStep, ...]) -> ProjectPlan:
    return ProjectPlan(schema_version=2, goal="Goal.", summary="Summary.", steps=steps)


def test_no_dependencies_preserves_original_order():
    plan = _plan((_step("a"), _step("b"), _step("c")))
    order = compute_execution_order(plan)
    assert [s.step_id for s in order] == ["a", "b", "c"]


def test_dependency_correct_order_with_independents_preserved():
    """step_C depends on step_A; step_A and step_B are independent."""
    plan = _plan((_step("step_A"), _step("step_B"), _step("step_C", depends_on=("step_A",))))
    order = [s.step_id for s in compute_execution_order(plan)]
    assert order.index("step_A") < order.index("step_C")
    assert order == ["step_A", "step_B", "step_C"]


def test_forward_dependency_reorders_execution():
    """step_1 depends on step_3, which appears later in the plan's own list."""
    plan = _plan((_step("step_1", depends_on=("step_3",)), _step("step_2"), _step("step_3")))
    order = [s.step_id for s in compute_execution_order(plan)]
    assert order.index("step_3") < order.index("step_1")
    assert set(order) == {"step_1", "step_2", "step_3"}


def test_multiple_dependencies_all_must_precede():
    plan = _plan(
        (
            _step("a"),
            _step("b"),
            _step("c", depends_on=("a", "b")),
        )
    )
    order = [s.step_id for s in compute_execution_order(plan)]
    assert order.index("a") < order.index("c")
    assert order.index("b") < order.index("c")


def test_diamond_dependency_graph():
    plan = _plan(
        (
            _step("top"),
            _step("left", depends_on=("top",)),
            _step("right", depends_on=("top",)),
            _step("bottom", depends_on=("left", "right")),
        )
    )
    order = [s.step_id for s in compute_execution_order(plan)]
    assert order.index("top") < order.index("left")
    assert order.index("top") < order.index("right")
    assert order.index("left") < order.index("bottom")
    assert order.index("right") < order.index("bottom")


def test_stable_order_among_independents_uses_original_plan_position():
    """Two otherwise-independent, simultaneously-ready steps keep their
    original relative order rather than an arbitrary valid ordering.
    """
    plan = _plan((_step("z"), _step("y"), _step("x")))
    order = [s.step_id for s in compute_execution_order(plan)]
    assert order == ["z", "y", "x"]


def test_cycle_fails_safely():
    """A -> B -> A: parse-time validation only rejects self-loops and
    unknown references, so this multi-step cycle CAN reach this module --
    it must fail closed rather than silently truncate or guess an order.
    """
    a = _step("a", depends_on=("b",))
    b = _step("b", depends_on=("a",))
    plan = _plan((a, b))

    with pytest.raises(PlanDependencyCycleError):
        compute_execution_order(plan)


def test_larger_cycle_fails_safely():
    a = _step("a", depends_on=("c",))
    b = _step("b", depends_on=("a",))
    c = _step("c", depends_on=("b",))
    plan = _plan((a, b, c))

    with pytest.raises(PlanDependencyCycleError):
        compute_execution_order(plan)


def test_cycle_error_names_the_unresolved_steps():
    a = _step("a", depends_on=("b",))
    b = _step("b", depends_on=("a",))
    independent = _step("independent")
    plan = _plan((a, b, independent))

    with pytest.raises(PlanDependencyCycleError) as exc_info:
        compute_execution_order(plan)

    assert "a" in str(exc_info.value)
    assert "b" in str(exc_info.value)
    assert "independent" not in str(exc_info.value)


def test_never_mutates_plan():
    plan = _plan((_step("a"), _step("b", depends_on=("a",))))
    original_steps = plan.steps
    compute_execution_order(plan)
    assert plan.steps == original_steps
