"""A structured, bounded "required verification command" the STAGE MANAGER
may attach to a delegated `orch.worker_task.WorkerTask` -- see this
milestone's "MANAGER -> WORKER CONTRACT".

CONTEXT: a live GUI-first roadmap run's Final Verification stage failed
because the worker kept substituting read-only audits / `python -c` /
unrelated commands for an explicit instruction to run the complete pytest
suite -- free-text `WorkerTask.verification_expectations` alone gave the
worker no bounded, checkable contract to satisfy. `RequiredVerificationCommand`
is that contract: the manager proposes an EXACT argv (never Orch-authored,
never AI-authored-and-blindly-trusted either -- see
`orch.orchestrator._advance_worker_completed`'s pre-execution enforcement,
which checks the worker's PROPOSED plan against this, never executes this
argv itself), and Orch deterministically checks whether the worker's plan
actually includes a matching step before letting execution proceed -- "AI
proposes, Orch alone decides", applied to verification-command coverage
exactly like `orch.stage_evidence` applies it to acceptance-criterion
evidence.

MATCHING RULE (never weaken): `command_satisfies_requirement` normalizes
ONLY `argv[0]` -- both the requirement's and the candidate's -- to "is this
the trusted current Python interpreter" (reusing
`orch.project_command.is_trusted_python_executable`, the SAME identity rule
`run_tests`/`run_project_command` validation already uses). Every remaining
argument must match EXACTLY. This is deliberate: a worker may legitimately
spell the interpreter as `sys.executable`, a bare `"python"`, or `"python3"`
and still satisfy a requirement authored with any of those spellings, but it
may never substitute a materially different command (different module,
dropped/changed flags) and have that silently count as satisfying the
requirement.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.errors import OrchestrationStateCorruptionError
from orch.project_command import is_trusted_python_executable

_ALLOWED_KEYS: frozenset[str] = frozenset({"action_type", "argv", "cwd", "description"})
_MAX_ARGV_ITEMS = 20
_MAX_ARGV_ITEM_CHARS = 500
_MAX_DESCRIPTION_CHARS = 500


@dataclass(frozen=True)
class RequiredVerificationCommand:
    """One bounded, structured verification command a stage manager
    requires the worker's plan to include -- see module docstring.

    `action_type` is the bare `orch.permissions.ActionType` value string
    (e.g. `"run_tests"`) the command must be proposed under; `argv`/`cwd`
    mirror `orch.command_spec.CommandSpec` exactly (this is deliberately
    NOT a `CommandSpec` reference itself -- this dataclass lives in a
    manager-decision-adjacent module with no dependency on the worker's
    plan schema).
    """

    action_type: str
    argv: tuple[str, ...]
    cwd: str = "."
    description: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "action_type": self.action_type,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "description": self.description,
        }

    @staticmethod
    def from_dict(data: object) -> "RequiredVerificationCommand":
        if not isinstance(data, dict):
            raise OrchestrationStateCorruptionError(f"Malformed required verification command: {data!r}")
        unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unexpected:
            raise OrchestrationStateCorruptionError(
                f"Unexpected field(s) in required verification command: {', '.join(unexpected)}."
            )
        action_type = data.get("action_type")
        if not isinstance(action_type, str) or not action_type:
            raise OrchestrationStateCorruptionError("Required verification command is missing a non-empty 'action_type'.")
        raw_argv = data.get("argv")
        if not isinstance(raw_argv, list) or not raw_argv or not all(isinstance(a, str) and a for a in raw_argv):
            raise OrchestrationStateCorruptionError(
                "Required verification command field 'argv' must be a non-empty list of non-empty strings."
            )
        if len(raw_argv) > _MAX_ARGV_ITEMS:
            raise OrchestrationStateCorruptionError(
                f"Required verification command 'argv' has {len(raw_argv)} entries, exceeding the maximum of "
                f"{_MAX_ARGV_ITEMS}."
            )
        argv = tuple(a[:_MAX_ARGV_ITEM_CHARS] for a in raw_argv)
        cwd = data.get("cwd", ".")
        if not isinstance(cwd, str) or not cwd:
            raise OrchestrationStateCorruptionError("Required verification command field 'cwd' must be a non-empty string.")
        description = data.get("description", "")
        if not isinstance(description, str):
            raise OrchestrationStateCorruptionError("Required verification command field 'description' must be a string.")
        return RequiredVerificationCommand(
            action_type=action_type, argv=argv, cwd=cwd, description=description[:_MAX_DESCRIPTION_CHARS]
        )


def command_satisfies_requirement(
    argv: tuple[str, ...], requirement: RequiredVerificationCommand, *, python_executable: str | None
) -> bool:
    """True iff `argv` (a candidate command -- either a worker's proposed
    `CommandSpec.argv` or an observed `CommandEvidence.argv`) satisfies
    `requirement` -- see module docstring "MATCHING RULE (never weaken)".
    Only `argv[0]` is identity-normalized; every remaining argument must
    match exactly.
    """
    if not argv or not requirement.argv:
        return False
    if not is_trusted_python_executable(argv[0], python_executable):
        return False
    if not is_trusted_python_executable(requirement.argv[0], python_executable):
        # A requirement not authored with a trusted-interpreter placeholder
        # can never be satisfied -- fail closed rather than fall back to a
        # literal argv[0] string comparison that could accept an untrusted
        # interpreter.
        return False
    return tuple(argv[1:]) == tuple(requirement.argv[1:])


def any_command_satisfies_requirement(
    argv_candidates: "tuple[tuple[str, ...], ...]", requirement: RequiredVerificationCommand, *, python_executable: str | None
) -> bool:
    return any(command_satisfies_requirement(candidate, requirement, python_executable=python_executable) for candidate in argv_candidates)
