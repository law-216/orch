"""Generic, provider-agnostic permission policy for Orch.

This module defines the POLICY LAYER that decides whether a proposed action
may run automatically, requires a human to approve it first, or is denied
outright. It knows nothing about any specific AI provider, project, or
domain (e.g. it has no concept of Kalshi, Bitcoin, or trading) -- it only
reasons about generic action types and generic context (paths, whether an
action is bulk/destructive, remote, costly, or production-related).

This module does not execute anything. Future execution code is expected to
ask this module "what permission is required for this proposed action?" via
``PermissionEngine.evaluate`` before actually performing the action.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class ActionType(str, Enum):
    """The kinds of actions Orch may want to take on behalf of a user."""

    # Filesystem
    READ_FILE = "read_file"
    SEARCH_FILES = "search_files"
    CREATE_FILE = "create_file"
    EDIT_FILE = "edit_file"
    DELETE_FILE = "delete_file"
    CREATE_DIRECTORY = "create_directory"
    BULK_DELETE_FILES = "bulk_delete_files"
    BULK_DELETE_DIRECTORIES = "bulk_delete_directories"

    # Command execution
    RUN_COMMAND = "run_command"
    RUN_TESTS = "run_tests"
    RUN_BUILD = "run_build"
    RUN_LINTER = "run_linter"
    INSTALL_DEPENDENCY = "install_dependency"
    # A narrow, validated subset of `RUN_COMMAND`: launching the CURRENT
    # trusted Python interpreter against a module/script that structurally
    # resolves inside THIS project -- see `orch.project_command`. Never a
    # general-purpose command execution capability; `DEFAULT_ACTION_POLICY`'s
    # `AUTOMATIC` entry for this type is only ever reached AFTER
    # `orch.plan_permissions` has already run `orch.project_command.validate_project_command_spec`
    # and confirmed the proposal is safe -- see that module's docstring.
    RUN_PROJECT_COMMAND = "run_project_command"

    # Git
    GIT_STATUS = "git_status"
    GIT_DIFF = "git_diff"
    GIT_CREATE_BRANCH = "git_create_branch"
    GIT_COMMIT = "git_commit"
    GIT_PUSH = "git_push"
    GIT_MERGE = "git_merge"

    # Infrastructure / deployment
    DEPLOY = "deploy"
    CLOUD_INFRASTRUCTURE_CHANGE = "cloud_infrastructure_change"
    ACCESS_PRODUCTION_CREDENTIALS = "access_production_credentials"

    # Cost / financial
    PAID_API_USAGE = "paid_api_usage"
    FINANCIAL_TRANSACTION = "financial_transaction"
    LIVE_TRADE = "live_trade"


class PermissionOutcome(str, Enum):
    """The result of evaluating a proposed action against policy."""

    AUTOMATIC = "automatic"
    HUMAN_APPROVAL_REQUIRED = "human_approval_required"
    DENIED = "denied"


# Action types for which `target_path` should be checked against the
# registered project root.
_PATH_SENSITIVE_ACTIONS = frozenset(
    {
        ActionType.READ_FILE,
        ActionType.SEARCH_FILES,
        ActionType.CREATE_FILE,
        ActionType.EDIT_FILE,
        ActionType.DELETE_FILE,
        ActionType.CREATE_DIRECTORY,
    }
)

# Baseline classification for each action type, applied when none of the
# generic escalation flags on the ActionContext (bulk, remote, cost,
# production) apply. This is the "default policy" described in Orch's
# design docs and mirrored in config/global.yaml.
DEFAULT_ACTION_POLICY: dict[ActionType, PermissionOutcome] = {
    ActionType.READ_FILE: PermissionOutcome.AUTOMATIC,
    ActionType.SEARCH_FILES: PermissionOutcome.AUTOMATIC,
    ActionType.CREATE_FILE: PermissionOutcome.AUTOMATIC,
    ActionType.EDIT_FILE: PermissionOutcome.AUTOMATIC,
    ActionType.DELETE_FILE: PermissionOutcome.AUTOMATIC,
    ActionType.CREATE_DIRECTORY: PermissionOutcome.AUTOMATIC,
    ActionType.BULK_DELETE_FILES: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.BULK_DELETE_DIRECTORIES: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.RUN_COMMAND: PermissionOutcome.AUTOMATIC,
    ActionType.RUN_TESTS: PermissionOutcome.AUTOMATIC,
    ActionType.RUN_BUILD: PermissionOutcome.AUTOMATIC,
    ActionType.RUN_LINTER: PermissionOutcome.AUTOMATIC,
    ActionType.INSTALL_DEPENDENCY: PermissionOutcome.AUTOMATIC,
    ActionType.RUN_PROJECT_COMMAND: PermissionOutcome.AUTOMATIC,
    ActionType.GIT_STATUS: PermissionOutcome.AUTOMATIC,
    ActionType.GIT_DIFF: PermissionOutcome.AUTOMATIC,
    ActionType.GIT_CREATE_BRANCH: PermissionOutcome.AUTOMATIC,
    ActionType.GIT_COMMIT: PermissionOutcome.AUTOMATIC,
    ActionType.GIT_PUSH: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.GIT_MERGE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.DEPLOY: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.CLOUD_INFRASTRUCTURE_CHANGE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.ACCESS_PRODUCTION_CREDENTIALS: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.PAID_API_USAGE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.FINANCIAL_TRANSACTION: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
    ActionType.LIVE_TRADE: PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
}


def is_path_within_root(root: Path | str, target: Path | str) -> bool:
    """Return True if `target` is `root` itself or a descendant of it.

    Resolves both paths (following symlinks, collapsing `..`) before
    comparing, and compares by path *components* rather than raw string
    prefixes so that lookalike siblings (e.g. project root ``example`` vs.
    ``example-2``) can never be mistaken for a descendant.
    """
    root_resolved = Path(root).resolve()
    target_resolved = Path(target).resolve()

    if os.name == "nt":
        # Windows filesystem paths are case-insensitive.
        root_resolved = Path(os.path.normcase(str(root_resolved)))
        target_resolved = Path(os.path.normcase(str(target_resolved)))

    return target_resolved == root_resolved or root_resolved in target_resolved.parents


@dataclass(frozen=True)
class ActionContext:
    """Everything the permission engine needs to know about a proposed action.

    `target_path`, when set, is checked against the registered project root
    for path-sensitive actions. The remaining boolean flags let a caller
    flag a normally-automatic action as consequential for reasons the
    action type alone doesn't capture (e.g. an EDIT_FILE that happens to
    touch a production credentials file).
    """

    action_type: ActionType
    target_path: Path | str | None = None
    is_bulk: bool = False
    is_remote: bool = False
    may_incur_cost: bool = False
    involves_production: bool = False
    description: str = ""
    metadata: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class PermissionDecision:
    """The outcome of evaluating an ActionContext, with a human-readable reason."""

    outcome: PermissionOutcome
    reason: str

    @property
    def is_allowed(self) -> bool:
        return self.outcome == PermissionOutcome.AUTOMATIC

    @property
    def requires_human(self) -> bool:
        return self.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


# The real, always-on outcome of `PermissionEngine.evaluate`'s out-of-root
# branch below -- a hardcoded escalation, not something read from
# `config/global.yaml`'s descriptive `permissions.default_policy` section
# (that YAML is documentation only; see its own top-of-file comment and
# `orch.config.load_config`, which does not parse it). A dashboard Settings
# page must source "outside-project access" from THIS constant, kept next
# to the code it describes, never from the YAML -- see
# `orch.dashboard_settings`.
OUTSIDE_PROJECT_ROOT_POLICY = "human_approval_required"


class PermissionEngine:
    """Evaluates proposed actions against Orch's permission policy.

    A PermissionEngine is bound to a single registered project root. Any
    path-sensitive action targeting a path outside that root is escalated
    to human approval, regardless of the action type's baseline policy.
    """

    def __init__(
        self,
        project_root: Path | str,
        *,
        always_deny: frozenset[ActionType] = frozenset(),
        action_policy: dict[ActionType, PermissionOutcome] | None = None,
    ) -> None:
        """Create an engine.

        `always_deny` and `action_policy` are extension points for future
        policy customization (e.g. a user- or project-specific override).
        They default to "nothing explicitly denied" and Orch's built-in
        default policy, respectively.
        """
        self.project_root = Path(project_root).resolve()
        self._always_deny = always_deny
        self._action_policy = action_policy if action_policy is not None else DEFAULT_ACTION_POLICY

    def evaluate(self, context: ActionContext) -> PermissionDecision:
        action_type = context.action_type

        if action_type in self._always_deny:
            return PermissionDecision(
                PermissionOutcome.DENIED,
                f"Action type '{action_type.value}' is explicitly denied by policy.",
            )

        if context.target_path is not None and action_type in _PATH_SENSITIVE_ACTIONS:
            if not is_path_within_root(self.project_root, context.target_path):
                return PermissionDecision(
                    PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                    f"Target path '{context.target_path}' is outside the registered "
                    f"project root '{self.project_root}'.",
                )

        if context.is_bulk:
            return PermissionDecision(
                PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                "Bulk/destructive operations require human approval.",
            )

        if context.is_remote:
            return PermissionDecision(
                PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                "Actions involving remote or external systems require human approval.",
            )

        if context.may_incur_cost:
            return PermissionDecision(
                PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                "Actions that may incur additional paid usage require human approval.",
            )

        if context.involves_production:
            return PermissionDecision(
                PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                "Actions involving production resources require human approval.",
            )

        outcome = self._action_policy.get(action_type)
        if outcome is None:
            return PermissionDecision(
                PermissionOutcome.HUMAN_APPROVAL_REQUIRED,
                f"No default policy is defined for action type '{action_type.value}'; "
                "escalating to human approval by default.",
            )

        return PermissionDecision(
            outcome,
            f"Action type '{action_type.value}' is classified as '{outcome.value}' "
            "by default policy.",
        )
