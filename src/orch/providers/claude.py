"""Claude Code CLI adapter -- Orch's first AI project analyzer provider.

This adapter invokes the user's locally installed, authenticated Claude
Code CLI in non-interactive mode (conceptually
``claude -p ... --output-format json``) to analyze a project snapshot. It
never uses the Anthropic API SDK, never sends HTTP requests to Anthropic
directly, and never requires an ``ANTHROPIC_API_KEY``. It is designed to
work only through a user's existing Claude Code installation/subscription.

Isolation for this analysis mode:
  - The child process's working directory is an Orch-controlled, disposable
    temporary directory -- never the target project root -- and the
    target project's path is never passed to Claude via ``--add-dir`` or
    any other flag. Claude only ever sees what Orch put in the prompt (the
    serialized snapshot); `AnalysisRequest` does not even carry a project
    root path, so this adapter has no way to read the target project
    independently.
  - ``--disallowedTools`` is passed with a conservative list of Claude
    Code's built-in tool names, to reduce the chance of Claude attempting
    file or command access during analysis.
  - Known limitation: this is a process-level and permission-configuration
    restriction, not an OS/kernel sandbox. It relies on Claude Code's own
    tool-permission enforcement rather than a separate isolation layer
    Orch controls. A future coding-worker mode (not implemented in this
    milestone) is expected to run in a fundamentally different mode, with
    the project itself as Claude's working directory and normal tool
    access, under Orch's permission engine (see `orch.permissions`).

Subscription-only safety: when `subscription_only` is True (Orch's
default -- see `config/global.yaml`'s `billing` section), the child
process environment strips variables that could redirect Claude Code to
separately billed API/cloud-provider authentication (see
`BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY`). The parent process's `os.environ`
is never modified -- only the dict passed to the child subprocess is.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping

from orch.change_set import ChangeSet
from orch.errors import (
    InvalidAnalysisResponseError,
    InvalidChangeSetError,
    InvalidPlanResponseError,
    SnapshotTooLargeForAnalysisError,
)
from orch.plan_model import parse_project_plan
from orch.project_analysis import parse_project_analysis
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    PlanRequest,
    PlanResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
    ReconciliationRequest,
)
from orch.providers.change_generation import ChangeGenerationRequest, ChangeGenerationResponse
from orch.providers.domain import ProviderConnectionType, ProviderIdentity, ProviderVendor
from orch.providers.prompt import (
    build_analysis_prompt,
    build_change_generation_prompt,
    build_planning_prompt,
    build_reconciliation_prompt,
)

DEFAULT_EXECUTABLE_NAME = "claude"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000

# Variables that could redirect Claude Code to separately billed API/cloud
# authentication instead of the user's Claude Code subscription session.
# Kept as an explicit, documented allowlist-of-blocklist rather than a
# heuristic prefix match, so additions are a deliberate, reviewed decision
# (see the module docstring and Orch's `billing.subscription_only` policy).
BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
    }
)

# Best-effort tool restriction for the analysis call (see module docstring
# isolation note -- this is not a kernel sandbox). Names match Claude
# Code's documented built-in tool names as of this writing.
ANALYSIS_DISALLOWED_TOOLS = (
    "Bash",
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "Glob",
    "Grep",
    "WebFetch",
    "WebSearch",
    "Task",
    "TodoWrite",
)

# Small, explicit, testable heuristics -- not guaranteed to catch every
# phrasing Claude Code might ever use. If confidence is insufficient, Orch
# classifies the failure as FAILED rather than falsely claiming a specific
# status (see module docstring and the analyze() error-classification
# order below).
_USAGE_LIMIT_MARKERS = (
    "usage limit",
    "usage_limit",
    "rate limit exceeded",
    "quota exceeded",
    "limit reached",
)

_AUTH_REQUIRED_MARKERS = (
    "not logged in",
    "please log in",
    "claude login",
    "/login",
    "authentication required",
    "please authenticate",
    "invalid api key",
    "log in to claude",
)


def _looks_like_usage_limit(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _USAGE_LIMIT_MARKERS)


def _looks_like_auth_required(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _AUTH_REQUIRED_MARKERS)


def _strip_markdown_fence(text: str) -> str:
    """Strip a single leading/trailing ``` fence, if present.

    Claude is explicitly instructed not to use fences; this is a small,
    defensive allowance for that instruction being followed imperfectly.
    It never substitutes for strict JSON parsing and schema validation --
    those still run on whatever this returns.
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            stripped = stripped[first_newline + 1 :]
        if stripped.endswith("```"):
            stripped = stripped[:-3]
    return stripped.strip()


