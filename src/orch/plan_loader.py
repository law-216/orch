"""Strict, read-only loading and discovery of saved `orch plan` state.

This is the read-layer counterpart to `orch.state` (which only writes a
`PersistedPlan`, and never reads one back) -- exactly the same relationship
`orch.project_loader` has to `orch.project_finalize`.

CRITICAL: a corrupt or unrecognized-schema plan file must NEVER be treated
as executable. Every function here either returns a fully-validated
`PersistedPlan` or raises a controlled `orch.errors.PlanStateCorruptionError`
/ `PlanNotFoundError` -- there is no partial/best-effort result. This is the
foundation a future `orch start` depends on to refuse acting on state it
cannot fully trust (see `orch.execution_preflight`).

Nothing here executes anything, edits a project file, or writes state --
this module only reads `.orch/state/plans/*.json`.
"""

from __future__ import annotations

import json
from pathlib import Path

from orch.errors import InvalidPlanResponseError, PlanNotFoundError, PlanStateCorruptionError
from orch.plan_model import PLAN_SCHEMA_VERSION, ProjectPlan, parse_project_plan
from orch.plan_permissions import PlanStepPermission
from orch.snapshot_fingerprint import SnapshotFingerprint
from orch.state import PLAN_STATE_SCHEMA_VERSION, PersistedPlan, plans_dir

# Every top-level key a saved plan file may contain -- exactly
# `PersistedPlan.to_dict`'s keys. An unrecognized key fails closed rather
# than being silently ignored, exactly like `orch.plan_model`'s AI-response
# schema: local state can drift (a hand-edited file, a future Orch version
# writing a field this one doesn't understand yet) just as easily as a
# provider response can.
_ALLOWED_PERSISTED_PLAN_KEYS: frozenset[str] = frozenset(
    {
        "plan_id",
        "schema_version",
        "project_name",
        "project_root",
        "goal",
        "created_at",
        "provider_used",
        "plan",
        "permissions",
        "fingerprint",
        "project_rules",
    }
)

# `ProjectPlan.to_dict()` includes "schema_version", which
# `orch.plan_model.parse_project_plan` does not accept (it is never part of
# a provider's raw response -- see that module's docstring). It is
# validated separately here, then stripped before delegating the rest of
# the nested plan object to `parse_project_plan`.
_NESTED_PLAN_EXTRA_KEYS: frozenset[str] = frozenset({"schema_version"})


def _require_dict(data: object, *, context: str) -> dict[str, object]:
    if not isinstance(data, dict):
        raise PlanStateCorruptionError(f"{context} must be a JSON object, got {type(data).__name__}.")
    return data


