"""Orch's global, cross-project registry of known/initialized projects.

The registry is deliberately small and generic: it lets Orch answer "what
projects has this user initialized, and where do they live" without storing
any project-specific technical detail (that belongs in each project's own
`.orch/` directory) and without ever storing secrets.

Storage is a single JSON file in Orch's per-user data directory (see
`orch.user_dirs`). The file location is always overridable so tests never
touch a developer's real user data directory.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from orch.errors import RegistryCorruptionError
from orch.user_dirs import get_orch_home

SCHEMA_VERSION = 1
REGISTRY_FILENAME = "projects.json"

DEFAULT_INIT_STATUS = "initialized"


def default_registry_path() -> Path:
    """Return the default registry file location under Orch's user data dir."""
    return get_orch_home() / REGISTRY_FILENAME


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_root(root: Path | str) -> str:
    """Canonicalize a project root for equality comparisons.

    Windows filesystem paths are case-insensitive, so registry lookups
    normalize case there; other platforms compare resolved paths as-is.
    """
    resolved = Path(root).resolve()
    if os.name == "nt":
        return os.path.normcase(str(resolved))
    return str(resolved)


@dataclass(frozen=True)
class RegisteredProject:
    """A single project entry in the global registry."""

    project_id: str
    name: str
    root: str
    registered_at: str
    last_used_at: str | None = None
    init_status: str = DEFAULT_INIT_STATUS
    init_version: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @staticmethod
    def from_dict(data: object) -> "RegisteredProject":
        if not isinstance(data, dict):
            raise RegistryCorruptionError(f"Malformed project entry in registry: {data!r}")
        try:
            last_used_raw = data.get("last_used_at")
            return RegisteredProject(
                project_id=str(data["project_id"]),
                name=str(data["name"]),
                root=str(data["root"]),
                registered_at=str(data["registered_at"]),
                last_used_at=None if last_used_raw is None else str(last_used_raw),
                init_status=str(data.get("init_status", DEFAULT_INIT_STATUS)),
                init_version=str(data.get("init_version", "")),
            )
        except KeyError as exc:
            raise RegistryCorruptionError(f"Registry entry is missing required field: {exc}") from exc


class ProjectRegistry:
    """Reads and writes Orch's global project registry."""

    def __init__(self, registry_path: Path | str | None = None) -> None:
        self.registry_path = Path(registry_path) if registry_path is not None else default_registry_path()

    def load(self) -> list[RegisteredProject]:
        """Return all registered projects, or an empty list if none exist yet.

        Raises `RegistryCorruptionError` (a controlled OrchError, never a raw
        traceback) if the registry file exists but is not valid Orch data.
        """
        if not self.registry_path.exists():
            return []

        try:
            raw = self.registry_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RegistryCorruptionError(f"Could not read registry file: {exc}") from exc

        if not raw.strip():
            return []

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RegistryCorruptionError(f"Registry file is not valid JSON: {exc}") from exc

        if not isinstance(data, dict) or not isinstance(data.get("projects"), list):
            raise RegistryCorruptionError(
                "Registry file does not have the expected structure "
                "(a JSON object with a 'projects' list)."
            )

        return [RegisteredProject.from_dict(entry) for entry in data["projects"]]

    def list_projects(self) -> list[RegisteredProject]:
        return self.load()

    def find_by_root(self, root: Path | str) -> RegisteredProject | None:
        target = _normalize_root(root)
        for project in self.load():
            if _normalize_root(project.root) == target:
                return project
        return None

    def find_by_id(self, project_id: str) -> RegisteredProject | None:
        """Look up a registered project by its stable `project_id` (a
        `uuid4().hex` generated once at registration -- see
        `RegisteredProject`/`add_project`) rather than by filesystem root.

        This is the identifier a GUI/API should use: it never changes if a
        project is moved, and never exposes a raw filesystem path through
        a URL/request parameter (see `orch.api.deps.resolve_project`).
        """
        for project in self.load():
            if project.project_id == project_id:
                return project
        return None

    def add_project(
        self,
        root: Path | str,
        *,
        name: str | None = None,
        init_status: str = DEFAULT_INIT_STATUS,
        init_version: str = "",
    ) -> RegisteredProject:
        """Register a project, or return its existing entry if already registered.

        Deduplicates on canonical project root. Project names are not
        required to be globally unique.
        """
        resolved_root = Path(root).resolve()
        projects = self.load()

        existing = self.find_by_root(resolved_root)
        if existing is not None:
            return existing

        project = RegisteredProject(
            project_id=uuid.uuid4().hex,
            name=name or resolved_root.name,
            root=str(resolved_root),
            registered_at=_utc_now_iso(),
            last_used_at=None,
            init_status=init_status,
            init_version=init_version,
        )
        projects.append(project)
        self._save(projects)
        return project

    def _save(self, projects: list[RegisteredProject]) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "projects": [p.to_dict() for p in projects],
        }
        tmp_path = self.registry_path.with_name(self.registry_path.name + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.registry_path)