def _as_plan_response(response: AnalysisResponse) -> PlanResponse:
    """Convert a transport-level `AnalysisResponse` (unavailable/timeout/etc.)
    into the equivalent `PlanResponse`, for `plan()`'s error paths that
    share `_run_subprocess` with `analyze`/`reconcile`. Never called for a
    successful response -- `_interpret_plan_result` below builds the
    SUCCESS case directly.
    """
    return PlanResponse(
        status=response.status,
        provider_name=response.provider_name,
        session_id=response.session_id,
        message=response.message,
        diagnostic=response.diagnostic,
    )


def build_child_environment(
    *, subscription_only: bool, base_env: Mapping[str, str]
) -> dict[str, str]:
    """Return a new environment dict safe to pass to the Claude Code child process.

    Never mutates `base_env`. When `subscription_only` is True, strips
    variables in `BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY` (matched
    case-insensitively by name) so the child process cannot be redirected
    to separately billed API/cloud-provider authentication. All other
    values -- `PATH`, user profile/home variables, terminal-related
    values, etc. -- pass through unchanged.
    """
    child_env = dict(base_env)
    if subscription_only:
        for key in list(child_env.keys()):
            if key.upper() in BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY:
                del child_env[key]
    return child_env


# Values `claude auth status --json`'s `authMethod` field is confirmed
# (against the real installed `claude` CLI, no model call) to report for a
# genuine Claude.ai/Claude Code SUBSCRIPTION session, as opposed to
# `ANTHROPIC_API_KEY`/`apiKeyHelper`-based billing (see that command's
# own `--bare` mode documentation, which explicitly separates "OAuth and
# keychain" from "ANTHROPIC_API_KEY or apiKeyHelper"). Deliberately an
# allowlist, not a blocklist: an unrecognized/future value fails closed,
# exactly like `orch.providers.codex_account`'s "BIAS TOWARD FAIL-CLOSED".
_SUBSCRIPTION_AUTH_METHODS: frozenset[str] = frozenset({"claude.ai"})

# `subscriptionType` values confirmed (against the real installed CLI, no
# model call) to be a genuine, INCLUDED Claude subscription plan.
# Deliberately minimal -- "do not guess unknown auth types" (see this
# milestone's report): add a new value here ONLY after confirming it
# against a real account of that exact subscription type; until then, an
# unrecognized type (even with a verified `authMethod == "claude.ai"`)
# fails closed rather than being silently treated as safe.
_KNOWN_INCLUDED_SUBSCRIPTION_TYPES: frozenset[str] = frozenset({"pro"})


