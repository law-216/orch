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


class ProviderError(OrchError):
    """Base class for controlled AI-provider integration errors.

    Ordinary, expected provider conditions (not installed, not
    authenticated, usage-limited, timed out, invalid response) are
    represented as data -- a `ProviderStatus` on an `AnalysisResponse` --
    rather than raised as exceptions. The exceptions below are for
    programmer/config-level problems instead (an unknown provider name, a
    snapshot too large to send, a malformed structured response the caller
    asked to have parsed directly).
    """


class ProviderNotImplementedError(ProviderError):
    """The requested provider/analyzer name has no implementation yet."""


class SnapshotTooLargeForAnalysisError(ProviderError):
    """The serialized project snapshot exceeds the maximum size allowed for AI analysis."""


class InvalidAnalysisResponseError(ProviderError):
    """A provider's structured project-analysis response was missing or malformed fields."""


class ConfigError(OrchError):
    """Orch's runtime configuration (config/global.yaml or an injected override) is invalid."""


class ProjectProfileWriteError(OrchError):
    """Writing a finalized project profile's `.orch/` directory failed.

    Raised only for the write phase itself (see `orch.project_finalize`).
    When this is raised, no `.orch/` directory was left behind and the
    project was not registered.
    """
