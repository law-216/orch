"""Deterministic, stable topological execution ordering for a `ProjectPlan`.

`orch.plan_model.PlanStep.depends_on` is part of the structured plan
contract, not decorative metadata -- `orch.executor` must actually execute
dependencies before their dependents, never merely the order steps happen
to appear in the AI's JSON response. This module computes that order as a
single, reusable, pure function, independent of execution itself, so a
future GUI can compute and display the same execution order (as a
separate structured property) without duplicating this logic, and so it
can be unit-tested without spinning up a real run.

STABILITY: when multiple steps are simultaneously ready (all their
dependencies, if any, already ordered), this always picks whichever one
appears EARLIEST in the plan's own original `steps` order -- this is what
makes the result deterministic and matches a human's intuitive reading of
"the plan, reordered only as much as dependencies require," not an
arbitrary valid topological order. Implemented as Kahn's algorithm with a
min-heap keyed by original index (the standard way to compute the
lexicographically-smallest-by-original-position topological order).

CYCLE SAFETY: `orch.plan_model.parse_project_plan`'s `_parse_steps` only
rejects a `depends_on` referencing an unknown `step_id` or a step
depending on itself -- it does NOT reject a longer cycle (e.g. A depends
on B, B depends on A), so a cycle CAN reach this module despite that
parse-time validation. `compute_execution_order` detects this itself
(Kahn's algorithm terminates having ordered fewer steps than exist
whenever a cycle is present) and raises `PlanDependencyCycleError` rather
than silently truncating the plan or guessing an order -- see
`orch.executor.check_start_eligibility`, which refuses to start a plan
whose execution order cannot be computed, before any mutation.
"""

from __future__ import annotations

import heapq

from orch.errors import OrchError
from orch.plan_model import PlanStep, ProjectPlan


class PlanDependencyCycleError(OrchError):
    """`ProjectPlan.steps`' `depends_on` graph contains a cycle.

    Raised by `compute_execution_order`. A cycle means no step in the
    cycle could ever legitimately run first, so there is no safe order to
    execute in -- see module docstring "CYCLE SAFETY".
    """


def compute_execution_order(plan: ProjectPlan) -> tuple[PlanStep, ...]:
    """Return `plan.steps` reordered so every dependency precedes its
    dependents, preserving original relative order among steps that are
    otherwise independent (see module docstring "STABILITY").

    Raises `PlanDependencyCycleError` if the `depends_on` graph contains a
    cycle. Never mutates `plan`; this is a pure function of its `steps`
    and their `depends_on` values.
    """
    steps = plan.steps
    index_by_id = {step.step_id: i for i, step in enumerate(steps)}

    in_degree: dict[str, int] = {step.step_id: len(step.depends_on) for step in steps}
    dependents: dict[str, list[str]] = {step.step_id: [] for step in steps}
    for step in steps:
        for dep_id in step.depends_on:
            dependents[dep_id].append(step.step_id)

    ready_heap: list[int] = [index_by_id[step.step_id] for step in steps if in_degree[step.step_id] == 0]
    heapq.heapify(ready_heap)

    ordered: list[PlanStep] = []
    while ready_heap:
        index = heapq.heappop(ready_heap)
        step = steps[index]
        ordered.append(step)
        for dependent_id in dependents[step.step_id]:
            in_degree[dependent_id] -= 1
            if in_degree[dependent_id] == 0:
                heapq.heappush(ready_heap, index_by_id[dependent_id])

    if len(ordered) != len(steps):
        unresolved = sorted(step_id for step_id, remaining in in_degree.items() if remaining > 0)
        raise PlanDependencyCycleError(
            "Plan steps form a dependency cycle and have no valid execution order: "
            f"{', '.join(unresolved)}."
        )

    return tuple(ordered)
