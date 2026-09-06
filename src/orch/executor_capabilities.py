"""The executor's action-type capability manifest -- one shared source of truth.

`EXECUTOR_SUPPORTED_ACTION_TYPES` used to live only in `orch.executor` as a
hard-coded constant, consulted solely at execution-refusal time. The
TaskFlow full-project smoke test showed the cost of that: the worker's
planning prompt (`orch.providers.prompt`) advertised the FULL
`orch.permissions.ActionType` vocabulary (~24 types), so an AI worker had
no way to know most of what it could propose would be refused outright at
execution time -- it discovered this only by trial and error, burning
iterations.

This module exists so the SAME manifest can be imported by
`orch.executor` (execution-time refusal, unchanged behavior),
`orch.orchestrator` (worker planning prompt, both freeform and roadmap
modes -- see `orch.providers.base.PlanRequest.supported_action_types`),
and `orch.roadmap_orchestrator` (stage manager prompt's structured
`capability_manifest` field) WITHOUT any of those three needing to import
`orch.executor` itself (which pulls in the full execution/crash-recovery
dependency graph -- unnecessary and undesirable for a prompt-building
call). `orch.executor.EXECUTOR_SUPPORTED_ACTION_TYPES` re-exports this
module's constant so every existing import site keeps working unchanged.
"""

from __future__ import annotations

from orch.permissions import ActionType

# The ONLY action types the executor may run automatically -- see
# `orch.executor`'s module docstring "SCOPE" for the full narrative of why
# this is a deliberately narrow subset of `orch.plan_model.COMMAND_BEARING_ACTION_TYPES`/
# the full `ActionType` vocabulary. Enabling a currently-excluded action
# type is a deliberate, future, reviewed change to this ONE set -- never
# an incidental side effect of a change elsewhere.
EXECUTOR_SUPPORTED_ACTION_TYPES: frozenset[ActionType] = frozenset(
    {
        ActionType.READ_FILE,
        ActionType.CREATE_FILE,
        ActionType.EDIT_FILE,
        ActionType.DELETE_FILE,
        ActionType.CREATE_DIRECTORY,
        ActionType.RUN_TESTS,
        ActionType.RUN_BUILD,
        ActionType.RUN_LINTER,
        ActionType.RUN_PROJECT_COMMAND,
    }
)

_CAPABILITY_DESCRIPTIONS: dict[ActionType, str] = {
    ActionType.READ_FILE: "read_file -- read a project file (no AI call; deterministic)",
    ActionType.CREATE_FILE: "create_file -- create a new file with AI-proposed content",
    ActionType.EDIT_FILE: "edit_file -- edit an existing file with AI-proposed content",
    ActionType.DELETE_FILE: "delete_file -- delete an existing file",
    ActionType.CREATE_DIRECTORY: "create_directory -- create a directory (and any missing parent directories)",
    ActionType.RUN_TESTS: (
        "run_tests -- run the current Python interpreter's 'pytest' or 'unittest' module directly "
        "(argv must be the trusted interpreter, then '-m pytest' or '-m unittest', e.g. "
        "[\"python\", \"-m\", \"pytest\", \"-q\"]); no standalone 'pytest'/'unittest' executable, no shell, "
        "no other module"
    ),
    ActionType.RUN_BUILD: "run_build -- run a pre-validated, structured build command",
    ActionType.RUN_LINTER: "run_linter -- run a pre-validated, structured lint command",
    ActionType.RUN_PROJECT_COMMAND: (
        "run_project_command -- run the current Python interpreter against a project module ('-m NAME') "
        "or project-relative script ('path/to/script.py'); no shell, no other executable"
    ),
}


def executor_capability_lines() -> tuple[str, ...]:
    """Short, stable, human-readable one-line-per-action-type descriptions
    of `EXECUTOR_SUPPORTED_ACTION_TYPES`, ordered by `ActionType` value.
    Used to render the capability manifest in both the worker planning
    prompt context and the stage manager prompt's structured field (see
    module docstring). Every entry here corresponds 1:1 with a member of
    `EXECUTOR_SUPPORTED_ACTION_TYPES` -- this dict is asserted complete by
    `tests/test_executor_capabilities.py`.
    """
    return tuple(
        _CAPABILITY_DESCRIPTIONS[action_type]
        for action_type in sorted(EXECUTOR_SUPPORTED_ACTION_TYPES, key=lambda a: a.value)
    )


def executor_capability_values() -> tuple[str, ...]:
    """The bare `ActionType.value` strings of `EXECUTOR_SUPPORTED_ACTION_TYPES`,
    sorted -- the structured form threaded into
    `orch.providers.manager_base.StageManagerGoalRequest.capability_manifest`.
    """
    return tuple(sorted(a.value for a in EXECUTOR_SUPPORTED_ACTION_TYPES))
