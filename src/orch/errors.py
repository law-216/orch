"""Controlled, user-facing exceptions for Orch.

These are raised for ordinary, expected failure conditions (bad paths,
already-initialized projects, corrupted local state) so that callers such as
the CLI can present a clean message instead of a raw traceback. They are not
meant to cover programming errors -- those should still raise normally.
"""

from __future__ import annotations


class OrchError(Exception):
    """Base class for all controlled Orch errors."""


class ProjectPathNotFoundError(OrchError):
    """The given project path does not exist."""


class ProjectPathNotADirectoryError(OrchError):
    """The given project path exists but is not a directory."""


class ProjectAlreadyInitializedError(OrchError):
    """The target project already has an `.orch/` directory."""


class RegistryCorruptionError(OrchError):
    """The global project registry could not be read as valid Orch data."""