def _require_string(data: dict[str, object], key: str, *, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise PlanStateCorruptionError(f"{context} is missing a non-empty '{key}'.")
    return value


def _parse_nested_project_plan(data: object, *, expected_goal: str) -> ProjectPlan:
    """Parse the `"plan"` field of a saved plan file back into a `ProjectPlan`.

    `expected_goal` is the outer `PersistedPlan.goal` -- the trusted human
    goal that was already used to build this plan (see
    `orch.project_planning.finalize_plan`, which always sets
    `PersistedPlan.goal == PersistedPlan.plan.goal`). Reusing it here keeps
    the same trust rule `parse_project_plan` documents: `goal` is supplied
    by the caller, never read out of AI-shaped JSON, even when that JSON is
    now coming from Orch's own saved state rather than a live provider
    response.
    """
    obj = _require_dict(data, context="Saved plan field 'plan'")
    raw_schema_version = obj.get("schema_version")
    if raw_schema_version != PLAN_SCHEMA_VERSION:
        raise PlanStateCorruptionError(
            f"Saved plan's nested 'plan.schema_version' is {raw_schema_version!r}, but this version of "
            f"Orch only understands ProjectPlan schema_version {PLAN_SCHEMA_VERSION}. This plan cannot "
            "be safely loaded and must be re-created."
        )
    remainder = {k: v for k, v in obj.items() if k not in _NESTED_PLAN_EXTRA_KEYS}
    try:
        return parse_project_plan(remainder, goal=expected_goal)
    except InvalidPlanResponseError as exc:
        raise PlanStateCorruptionError(f"Saved plan field 'plan' is not a valid ProjectPlan: {exc}") from exc


def _parse_permissions(data: object) -> tuple[PlanStepPermission, ...]:
    if not isinstance(data, list):
        raise PlanStateCorruptionError("Saved plan field 'permissions' must be a list.")
    return tuple(PlanStepPermission.from_dict(item) for item in data)


def _parse_project_rules(data: object) -> tuple[str, ...]:
    if data is None:
        return ()
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise PlanStateCorruptionError("Saved plan field 'project_rules' must be a list of strings.")
    return tuple(data)


def parse_persisted_plan(data: object) -> PersistedPlan:
    """Strictly validate and convert a saved plan file's raw JSON object.

    Raises `PlanStateCorruptionError` for anything missing, mistyped, of an
    unsupported `schema_version`, or outside the closed top-level/nested
    schema. Never guesses a missing field and never silently drops an
    unrecognized one -- a saved plan is meant to be a safe input for a
    future execution engine, exactly like a freshly-parsed `ProjectPlan`
    (see `orch.plan_model`'s module docstring), so schema drift here must
    surface immediately rather than be quietly absorbed.
    """
    obj = _require_dict(data, context="Saved plan file")
    unexpected = sorted(set(obj.keys()) - _ALLOWED_PERSISTED_PLAN_KEYS)
    if unexpected:
        raise PlanStateCorruptionError(f"Unexpected field(s) in saved plan file: {', '.join(unexpected)}.")

    schema_version = obj.get("schema_version")
    if schema_version != PLAN_STATE_SCHEMA_VERSION:
        raise PlanStateCorruptionError(
            f"Saved plan has schema_version {schema_version!r}, but this version of Orch only "
            f"understands plan-state schema_version {PLAN_STATE_SCHEMA_VERSION}. Re-create this plan "
            "with a compatible Orch version before it can be used."
        )

    plan_id = _require_string(obj, "plan_id", context="Saved plan file")
    project_name = _require_string(obj, "project_name", context="Saved plan file")
    project_root = _require_string(obj, "project_root", context="Saved plan file")
    goal = _require_string(obj, "goal", context="Saved plan file")
    created_at = _require_string(obj, "created_at", context="Saved plan file")
    provider_used = obj.get("provider_used", "")
    if not isinstance(provider_used, str):
        raise PlanStateCorruptionError("Saved plan field 'provider_used' must be a string.")

    plan = _parse_nested_project_plan(obj.get("plan"), expected_goal=goal)
    permissions = _parse_permissions(obj.get("permissions", []))
    try:
        fingerprint = SnapshotFingerprint.from_dict(obj.get("fingerprint"))
    except (ValueError, KeyError, TypeError) as exc:
        raise PlanStateCorruptionError(f"Saved plan field 'fingerprint' is malformed: {exc}") from exc
    project_rules = _parse_project_rules(obj.get("project_rules"))

    return PersistedPlan(
        plan_id=plan_id,
        schema_version=schema_version,
        project_name=project_name,
        project_root=project_root,
        goal=goal,
        created_at=created_at,
        provider_used=provider_used,
        plan=plan,
        permissions=permissions,
        fingerprint=fingerprint,
        project_rules=project_rules,
    )


def _validate_id(plan_id: str) -> None:
    """Reject a `plan_id` that could ever resolve outside `plans_dir`.

    `plan_id` only ever legitimately comes from `orch.state.new_plan_id`
    (a bare `uuid.uuid4().hex`), but `load_plan` also accepts one from an
    external caller (a CLI argument, a future GUI request) -- so a
    path-separator or `..` component must never be allowed to turn
    `plans_dir(orch_dir) / f"{plan_id}.json"` into a path outside
    `.orch/state/plans/`. Fails via `PlanNotFoundError` (not a distinct
    validation error): from a caller's point of view, an invalid ID and a
    nonexistent one are the same "no such plan" outcome.
    """
    if not plan_id or plan_id in (".", "..") or "/" in plan_id or "\\" in plan_id:
        raise PlanNotFoundError(f"'{plan_id}' is not a valid plan ID.")


def _load_plan_file(path: Path) -> PersistedPlan:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlanStateCorruptionError(f"Could not read saved plan '{path}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlanStateCorruptionError(f"Saved plan '{path}' is not valid JSON: {exc}") from exc
    return parse_persisted_plan(data)


def load_plan(orch_dir: Path | str, plan_id: str) -> PersistedPlan:
    """Load `<orch_dir>/state/plans/<plan_id>.json`.

    Raises `PlanNotFoundError` if no such file exists (or `plan_id` is not
    a valid bare identifier), or `PlanStateCorruptionError` if it exists
    but fails strict validation. Never searches anywhere outside
    `<orch_dir>/state/plans/`.
    """
    _validate_id(plan_id)
    path = plans_dir(orch_dir) / f"{plan_id}.json"
    if not path.is_file():
        raise PlanNotFoundError(f"No saved plan with ID '{plan_id}' under '{plans_dir(orch_dir)}'.")
    return _load_plan_file(path)


def list_plans(orch_dir: Path | str) -> tuple[PersistedPlan, ...]:
    """Return every saved plan for this project, oldest first.

    Ordering is deterministic: by `created_at` (an ISO-8601 UTC timestamp,
    so lexicographic order is chronological order), with `plan_id` as a
    tiebreaker for two plans saved in the same instant. Returns an empty
    tuple if the project has no saved plans yet -- never raises for that.
    Only ever reads `*.json` files directly inside
    `<orch_dir>/state/plans/`; a `.tmp` file from an in-progress
    `orch.state.save_plan` write is deliberately skipped.
    """
    directory = plans_dir(orch_dir)
    if not directory.is_dir():
        return ()
    plans = [
        _load_plan_file(path) for path in sorted(directory.glob("*.json")) if not path.name.endswith(".tmp")
    ]
    return tuple(sorted(plans, key=lambda p: (p.created_at, p.plan_id)))


def get_most_recent_plan(orch_dir: Path | str) -> PersistedPlan | None:
    """Return the most recently created saved plan, or `None` if none exist."""
    plans = list_plans(orch_dir)
    return plans[-1] if plans else None
