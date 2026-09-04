"""Strict, provider-independent, human-authored project roadmap definition.

`RoadmapDefinition` is the parsed, validated form of a project's
`.orch/roadmap.yaml` -- a human writes this file ONCE to define the
overall project goal and its exact ordered stages (see
`orch.roadmap_loader.load_roadmap_definition`, the only reader). Orch
itself NEVER writes or modifies this file (see this milestone's
"MIGRATION" requirement); no AI provider ever sees a raw form of it that
could be mistaken for something it is allowed to edit -- the manager/
worker only ever receive it as READ-ONLY, already-validated context (see
`orch.providers.manager_base.StageManagerGoalRequest.roadmap`).

STRICT, CLOSED SCHEMA (same posture as `orch.plan_model`/
`orch.manager_decision`): unrecognized top-level or per-stage fields fail
validation rather than being silently ignored. Bounded text/list sizes
guard against a runaway/malformed file. Stage IDs must be unique,
non-empty, kebab-case identifiers; stages are strictly ordered (the order
they appear in the file IS the stage order -- there is no separate
ordering field to disagree with it).

HUMAN-SUPPLIED ROADMAP IS AUTHORITATIVE: nothing in `orch.roadmap_orchestrator`
ever adds, removes, reorders, or rewrites a stage. See that module's
module docstring for how this is enforced structurally, not just by
convention.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from orch.errors import InvalidRoadmapDefinitionError

ROADMAP_SCHEMA_VERSION = 1

_MAX_NAME_CHARS = 200
_MAX_GOAL_CHARS = 4000
_MAX_STAGE_TITLE_CHARS = 200
_MAX_STAGE_OBJECTIVE_CHARS = 4000
_MAX_STAGE_NOTES_CHARS = 2000
_MAX_LIST_ITEMS = 20
_MAX_LIST_ITEM_CHARS = 2000
_MAX_STAGES = 50

_STAGE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

_ROADMAP_ALLOWED_KEYS: frozenset[str] = frozenset({"schema_version", "name", "goal", "stages"})
_STAGE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"id", "title", "objective", "acceptance_criteria", "constraints", "notes"}
)


@dataclass(frozen=True)
class RoadmapStage:
    """One human-defined, immutable stage. See module docstring.

    `acceptance_criteria`/`constraints` are bounded lists of short strings
    a human wrote to scope this stage -- rendered as read-only context for
    the stage manager (see `orch.providers.roadmap_prompt`), never
    something the manager/worker can edit or add to.
    """

    stage_id: str
    title: str
    objective: str
    acceptance_criteria: tuple[str, ...] = ()
    constraints: tuple[str, ...] = ()
    notes: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.stage_id,
            "title": self.title,
            "objective": self.objective,
            "acceptance_criteria": list(self.acceptance_criteria),
            "constraints": list(self.constraints),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class RoadmapDefinition:
    """A complete, strictly-validated, human-authored project roadmap."""

    schema_version: int
    name: str
    goal: str
    stages: tuple[RoadmapStage, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "goal": self.goal,
            "stages": [s.to_dict() for s in self.stages],
        }

    def stage_index(self, stage_id: str) -> int:
        for index, stage in enumerate(self.stages):
            if stage.stage_id == stage_id:
                return index
        raise KeyError(f"Roadmap has no stage '{stage_id}'.")

    @property
    def stage_ids(self) -> tuple[str, ...]:
        return tuple(s.stage_id for s in self.stages)


def _require_string(data: dict[str, object], key: str, *, max_chars: int, context: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise InvalidRoadmapDefinitionError(f"{context} is missing a non-empty '{key}'.")
    if len(value) > max_chars:
        raise InvalidRoadmapDefinitionError(
            f"{context} field '{key}' exceeds the maximum length of {max_chars} characters."
        )
    return value


def _optional_string(data: dict[str, object], key: str, *, max_chars: int, context: str) -> str:
    value = data.get(key, "")
    if not isinstance(value, str):
        raise InvalidRoadmapDefinitionError(f"{context} field '{key}' must be a string.")
    if len(value) > max_chars:
        raise InvalidRoadmapDefinitionError(
            f"{context} field '{key}' exceeds the maximum length of {max_chars} characters."
        )
    return value


def _string_list(data: dict[str, object], key: str, *, context: str) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list):
        raise InvalidRoadmapDefinitionError(f"{context} field '{key}' must be a list of strings.")
    if len(value) > _MAX_LIST_ITEMS:
        raise InvalidRoadmapDefinitionError(f"{context} field '{key}' has more than {_MAX_LIST_ITEMS} items.")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise InvalidRoadmapDefinitionError(f"{context} field '{key}' must contain only non-empty strings.")
        if len(item) > _MAX_LIST_ITEM_CHARS:
            raise InvalidRoadmapDefinitionError(
                f"{context} field '{key}' has an item exceeding {_MAX_LIST_ITEM_CHARS} characters."
            )
        items.append(item)
    return tuple(items)


def _parse_stage(data: object, *, index: int) -> RoadmapStage:
    if not isinstance(data, dict):
        raise InvalidRoadmapDefinitionError(f"Stage at index {index} must be a mapping.")
    unexpected = sorted(set(data.keys()) - _STAGE_ALLOWED_KEYS)
    if unexpected:
        raise InvalidRoadmapDefinitionError(
            f"Stage at index {index} has unexpected field(s): {', '.join(unexpected)}."
        )

    context = f"Stage at index {index}"
    raw_id = data.get("id")
    if not isinstance(raw_id, str) or not raw_id:
        raise InvalidRoadmapDefinitionError(f"{context} is missing a non-empty 'id'.")
    if not _STAGE_ID_PATTERN.match(raw_id):
        raise InvalidRoadmapDefinitionError(
            f"{context} has an invalid 'id' {raw_id!r} -- stage ids must be kebab-case "
            "(lowercase letters, digits, hyphens; must start with a letter or digit)."
        )

    title = _require_string(data, "title", max_chars=_MAX_STAGE_TITLE_CHARS, context=f"Stage '{raw_id}'")
    objective = _require_string(data, "objective", max_chars=_MAX_STAGE_OBJECTIVE_CHARS, context=f"Stage '{raw_id}'")
    acceptance_criteria = _string_list(data, "acceptance_criteria", context=f"Stage '{raw_id}'")
    constraints = _string_list(data, "constraints", context=f"Stage '{raw_id}'")
    notes = _optional_string(data, "notes", max_chars=_MAX_STAGE_NOTES_CHARS, context=f"Stage '{raw_id}'")

    return RoadmapStage(
        stage_id=raw_id,
        title=title,
        objective=objective,
        acceptance_criteria=acceptance_criteria,
        constraints=constraints,
        notes=notes,
    )


def parse_roadmap_definition(data: object) -> RoadmapDefinition:
    """Strictly validate and convert a roadmap's raw parsed-YAML mapping.

    Raises `InvalidRoadmapDefinitionError` for anything missing, mistyped,
    outside the closed schema, an unsupported `schema_version`, an empty
    stage list, more than `_MAX_STAGES` stages, a duplicate/malformed
    stage id, or any bounded field exceeding its limit. Never guesses a
    missing field.
    """
    if not isinstance(data, dict):
        raise InvalidRoadmapDefinitionError(f"Roadmap must be a mapping, got {type(data).__name__}.")
    unexpected = sorted(set(data.keys()) - _ROADMAP_ALLOWED_KEYS)
    if unexpected:
        raise InvalidRoadmapDefinitionError(f"Roadmap has unexpected top-level field(s): {', '.join(unexpected)}.")

    schema_version = data.get("schema_version", ROADMAP_SCHEMA_VERSION)
    if schema_version != ROADMAP_SCHEMA_VERSION:
        raise InvalidRoadmapDefinitionError(
            f"Roadmap has schema_version {schema_version!r}, but this version of Orch only understands "
            f"roadmap schema_version {ROADMAP_SCHEMA_VERSION}."
        )

    name = _require_string(data, "name", max_chars=_MAX_NAME_CHARS, context="Roadmap")
    goal = _require_string(data, "goal", max_chars=_MAX_GOAL_CHARS, context="Roadmap")

    raw_stages = data.get("stages")
    if not isinstance(raw_stages, list) or not raw_stages:
        raise InvalidRoadmapDefinitionError("Roadmap field 'stages' must be a non-empty list.")
    if len(raw_stages) > _MAX_STAGES:
        raise InvalidRoadmapDefinitionError(f"Roadmap has more than {_MAX_STAGES} stages.")

    stages = tuple(_parse_stage(item, index=i) for i, item in enumerate(raw_stages))
    seen_ids: set[str] = set()
    for stage in stages:
        if stage.stage_id in seen_ids:
            raise InvalidRoadmapDefinitionError(f"Duplicate stage id '{stage.stage_id}'.")
        seen_ids.add(stage.stage_id)

    return RoadmapDefinition(schema_version=schema_version, name=name, goal=goal, stages=stages)


def roadmap_fingerprint(definition: RoadmapDefinition) -> str:
    """A stable SHA-256 hex digest of the ENTIRE canonical
    `RoadmapDefinition` -- every field, including `schema_version`,
    `name`, `goal`, and, per stage in order, `stage_id`/`title`/
    `objective`/`acceptance_criteria`/`constraints`/`notes`. Any change to
    ANY of these changes the fingerprint.

    Used by `orch.roadmap_orchestrator.resume_roadmap_run` to fail closed
    if `.orch/roadmap.yaml` has changed since a roadmap run started -- see
    that module's docstring. Never a partial hash (e.g. just stage ids/
    order) -- editing acceptance criteria or constraints mid-run must be
    detected too.
    """
    canonical = json.dumps(definition.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