def check_claude_subscription_auth(
    *,
    executable: str,
    cwd: str,
    env: dict[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[bool, str, dict[str, object]]:
    """Read-only, no-model-call audit of the LOCAL Claude Code CLI's
    authentication source, via `claude auth status --json` (a real,
    documented, machine-readable command -- confirmed against the
    installed CLI).

    Returns `(is_safe, reason, details)`: `is_safe=True` only when
    `loggedIn=True`, `authMethod` is a recognized subscription value (see
    `_SUBSCRIPTION_AUTH_METHODS`), AND `subscriptionType` is a known,
    verified INCLUDED plan (see `_KNOWN_INCLUDED_SUBSCRIPTION_TYPES`) --
    anything missing, malformed, or unrecognized (including an
    API-key-based `authMethod` or an unrecognized subscription tier) fails
    closed with `is_safe=False`. `details` is a small, bounded, redacted
    mapping (`authMethod`, `subscriptionType`, `loggedIn` -- never an
    email, org ID, or token) suitable both for a readiness report and for
    a caller (see `ClaudeCodeAnalyzer._run_auth_check`) to distinguish
    "auth source itself unverified" from "auth source verified, but plan
    tier unrecognized".

    Wired into `ClaudeCodeAnalyzer.analyze`/`reconcile`/`plan`/
    `generate_change_set` via the injectable `auth_checker` constructor
    parameter (production default is this exact function) -- see that
    class's docstring "AUTH_CHECKER".
    """
    command = [executable, "auth", "status", "--json"]
    try:
        result = runner(
            command, cwd=cwd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_seconds,
        )
    except FileNotFoundError:
        return False, "Claude Code executable could not be launched for the auth-status check.", {}
    except subprocess.TimeoutExpired:
        return False, "Could not verify Claude Code's authentication status in time.", {}
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Could not verify Claude Code's authentication status: {exc}", {}

    try:
        status = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False, "Claude Code's auth-status output could not be parsed.", {}
    if not isinstance(status, dict):
        return False, "Claude Code's auth-status output was not a JSON object.", {}

    logged_in = status.get("loggedIn")
    auth_method = status.get("authMethod")
    subscription_type = status.get("subscriptionType")
    details = {
        "loggedIn": logged_in if isinstance(logged_in, bool) else None,
        "authMethod": auth_method if isinstance(auth_method, str) else None,
        "subscriptionType": subscription_type if isinstance(subscription_type, str) else None,
    }

    if logged_in is not True:
        return False, "Claude Code is not logged in.", details
    if not isinstance(auth_method, str) or auth_method not in _SUBSCRIPTION_AUTH_METHODS:
        return False, f"Claude Code's auth method ('{auth_method or 'unknown'}') is not a recognized subscription session.", details
    if not isinstance(subscription_type, str) or subscription_type not in _KNOWN_INCLUDED_SUBSCRIPTION_TYPES:
        return False, f"Claude Code's subscription type ('{subscription_type or 'unknown'}') is not a recognized included plan.", details
    return True, "", details


class ClaudeCodeAnalyzer(ProjectAnalyzer):
    """Claude Code CLI-based `ProjectAnalyzer` for read-only project analysis.

    Subprocess execution is injectable via `runner` and executable
    resolution via `which`, so tests never need a real Claude Code
    installation or a real subprocess call.

    AUTH_CHECKER: when `subscription_only` is True (the default), EVERY
    real invocation (`analyze`/`reconcile`/`plan`/`generate_change_set`)
    is preceded by a subscription-authentication preflight via the
    injectable `auth_checker` parameter (production default:
    `check_claude_subscription_auth`) -- mirrors
    `orch.providers.codex.CodexAnalyzer`'s always-on `codex doctor --json`
    preflight exactly: refuse BEFORE ever launching a real Claude model
    call, never after. `auth_checker` is called with THIS analyzer's own
    `runner`/`timeout_seconds`, so tests that inject a fake `runner`
    without caring about the auth preflight specifically should ALSO
    inject a deterministic `auth_checker` (see
    `tests/test_provider_claude.py`'s shared `_make_analyzer` helper,
    which does this by default) -- this is a clean, explicit test seam,
    never a production weakening: the PRODUCTION default is always the
    real, real-CLI-verified `check_claude_subscription_auth`.
    """

    name = "claude"

    # See `orch.providers.domain` module docstring -- vendor/connection-type
    # identity, additive alongside `name` above. Never used for routing,
    # auth, or billing decisions in this milestone.
    identity = ProviderIdentity(
        vendor=ProviderVendor.ANTHROPIC,
        connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
        display_name="Claude Code",
    )

    def __init__(
        self,
        *,
        executable: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        auth_checker: Callable[..., tuple[bool, str, dict[str, object]]] = check_claude_subscription_auth,
        env_provider: Callable[[], Mapping[str, str]] | None = None,
        subscription_only: bool = True,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    ) -> None:
        self._executable_name = executable or DEFAULT_EXECUTABLE_NAME
        self._which = which
        self._runner = runner
        # See class docstring "AUTH_CHECKER". Same call signature as
        # `check_claude_subscription_auth` -- `(executable, cwd, env,
        # runner, timeout_seconds) -> (is_safe, reason, details)`.
        self.auth_checker = auth_checker
        self._env_provider = env_provider or (lambda: os.environ)
        self.subscription_only = subscription_only
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes

    def _resolve_executable(self) -> str | None:
        return self._which(self._executable_name)

    def _run_auth_check(self, executable: str, cwd: str, env: dict[str, str]) -> AnalysisResponse | None:
        """Subscription-authentication preflight. Returns `None` when safe
        to proceed, otherwise a controlled `AnalysisResponse` to return
        immediately, WITHOUT ever invoking a real Claude model call.

        Status mapping: any check-level failure where the auth SOURCE
        itself is not a positively-verified subscription session (not
        logged in, wrong/unknown `authMethod`, launch/timeout/parse
        failure) -> `AUTH_REQUIRED`. A positively-verified subscription
        auth source (`authMethod == "claude.ai"`, `loggedIn == True`)
        whose `subscriptionType` is not on the known-included allowlist
        -> `BILLING_UNCERTAIN` (the auth itself is real; Orch just will
        not guess that an unrecognized plan tier is safe).
        """
        is_safe, reason, details = self.auth_checker(
            executable=executable, cwd=cwd, env=env, runner=self._runner, timeout_seconds=self.timeout_seconds,
        )
        if is_safe:
            return None

        auth_source_verified = details.get("authMethod") in _SUBSCRIPTION_AUTH_METHODS and details.get("loggedIn") is True
        status = ProviderStatus.BILLING_UNCERTAIN if auth_source_verified else ProviderStatus.AUTH_REQUIRED
        return AnalysisResponse(
            status=status, provider_name=self.name,
            message=reason or "Claude Code's subscription authentication could not be verified; refusing to risk unintended billing.",
        )

    def check_availability(self) -> ProviderAvailability:
        resolved = self._resolve_executable()
        if not resolved:
            return ProviderAvailability(
                False,
                f"Claude Code CLI ('{self._executable_name}') was not found on PATH.",
            )
        return ProviderAvailability(True)

    def _build_command(self, prompt: str, executable: str) -> list[str]:
        return [
            executable,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--disallowedTools",
            ",".join(ANALYSIS_DISALLOWED_TOOLS),
        ]

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    "Claude Code provider is unavailable: "
                    f"{availability.reason or 'not installed.'}"
                ),
            )

        try:
            prompt = build_analysis_prompt(
                request.snapshot, max_snapshot_bytes=self.max_snapshot_bytes
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Project snapshot is too large to send for AI analysis.",
                diagnostic=str(exc),
            )

        return self._run_prompt(prompt, scratch_prefix="orch-claude-analysis-")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    "Claude Code provider is unavailable: "
                    f"{availability.reason or 'not installed.'}"
                ),
            )

        try:
            prompt = build_reconciliation_prompt(
                request.original_analysis,
                request.human_answers,
                request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Project snapshot is too large to send for AI reconciliation.",
                diagnostic=str(exc),
            )

        return self._run_prompt(prompt, scratch_prefix="orch-claude-reconciliation-")

    def plan(self, request: PlanRequest) -> PlanResponse:
        availability = self.check_availability()
        if not availability.available:
            return PlanResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    "Claude Code provider is unavailable: "
                    f"{availability.reason or 'not installed.'}"
                ),
            )

        try:
            prompt = build_planning_prompt(
                request.goal,
                request.project,
                request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes,
                advisory_decomposition=request.advisory_decomposition,
                supported_action_types=request.supported_action_types,
                human_answers=request.human_answers,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return PlanResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Project snapshot is too large to send for AI planning.",
                diagnostic=str(exc),
            )

        executable = self._resolve_executable()
        assert executable is not None  # already checked by check_availability() above
        command = self._build_command(prompt, executable)
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        scratch_dir = tempfile.mkdtemp(prefix="orch-claude-planning-")
        try:
            if self.subscription_only:
                auth_response = self._run_auth_check(executable, scratch_dir, child_env)
                if auth_response is not None:
                    return _as_plan_response(auth_response)

            outcome = self._run_subprocess(command, scratch_dir, child_env)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

        if isinstance(outcome, AnalysisResponse):
            return _as_plan_response(outcome)
        return self._interpret_plan_result(outcome, goal=request.goal)

    def generate_change_set(self, request: ChangeGenerationRequest) -> ChangeGenerationResponse:
        """Run a single, strictly-scoped change-generation attempt for ONE
        mutating `PlanStep` (see `orch.providers.change_generation`).

        Mirrors `plan()`'s transport exactly -- same isolation (disposable
        scratch cwd, no `--add-dir`, subscription-only env stripping), same
        JSON-parsing pipeline -- but the response is parsed via
        `orch.change_set.ChangeSet.from_dict`'s strict schema instead of
        `orch.plan_model.parse_project_plan`. Never gives this (or any)
        provider filesystem or command access -- see module docstring.
        """
        availability = self.check_availability()
        if not availability.available:
            return ChangeGenerationResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    "Claude Code provider is unavailable: "
                    f"{availability.reason or 'not installed.'}"
                ),
            )

        prompt = build_change_generation_prompt(request)
        executable = self._resolve_executable()
        assert executable is not None  # already checked by check_availability() above
        command = self._build_command(prompt, executable)
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        scratch_dir = tempfile.mkdtemp(prefix="orch-claude-changegen-")
        try:
            if self.subscription_only:
                auth_response = self._run_auth_check(executable, scratch_dir, child_env)
                if auth_response is not None:
                    return ChangeGenerationResponse(
                        status=auth_response.status,
                        provider_name=auth_response.provider_name,
                        session_id=auth_response.session_id,
                        message=auth_response.message,
                        diagnostic=auth_response.diagnostic,
                    )

            outcome = self._run_subprocess(command, scratch_dir, child_env)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

        if isinstance(outcome, AnalysisResponse):
            return ChangeGenerationResponse(
                status=outcome.status,
                provider_name=outcome.provider_name,
                session_id=outcome.session_id,
                message=outcome.message,
                diagnostic=outcome.diagnostic,
            )
        return self._interpret_change_generation_result(outcome)

    def _interpret_change_generation_result(
        self, result: subprocess.CompletedProcess[str]
    ) -> ChangeGenerationResponse:
        """Mirrors `_interpret_plan_result` exactly, but parses a `ChangeSet`
        instead of a `ProjectPlan`.
        """
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return ChangeGenerationResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return ChangeGenerationResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=combined[:2000],
                )
            return ChangeGenerationResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Claude Code exited with an error during change generation.",
                diagnostic=combined[:2000],
            )

        try:
            outer = json.loads(result.stdout)
        except json.JSONDecodeError:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code did not return valid JSON output.",
                diagnostic=result.stdout[:2000],
            )

        if not isinstance(outer, dict):
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code's output JSON was not an object.",
                diagnostic=result.stdout[:2000],
            )

        session_id_raw = outer.get("session_id")
        session_id = str(session_id_raw) if session_id_raw is not None else None

        if outer.get("is_error") is True:
            text = str(outer.get("result", ""))
            if _looks_like_usage_limit(text):
                return ChangeGenerationResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=text[:2000],
                )
            if _looks_like_auth_required(text):
                return ChangeGenerationResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=text[:2000],
                )
            return ChangeGenerationResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                session_id=session_id,
                message="Claude reported an error during change generation.",
                diagnostic=text[:2000],
            )

        raw_result = outer.get("result")
        if not isinstance(raw_result, str) or not raw_result.strip():
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude Code's response did not include a change-set result.",
            )

        inner_text = _strip_markdown_fence(raw_result)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude's change-set result was not valid JSON.",
                diagnostic=raw_result[:2000],
            )

        try:
            change_set = ChangeSet.from_dict(inner)
        except InvalidChangeSetError as exc:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Claude's change-set response had missing or invalid fields: {exc}",
            )

        return ChangeGenerationResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            change_set=change_set,
            session_id=session_id,
            message="Change set generated.",
        )

    def _run_prompt(self, prompt: str, *, scratch_prefix: str) -> AnalysisResponse:
        """Shared transport for both `analyze` and `reconcile`: build the
        command, run it in a disposable scratch directory, and interpret the
        result. Only the prompt content differs between the two callers.
        """
        executable = self._resolve_executable()
        assert executable is not None  # already checked by check_availability() above
        command = self._build_command(prompt, executable)
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        # Claude is launched in a disposable scratch directory, never the
        # target project root, and the target path is never passed via
        # --add-dir -- see module docstring "Isolation for this analysis mode".
        scratch_dir = tempfile.mkdtemp(prefix=scratch_prefix)
        try:
            if self.subscription_only:
                auth_response = self._run_auth_check(executable, scratch_dir, child_env)
                if auth_response is not None:
                    return auth_response

            outcome = self._run_subprocess(command, scratch_dir, child_env)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

        if isinstance(outcome, AnalysisResponse):
            return outcome
        return self._interpret_result(outcome)

    def _run_subprocess(
        self, command: list[str], cwd: str, env: dict[str, str]
    ) -> subprocess.CompletedProcess[str] | AnalysisResponse:
        try:
            # Claude Code always emits UTF-8. Without an explicit encoding,
            # subprocess.run() decodes with locale.getpreferredencoding()
            # (e.g. cp1252 on Windows), mangling non-ASCII output like em
            # dashes into mojibake. errors="replace" keeps a malformed byte
            # from crashing analysis outright.
            return self._runner(
                command,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
            )
        except FileNotFoundError:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message="Claude Code executable could not be launched.",
            )
        except subprocess.TimeoutExpired:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Claude Code project analysis timed out.",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Claude Code could not be executed.",
                diagnostic=str(exc),
            )

    def _interpret_result(self, result: subprocess.CompletedProcess[str]) -> AnalysisResponse:
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return AnalysisResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return AnalysisResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=combined[:2000],
                )
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Claude Code exited with an error during project analysis.",
                diagnostic=combined[:2000],
            )

        try:
            outer = json.loads(result.stdout)
        except json.JSONDecodeError:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code did not return valid JSON output.",
                diagnostic=result.stdout[:2000],
            )

        if not isinstance(outer, dict):
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code's output JSON was not an object.",
                diagnostic=result.stdout[:2000],
            )

        session_id_raw = outer.get("session_id")
        session_id = str(session_id_raw) if session_id_raw is not None else None

        if outer.get("is_error") is True:
            text = str(outer.get("result", ""))
            if _looks_like_usage_limit(text):
                return AnalysisResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=text[:2000],
                )
            if _looks_like_auth_required(text):
                return AnalysisResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=text[:2000],
                )
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                session_id=session_id,
                message="Claude reported an error during project analysis.",
                diagnostic=text[:2000],
            )

        raw_result = outer.get("result")
        if not isinstance(raw_result, str) or not raw_result.strip():
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude Code's response did not include an analysis result.",
            )

        inner_text = _strip_markdown_fence(raw_result)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude's analysis result was not valid JSON.",
                diagnostic=raw_result[:2000],
            )

        try:
            analysis = parse_project_analysis(inner)
        except InvalidAnalysisResponseError as exc:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Claude's analysis response had missing or invalid fields: {exc}",
            )

        return AnalysisResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            analysis=analysis,
            session_id=session_id,
            message="Project analysis complete.",
        )

    def _interpret_plan_result(
        self, result: subprocess.CompletedProcess[str], *, goal: str
    ) -> PlanResponse:
        """Mirrors `_interpret_result` exactly, but for `PlanResponse`/`ProjectPlan`
        instead of `AnalysisResponse`/`ProjectAnalysis` -- see that method
        for the transport/output-parsing steps this duplicates. Kept as a
        separate method (not a generic shared one) so each response type's
        construction stays simple, explicit, and easy to trace.
        """
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return PlanResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return PlanResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=combined[:2000],
                )
            return PlanResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Claude Code exited with an error during task planning.",
                diagnostic=combined[:2000],
            )

        try:
            outer = json.loads(result.stdout)
        except json.JSONDecodeError:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code did not return valid JSON output.",
                diagnostic=result.stdout[:2000],
            )

        if not isinstance(outer, dict):
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                message="Claude Code's output JSON was not an object.",
                diagnostic=result.stdout[:2000],
            )

        session_id_raw = outer.get("session_id")
        session_id = str(session_id_raw) if session_id_raw is not None else None

        if outer.get("is_error") is True:
            text = str(outer.get("result", ""))
            if _looks_like_usage_limit(text):
                return PlanResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code appears to be usage-limited right now.",
                    diagnostic=text[:2000],
                )
            if _looks_like_auth_required(text):
                return PlanResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    session_id=session_id,
                    message="Claude Code requires authentication (try `claude login`).",
                    diagnostic=text[:2000],
                )
            return PlanResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                session_id=session_id,
                message="Claude reported an error during task planning.",
                diagnostic=text[:2000],
            )

        raw_result = outer.get("result")
        if not isinstance(raw_result, str) or not raw_result.strip():
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude Code's response did not include a plan result.",
            )

        inner_text = _strip_markdown_fence(raw_result)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Claude's plan result was not valid JSON.",
                diagnostic=raw_result[:2000],
            )

        try:
            plan = parse_project_plan(inner, goal=goal)
        except InvalidPlanResponseError as exc:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Claude's plan response had missing or invalid fields: {exc}",
            )

        return PlanResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            plan=plan,
            session_id=session_id,
            message="Task plan complete.",
        )
