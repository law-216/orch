"""Phase 4B M8 -- trusted, user-local update channel preference.

TRUSTED USER-LOCAL, NEVER PROJECT-DERIVED: stored under `orch.user_dirs
.get_orch_home()`, exactly like `orch.provider_settings_service`'s
provider/billing overlay -- never under `.orch/`, a roadmap, `rules.md`, or
anywhere a project/AI worker could influence it. No orchestration/executor/
roadmap module imports this file; that is what actually enforces "project
files may never change it" -- there is no code path connecting the two.
Changing it is only ever done through `orch.api.routes.updates`'s
loopback-gated, `confirm`-required `PUT /updates/channel` route.

ATOMIC WRITES: same tmp-file + `os.replace` idiom as `orch
.provider_settings_service.save_user_provider_overlay` -- a crash mid-write
leaves the previous, still-valid file in place.

CORRUPTION FAILS CLOSED, NEVER SILENTLY RESET: a preferences file that
exists but cannot be parsed raises `UpdatePreferencesCorruptionError`
rather than silently falling back to the default channel -- mirrors every
other persisted-state module in this codebase (`orch.instance_lock`,
`orch.execution_lock`, `orch.project_registry`). A MISSING file (never
written yet) is the only case treated as "use the default" -- see
`load_preferences`.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from orch.errors import OrchError
from orch.updater.channels import DEFAULT_CHANNEL, UpdateChannel
from orch.user_dirs import get_orch_home

PREFERENCES_SCHEMA_VERSION = 1
_PREFERENCES_FILENAME = "update-preferences.json"
_PREFERENCES_KEYS = frozenset({"schema_version", "channel"})


class UpdatePreferencesCorruptionError(OrchError):
    """`<ORCH_HOME>/update-preferences.json` exists but is not valid Orch
    preferences data. Never guessed around -- see module docstring."""


def default_preferences_path(*, orch_home: Path | None = None) -> Path:
    return (orch_home if orch_home is not None else get_orch_home()) / _PREFERENCES_FILENAME


@dataclass(frozen=True)
class UpdatePreferences:
    schema_version: int
    channel: UpdateChannel

    def to_dict(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "channel": self.channel.value}

    @staticmethod
    def from_dict(data: object) -> "UpdatePreferences":
        if not isinstance(data, dict):
            raise UpdatePreferencesCorruptionError(f"Update preferences must be a JSON object, got {type(data).__name__}.")
        unexpected = sorted(set(data.keys()) - _PREFERENCES_KEYS)
        if unexpected:
            raise UpdatePreferencesCorruptionError(f"Unexpected field(s) in update preferences: {', '.join(unexpected)}.")
        missing = sorted(_PREFERENCES_KEYS - set(data.keys()))
        if missing:
            raise UpdatePreferencesCorruptionError(f"Update preferences is missing field(s): {', '.join(missing)}.")

        schema_version = data["schema_version"]
        if schema_version != PREFERENCES_SCHEMA_VERSION:
            raise UpdatePreferencesCorruptionError(
                f"Update preferences has schema_version {schema_version!r}, but this Orch version only "
                f"understands schema_version {PREFERENCES_SCHEMA_VERSION}."
            )
        channel_raw = data["channel"]
        if not isinstance(channel_raw, str):
            raise UpdatePreferencesCorruptionError("Update preferences field 'channel' must be a string.")
        try:
            channel = UpdateChannel(channel_raw)
        except ValueError:
            raise UpdatePreferencesCorruptionError(f"Update preferences 'channel' {channel_raw!r} is not recognized.") from None

        return UpdatePreferences(schema_version=schema_version, channel=channel)


def default_preferences() -> UpdatePreferences:
    return UpdatePreferences(schema_version=PREFERENCES_SCHEMA_VERSION, channel=DEFAULT_CHANNEL)


def load_preferences(path: Path | str | None = None) -> UpdatePreferences:
    """Return the current update preferences.

    A MISSING file (the common case -- most users never touch this)
    returns `default_preferences()` (channel `stable`) -- never an error.
    An EXISTING but unreadable/invalid file raises
    `UpdatePreferencesCorruptionError` -- never silently treated as "use
    the default" (see module docstring "CORRUPTION FAILS CLOSED").
    """
    resolved = Path(path) if path is not None else default_preferences_path()
    try:
        raw = resolved.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_preferences()
    except OSError as exc:
        raise UpdatePreferencesCorruptionError(f"Could not read update preferences '{resolved}': {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UpdatePreferencesCorruptionError(f"Update preferences '{resolved}' is not valid JSON: {exc}") from exc
    return UpdatePreferences.from_dict(data)


def save_preferences(preferences: UpdatePreferences, *, path: Path | str | None = None) -> None:
    """Atomically persist `preferences` -- same tmp-file + `os.replace`
    pattern as `orch.provider_settings_service.save_user_provider_overlay`.
    """
    resolved = Path(path) if path is not None else default_preferences_path()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = preferences.to_dict()

    tmp_path = resolved.with_name(resolved.name + f".tmp-{uuid.uuid4().hex}")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, resolved)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
