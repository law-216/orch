"""Structured, provider-independent command representation for future safe execution.

`CommandSpec` is scaffolding for a FUTURE executor (`orch start`, not
implemented yet): a plain argument vector plus a project-relative working
directory, with no shell ever involved. Nothing in this module executes a
`CommandSpec` -- it only constructs and validates one. Compare
`orch.plan_model.PlanStep.proposed_command`, a free-text PROPOSAL string
with no defined tokenization boundary: quoting, `&&`, pipes, redirection,
and substitution all read as "just more text" to anything that hasn't
chosen to interpret them, which is exactly why a real executor must never
hand such a string to `subprocess.run(..., shell=True)`. `CommandSpec.argv`
is the alternative a future executor requires: `subprocess.run(argv,
shell=False)`, so nothing is ever interpreted by a shell.

SCHEMA-VERSION DECISION (ProjectPlan v1 vs. a future v2): this module
deliberately provides NO function that converts a `PlanStep.proposed_command`
string into a `CommandSpec` -- not even for a string that looks
unambiguous (`"pytest"`, `"npm test"`, `"python -m pytest"`). A ProjectPlan
schema v1 `proposed_command` was produced as human-readable planning text
under a schema that never promised anything about tokenization; treating
it as trusted argv would be an implicit, silent schema upgrade that never
actually happened. This holds regardless of how simple or shell-metacharacter-free
the string looks -- simplicity of a v1 string is not evidence it was ever
validated as argv, so no special case exists for it here.

    v1 (current): `proposed_command` is a planning-only free-text
        proposal. A step whose action requires running a command but only
        has a v1 `proposed_command` is NOT execution-ready -- see
        `orch.execution_preflight`, which blocks such a plan's eligibility
        entirely (never discovered only later, after a `RunRecord` already
        exists -- see `orch.run_creation`).
    v2 (future, NOT implemented in this milestone): a provider would emit
        a structured `CommandSpec` directly as part of the plan response,
        and only THAT structured, validated `CommandSpec` would ever be
        eligible for execution. `PLAN_SCHEMA_VERSION` would bump then, once
        something actually produces the new field -- see
        `orch.plan_model`'s module docstring. This milestone does not
        implement that provider-facing schema change; `CommandSpec` exists
        now purely as the target shape a v2 provider will need to satisfy.
"""

from __future__ import annotations

from dataclasses import dataclass

from orch.errors import InvalidCommandSpecError

_ALLOWED_KEYS: frozenset[str] = frozenset({"argv", "cwd", "purpose"})


@dataclass(frozen=True)
class CommandSpec:
    """A shell-free, project-relative command proposal.

    `argv` is executed directly (never via a shell) by a future executor --
    `argv[0]` is never split further, and no element is ever re-interpreted
    for metacharacters. `cwd` is always project-relative ("." for the
    project root); a future executor resolves it against the project root
    it is bound to, exactly like `PlanStep.target_paths`. This dataclass
    only describes a proposal: nothing here runs it.
    """

    argv: tuple[str, ...]
    cwd: str = "."
    purpose: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"argv": list(self.argv), "cwd": self.cwd, "purpose": self.purpose}

    @staticmethod
    def from_dict(data: object) -> "CommandSpec":
        """Strictly parse a `CommandSpec` JSON object.

        Raises `InvalidCommandSpecError` for a non-mapping, an unrecognized
        key, an empty/non-string-list `argv`, or a `cwd` that is absolute
        or escapes the project root via `..`. Never guesses a missing
        field.
        """
        if not isinstance(data, dict):
            raise InvalidCommandSpecError(f"CommandSpec must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _ALLOWED_KEYS)
        if unexpected:
            raise InvalidCommandSpecError(f"Unexpected field(s) in CommandSpec: {', '.join(unexpected)}.")

        argv_raw = data.get("argv")
        if not isinstance(argv_raw, list) or not argv_raw:
            raise InvalidCommandSpecError("CommandSpec field 'argv' must be a non-empty list of strings.")
        if not all(isinstance(item, str) and item for item in argv_raw):
            raise InvalidCommandSpecError("CommandSpec field 'argv' entries must all be non-empty strings.")

        cwd = data.get("cwd", ".")
        if not isinstance(cwd, str) or not cwd:
            raise InvalidCommandSpecError("CommandSpec field 'cwd' must be a non-empty string.")
        _validate_project_relative_cwd(cwd)

        purpose = data.get("purpose", "")
        if not isinstance(purpose, str):
            raise InvalidCommandSpecError("CommandSpec field 'purpose' must be a string.")

        return CommandSpec(argv=tuple(argv_raw), cwd=cwd, purpose=purpose)


def _validate_project_relative_cwd(cwd: str) -> None:
    normalized = cwd.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise InvalidCommandSpecError(f"CommandSpec field 'cwd' must be project-relative, got absolute: {cwd!r}.")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise InvalidCommandSpecError(f"CommandSpec field 'cwd' must not escape the project root: {cwd!r}.")
