"""Codex CLI adapter -- Orch's second (subscription-backed, fallback)
project analyzer provider.

This adapter invokes the user's locally installed, authenticated Codex CLI
(``codex``) in non-interactive mode via ``codex exec`` to analyze a project
snapshot. It never uses the OpenAI API SDK, never sends direct HTTP
requests to OpenAI, and never requires an ``OPENAI_API_KEY``. It is
designed to work only through a user's existing ChatGPT-subscription-backed
Codex session (OpenAI documents that Codex can be signed in with a ChatGPT
account, with usage following the ChatGPT plan).

CONFIRMED CLI CAPABILITIES THIS ADAPTER RELIES ON (inspected from the
locally installed ``codex-cli 0.151.0`` via ``codex --help``,
``codex exec --help``, ``codex login status``, and ``codex doctor --json``
-- never invented, and never assumed unavailable):
  - ``codex exec [PROMPT]`` is the documented non-interactive entry point.
    ``-`` (or omitting the prompt argument) makes it read the prompt from
    stdin instead of argv, which this adapter uses so an arbitrarily large
    serialized snapshot never has to fit on a single command line.
  - ``--json`` prints machine-readable JSONL events to stdout.
  - ``-o/--output-last-message <FILE>`` writes exactly the agent's final
    response text to a file -- this is the "final model answer" mechanism
    this adapter uses, rather than trying to reconstruct it from the JSONL
    event stream.
  - ``-s/--sandbox read-only`` is a real, documented sandbox mode
    (`[possible values: read-only, workspace-write, danger-full-access]`).
  - ``-a/--ask-for-approval never`` avoids any interactive approval prompt
    (documented: "Execution failures are immediately returned to the
    model" instead of blocking for human input), which matters because
    this adapter's subprocess has no interactive terminal attached.
  - ``--skip-git-repo-check`` allows running outside a Git repository,
    which Orch's disposable scratch directory is.
  - ``--ignore-user-config`` skips loading ``$CODEX_HOME/config.toml``
    while still using stored auth from ``$CODEX_HOME`` (documented
    verbatim in ``codex exec --help``). This is a second, independent
    layer of subscription-only defense: even if a user's own
    ``config.toml`` sets a non-default `model_provider` (e.g. an Amazon
    Bedrock or other alternate-provider entry), this analysis call ignores
    it and falls back to Codex's built-in ChatGPT-backed default.
  - ``--ignore-rules`` skips project/user execpolicy ``.rules`` files that
    could otherwise influence what the model believes it may execute.
  - ``--ephemeral`` runs without persisting session/rollout files to disk,
    so the (potentially sensitive) project snapshot sent in the prompt is
    not written into the user's local Codex history for this analysis
    call.
  - ``codex doctor --json`` emits a redacted, structured diagnostic report
    including ``checks.auth.credentials.details`` (with a `"stored auth
    mode"` of `"chatgpt"` or otherwise, and a `"stored API key"`
    true/false flag) and ``checks.config.load.details["model provider"]``
    (observed as `"openai"` for a normal ChatGPT-backed install). This
    adapter uses it as a subscription-safety preflight -- see
    `_classify_subscription_safety` below.
  - ``codex login status`` prints a short human line ("Logged in using
    ChatGPT") confirming subscription-based login is possible to detect,
    though this adapter uses the richer, more structured
    ``codex doctor --json`` report instead.

NOT USED / explicitly avoided in this adapter, with reasons:
  - ``--output-schema <FILE>``: `codex exec --help` documents this flag,
    but its exact JSON Schema dialect/strictness (e.g. whether it demands
    every property be listed as `required`, in the way OpenAI's hosted
    Structured Outputs feature typically does) was not verified against a
    real invocation for this milestone (doing so would consume the user's
    actual Codex/ChatGPT usage during inspection, which the task
    deliberately avoided). Instead, this adapter relies entirely on the
    existing strict `orch.project_analysis.parse_project_analysis`
    validator, exactly as the Claude adapter does. This is a known,
    documented gap, not an invented workaround.
  - ``--search`` (live web search) is never passed -- it is opt-in and off
    by default, which is exactly the "no network/web access" behavior
    Orch wants for analysis.
  - Codex's exact ``--json`` JSONL event schema (event/field names) was
    not verified against a real invocation for the same reason as above.
    `_extract_session_id_from_jsonl` is therefore a conservative, generic,
    best-effort scan for a small set of plausible id field names rather
    than a schema-accurate parser; it returns None rather than guessing if
    nothing recognizable is found. No behavior in this milestone depends
    on the id being present (see `AnalysisResponse.session_id`'s
    docstring -- it is captured for a possible future session-resume
    layer, not acted on here).

ISOLATION (this is project INITIALIZATION analysis, and must stay
read-only, exactly like the Claude adapter):
  - The child process's working directory is an Orch-controlled, disposable
    temporary directory -- never the target project root -- and the
    target project's path is never passed via ``--add-dir``, ``--cd``, or
    any other flag. `AnalysisRequest` does not carry a project root path at
    all, so this adapter has no way to read the target project
    independently.
  - ``--sandbox read-only`` is the strongest confirmed read-only/sandbox
    mode this CLI version exposes for `codex exec`.
  - Known limitation: like the Claude adapter, this is a process-level and
    CLI-flag-level restriction, not an OS/kernel sandbox Orch itself
    controls. It relies on Codex's own sandbox enforcement.

SUBSCRIPTION-ONLY SAFETY (see `_classify_subscription_safety` and
`BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY`): what this CAN and CANNOT guarantee.
  - CAN: confirm, via ``codex doctor --json``, that Codex's stored
    credentials are ChatGPT-mode (not an API key) and that its *default*
    configured model provider is ``openai`` (not e.g. a Bedrock entry);
    strip known API-key/cloud-credential environment variables from the
    child process only (parent `os.environ` is never mutated); and ignore
    the user's `config.toml` for the analysis call itself via
    ``--ignore-user-config``.
  - CANNOT: guarantee that OpenAI's own backend never bills a ChatGPT
    subscription account in some way Orch cannot observe from the local
    CLI, or defend against a Codex CLI version that removes/renames the
    flags and diagnostic fields this adapter depends on (see the module's
    reliance list above). If the subscription-safety preflight cannot
    confidently classify the configuration, this adapter refuses to run
    Codex at all (returns `AUTH_REQUIRED`) rather than risk unintended
    billing -- it never guesses in the permissive direction.

BILLING-SOURCE SAFETY -- ChatGPT auth is NOT proof of included-only usage
(see `_classify_billing_source` and `orch.billing.BillingCategory`).
Passing the subscription-only check above only confirms Codex is signed in
via ChatGPT rather than an API key; it says nothing about whether the
*next request* would draw on the plan's included allowance versus
purchased/flexible credits or an automatic credit top-up. Those are all
things a ChatGPT plan can support without ever touching an API key, so
Orch treats them as a separate, additional safety gate:
  - INVESTIGATED AND CONFIRMED ABSENT (as of codex-cli 0.151.0, via
    ``codex doctor --json``, ``codex features list``, and
    ``codex debug models`` -- no real model call was made): none of these
    expose any field about usage source, remaining included allowance,
    purchased credit balance, or auto-top-up configuration. There is
    currently no reliable, machine-readable way for Orch to confirm a
    Codex request would stay within included subscription usage.
  - `_classify_billing_source` recognizes ONLY explicitly supported,
    version-verified signals, listed in `_VERIFIED_INCLUDED_USAGE_SIGNALS`.
    That tuple is empty today -- deliberately. It does NOT probe
    unknown/renamed/merely-plausible field names (e.g. something that
    happens to be called `"usage_source"` or have a value like
    `"included"`/`"subscription"`/`"credits"`): an unverified guess is not
    a safety guarantee, and treating one as proof of included-only usage
    would be exactly the kind of speculative interpretation this adapter
    must not do. Because the tuple is empty, `_classify_billing_source`
    always returns "cannot determine" today.
  - In strict mode (``subscription_only=True`` and
    ``allow_paid_fallback=False``, Orch's documented defaults -- see
    `config/global.yaml`), "cannot determine" makes this adapter refuse to
    invoke `codex exec` at all, returning `ProviderStatus.BILLING_UNCERTAIN`
    instead -- a status distinct from
    `AUTH_REQUIRED`/`USAGE_LIMITED`/`UNAVAILABLE`/`FAILED` so a future
    human-approval or resume workflow can tell "billing could not be
    verified" apart from an ordinary failure.
  - Adding support for a real signal, once one exists, requires an
    intentional code change, never automatic guessing: (1) confirm the
    exact field name/location and value against a real, released Codex CLI
    version (not a beta/undocumented shape); (2) add it as a new entry to
    `_VERIFIED_INCLUDED_USAGE_SIGNALS`; (3) add a regression test pinned to
    that CLI version's schema; (4) update this docstring to name the
    newly-supported version/field. No other code (router, CLI, this
    adapter's public behavior contract) needs to change.
  - `allow_paid_fallback=True` (never Orch's default; see `orch.config`)
    is the explicit, user-controlled escape hatch: it skips this gate
    entirely, on the reasoning that a user who set it has already accepted
    the risk of paid usage.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from orch.billing import BillingCategory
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
from orch.providers.prompt import (
    build_analysis_prompt,
    build_change_generation_prompt,
    build_planning_prompt,
    build_reconciliation_prompt,
)

DEFAULT_EXECUTABLE_NAME = "codex"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000

# Variables that could redirect Codex to separately billed API-key usage or
# an alternate cloud provider (e.g. Amazon Bedrock) instead of the user's
# ChatGPT subscription session. Kept as an explicit, documented
# allowlist-of-blocklist (see the Claude adapter's identical pattern)
# rather than a heuristic prefix match, so additions are a deliberate,
# reviewed decision.
BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY = frozenset(
    {
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    }
)

_USAGE_LIMIT_MARKERS = (
    "usage limit",
    "usage_limit",
    "rate limit exceeded",
    "quota exceeded",
    "limit reached",
    "plan usage limit",
    "resets at",
)

_AUTH_REQUIRED_MARKERS = (
    "not logged in",
    "not signed in",
    "please log in",
    "please sign in",
    "codex login",
    "authentication required",
    "please authenticate",
    "log in to continue",
    "no credentials found",
)

_SESSION_ID_KEYS = ("thread_id", "session_id", "conversation_id")


def _looks_like_usage_limit(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _USAGE_LIMIT_MARKERS)


def _looks_like_auth_required(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _AUTH_REQUIRED_MARKERS)


def _strip_markdown_fence(text: str) -> str:
    """Strip a single leading/trailing ``` fence, if present.

    Codex is explicitly instructed not to use fences; this is a small,
    defensive allowance for that instruction being followed imperfectly.
    It never substitutes for strict JSON parsing and schema validation --
    those still run on whatever this returns. (Mirrors the Claude
    adapter's identical helper; kept local per-adapter rather than shared,
    since transport/output parsing is meant to stay inside each adapter.)
    """
    stripped = text.strip()
    if stripped.startswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            stripped = stripped[first_newline + 1 :]
        if stripped.endswith("```"):
            stripped = stripped[:-3]
    return stripped.strip()


def _looks_true(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def _classify_subscription_safety(report: object) -> tuple[bool, str]:
    """Decide whether `codex doctor --json`'s report confirms a safe, ChatGPT-
    subscription-backed Codex configuration.

    Returns `(True, "")` only when the report confidently shows ChatGPT-mode
    stored credentials with no stored API key, and (if present) a default
    model provider of `"openai"`. Any missing/unexpected structure is
    treated as "cannot confirm" -- returns `(False, reason)` -- per this
    module's documented safety guarantee: refuse rather than guess.
    """
    if not isinstance(report, dict):
        return False, "Codex's diagnostic report was not a JSON object."

    checks = report.get("checks")
    if not isinstance(checks, dict):
        return False, "Codex's diagnostic report did not include health checks."

    auth = checks.get("auth.credentials")
    if not isinstance(auth, dict) or not isinstance(auth.get("details"), dict):
        return False, "Codex's authentication status could not be confidently determined."

    auth_details = auth["details"]
    auth_mode = str(auth_details.get("stored auth mode", "")).strip().lower()
    stored_api_key = _looks_true(auth_details.get("stored API key"))

    if auth_mode != "chatgpt":
        return False, (
            "Codex is not signed in with a ChatGPT subscription session "
            f"(stored auth mode: '{auth_mode or 'unknown'}'). Run `codex login` to sign in with "
            "ChatGPT; Orch will not invoke Codex in subscription-only mode otherwise."
        )
    if stored_api_key:
        return False, (
            "Codex has a stored API key alongside ChatGPT credentials, so Orch cannot confidently "
            "guarantee this analysis would stay on subscription-only billing. Orch will not invoke "
            "Codex in this configuration."
        )

    config_check = checks.get("config.load")
    if isinstance(config_check, dict) and isinstance(config_check.get("details"), dict):
        provider = str(config_check["details"].get("model provider", "")).strip().lower()
        if provider and provider != "openai":
            return False, (
                f"Codex is configured to use model provider '{provider}' instead of the default "
                "ChatGPT-backed 'openai' provider. Orch will not risk invoking a non-subscription "
                "provider (e.g. Amazon Bedrock or a direct API key)."
            )

    return True, ""


# Explicitly supported, version-verified (field_path, expected_value)
# signals that `codex doctor --json` may use to confirm the next request
# would draw on included ChatGPT subscription allowance. EMPTY BY DESIGN:
# no such signal has been verified to exist in any released Codex CLI
# version, including the currently installed codex-cli 0.151.0 (checked
# against `codex doctor --json`, `codex features list`, and
# `codex debug models` -- no real model call was made). Do NOT add an
# entry here based on a field name that merely looks plausible (e.g.
# something called "usage_source" or a value like "included" appearing
# somewhere) -- only add one after confirming it against a real, released
# Codex CLI's actual documented/observed schema, alongside a regression
# test pinned to that version (see module docstring "BILLING-SOURCE
# SAFETY" for the exact steps). Each entry is `(check_name, detail_key,
# expected_value)`, matched against `report["checks"][check_name]["details"][detail_key]`.
_VERIFIED_INCLUDED_USAGE_SIGNALS: tuple[tuple[str, str, str], ...] = ()


def _classify_billing_source(report: object) -> tuple[BillingCategory | None, str]:
    """Classify what `orch.billing.BillingCategory` the NEXT Codex request
    would draw from, using ONLY explicitly supported, version-verified
    signals from `codex doctor --json` (`_VERIFIED_INCLUDED_USAGE_SIGNALS`).

    Returns `(BillingCategory.INCLUDED_SUBSCRIPTION_USAGE, "")` only when a
    signal in that tuple is present and matches. The tuple is empty as of
    this writing, so this function currently ALWAYS returns
    `(None, reason)` -- callers MUST treat that as "cannot confirm," never
    as "safe to proceed." This deliberately does NOT probe unknown,
    renamed, or merely plausible-looking field names: an unverified guess
    is not a safety guarantee. `None` here is also deliberately not
    `OTHER_PAID_PROVIDER_USAGE` or similar -- this is a "we don't know"
    state, not a claim that paid usage IS happening.
    """
    if isinstance(report, dict) and _VERIFIED_INCLUDED_USAGE_SIGNALS:
        checks = report.get("checks")
        if isinstance(checks, dict):
            for check_name, detail_key, expected_value in _VERIFIED_INCLUDED_USAGE_SIGNALS:
                check = checks.get(check_name)
                if not isinstance(check, dict):
                    continue
                details = check.get("details")
                if not isinstance(details, dict) or detail_key not in details:
                    continue
                if str(details[detail_key]).strip().lower() == expected_value:
                    return BillingCategory.INCLUDED_SUBSCRIPTION_USAGE, ""

    return None, (
        "The installed Codex CLI does not expose a verified, explicitly supported signal "
        "confirming the next request would use only included ChatGPT subscription allowance, "
        "rather than purchased/flexible credits or an automatic credit top-up. Orch cannot "
        "verify this would stay within subscription-only usage."
    )


def _find_id_in_mapping(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in _SESSION_ID_KEYS:
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    for value in obj.values():
        if isinstance(value, dict):
            for key in _SESSION_ID_KEYS:
                nested = value.get(key)
                if isinstance(nested, str) and nested:
                    return nested
    return None


def _extract_session_id_from_jsonl(text: str) -> str | None:
    """Best-effort, generic extraction of a session/thread id from Codex's
    ``--json`` JSONL event stream. See the module docstring's "NOT USED /
    explicitly avoided" section for why this is intentionally generic
    rather than schema-exact.
    """
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        found = _find_id_in_mapping(event)
        if found:
            return found
    return None


def _as_plan_response(response: AnalysisResponse) -> PlanResponse:
    """Convert a transport/safety-preflight-level `AnalysisResponse` (e.g. from
    `_run_doctor_check` or `_run_exec_subprocess`'s error paths) into the
    equivalent `PlanResponse`, for `plan()` to reuse `analyze`'s transport
    without duplicating the billing/auth safety logic. Never called for a
    successful response.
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
    """Return a new environment dict safe to pass to the Codex child process.

    Never mutates `base_env`. When `subscription_only` is True, strips
    variables in `BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY` (matched
    case-insensitively by name) so the child process cannot be redirected
    to separately billed API-key or alternate-cloud-provider (e.g. Amazon
    Bedrock) authentication. All other values -- `PATH`, user
    profile/home variables, `CODEX_HOME`, terminal-related values, etc. --
    pass through unchanged.
    """
    child_env = dict(base_env)
    if subscription_only:
        for key in list(child_env.keys()):
            if key.upper() in BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY:
                del child_env[key]
    return child_env


class CodexAnalyzer(ProjectAnalyzer):
    """Codex CLI-based `ProjectAnalyzer` for read-only project analysis.

    Subprocess execution is injectable via `runner` and executable
    resolution via `which`, so tests never need a real Codex installation
    or a real subprocess call. `reconcile` (see `ProjectAnalyzer`) shares
    `analyze`'s entire transport, including the subscription/billing
    safety preflight (`_run_doctor_check`) -- reconciliation is never
    permitted to skip or weaken those checks.
    """

    name = "codex"

    def __init__(
        self,
        *,
        executable: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        env_provider: Callable[[], Mapping[str, str]] | None = None,
        subscription_only: bool = True,
        allow_paid_fallback: bool = False,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    ) -> None:
        self._executable_name = executable or DEFAULT_EXECUTABLE_NAME
        self._which = which
        self._runner = runner
        self._env_provider = env_provider or (lambda: os.environ)
        self.subscription_only = subscription_only
        # Mirrors `config/global.yaml`'s `billing.allow_paid_fallback`
        # (default False, matching Orch's documented strictest-by-default
        # policy). Only meaningful while `subscription_only` is True: it is
        # the explicit, user-controlled opt-in to proceed even when
        # `_classify_billing_source` cannot confirm included-only usage --
        # see module docstring "BILLING-SOURCE SAFETY".
        self.allow_paid_fallback = allow_paid_fallback
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes

    def _resolve_executable(self) -> str | None:
        return self._which(self._executable_name)

    def check_availability(self) -> ProviderAvailability:
        resolved = self._resolve_executable()
        if not resolved:
            return ProviderAvailability(
                False,
                f"Codex CLI ('{self._executable_name}') was not found on PATH.",
            )
        return ProviderAvailability(True)

    def _build_doctor_command(self, executable: str) -> list[str]:
        return [executable, "doctor", "--json"]

    def _build_exec_command(self, executable: str, output_last_message_path: str) -> list[str]:
        return [
            executable,
            "exec",
            "-",
            "--json",
            "--sandbox",
            "read-only",
            "--ask-for-approval",
            "never",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "--output-last-message",
            output_last_message_path,
        ]

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    f"Codex provider is unavailable: {availability.reason or 'not installed.'}"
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

        return self._run_prompt(prompt, scratch_prefix="orch-codex-analysis-")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    f"Codex provider is unavailable: {availability.reason or 'not installed.'}"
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

        return self._run_prompt(prompt, scratch_prefix="orch-codex-reconciliation-")

    def plan(self, request: PlanRequest) -> PlanResponse:
        """Task planning shares `analyze`'s entire transport, including the
        subscription/billing safety preflight (`_run_doctor_check`) --
        planning is never permitted to skip or weaken those checks, exactly
        like `reconcile`.
        """
        availability = self.check_availability()
        if not availability.available:
            return PlanResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    f"Codex provider is unavailable: {availability.reason or 'not installed.'}"
                ),
            )

        try:
            prompt = build_planning_prompt(
                request.goal,
                request.project,
                request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes,
                advisory_decomposition=request.advisory_decomposition,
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
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        scratch_dir = tempfile.mkdtemp(prefix="orch-codex-planning-")
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return _as_plan_response(safety_response)

            output_last_message_path = str(Path(scratch_dir) / "orch-codex-output.txt")
            command = self._build_exec_command(executable, output_last_message_path)
            outcome = self._run_exec_subprocess(command, scratch_dir, child_env, prompt)
            if isinstance(outcome, AnalysisResponse):
                return _as_plan_response(outcome)
            return self._interpret_exec_plan_result(outcome, output_last_message_path, goal=request.goal)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def generate_change_set(self, request: ChangeGenerationRequest) -> ChangeGenerationResponse:
        """Single, strictly-scoped change-generation attempt for ONE mutating
        `PlanStep` (see `orch.providers.change_generation`). Shares `plan()`'s
        entire transport, including the subscription/billing safety
        preflight (`_run_doctor_check`) -- change generation is never
        permitted to skip or weaken those checks.
        """
        availability = self.check_availability()
        if not availability.available:
            return ChangeGenerationResponse(
                status=ProviderStatus.UNAVAILABLE,
                provider_name=self.name,
                message=(
                    f"Codex provider is unavailable: {availability.reason or 'not installed.'}"
                ),
            )

        prompt = build_change_generation_prompt(request)
        executable = self._resolve_executable()
        assert executable is not None  # already checked by check_availability() above
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        scratch_dir = tempfile.mkdtemp(prefix="orch-codex-changegen-")
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return ChangeGenerationResponse(
                        status=safety_response.status,
                        provider_name=safety_response.provider_name,
                        session_id=safety_response.session_id,
                        message=safety_response.message,
                        diagnostic=safety_response.diagnostic,
                    )

            output_last_message_path = str(Path(scratch_dir) / "orch-codex-output.txt")
            command = self._build_exec_command(executable, output_last_message_path)
            outcome = self._run_exec_subprocess(command, scratch_dir, child_env, prompt)
            if isinstance(outcome, AnalysisResponse):
                return ChangeGenerationResponse(
                    status=outcome.status,
                    provider_name=outcome.provider_name,
                    session_id=outcome.session_id,
                    message=outcome.message,
                    diagnostic=outcome.diagnostic,
                )
            return self._interpret_exec_change_generation_result(outcome, output_last_message_path)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def _interpret_exec_change_generation_result(
        self, result: subprocess.CompletedProcess[str], output_last_message_path: str
    ) -> ChangeGenerationResponse:
        """Mirrors `_interpret_exec_plan_result` exactly, but parses a
        `ChangeSet` instead of a `ProjectPlan`.
        """
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return ChangeGenerationResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Codex appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return ChangeGenerationResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Codex requires authentication (try `codex login`).",
                    diagnostic=combined[:2000],
                )
            return ChangeGenerationResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Codex exited with an error during change generation.",
                diagnostic=combined[:2000],
            )

        session_id = _extract_session_id_from_jsonl(result.stdout)

        output_path = Path(output_last_message_path)
        if not output_path.exists():
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex did not produce a final output message.",
                diagnostic=combined[:2000],
            )

        try:
            raw_message = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's output message file could not be read: {exc}",
            )

        if not raw_message.strip():
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's final output message was empty.",
            )

        inner_text = _strip_markdown_fence(raw_message)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's change-set result was not valid JSON.",
                diagnostic=raw_message[:2000],
            )

        try:
            change_set = ChangeSet.from_dict(inner)
        except InvalidChangeSetError as exc:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's change-set response had missing or invalid fields: {exc}",
            )

        return ChangeGenerationResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            change_set=change_set,
            session_id=session_id,
            message="Change set generated.",
        )

    def _run_prompt(self, prompt: str, *, scratch_prefix: str) -> AnalysisResponse:
        """Shared transport for both `analyze` and `reconcile`: run the
        subscription-safety preflight (in subscription-only mode), then the
        `codex exec` call, in a disposable scratch directory. Only the
        prompt content and scratch-directory prefix differ between the two
        callers -- both keep every safeguard in `_run_doctor_check` (auth
        mode, stored-API-key, model-provider, and billing-source checks),
        exactly as `analyze` always has.
        """
        executable = self._resolve_executable()
        assert executable is not None  # already checked by check_availability() above
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        # Codex is launched in a disposable scratch directory, never the
        # target project root -- see module docstring "ISOLATION".
        scratch_dir = tempfile.mkdtemp(prefix=scratch_prefix)
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return safety_response

            output_last_message_path = str(Path(scratch_dir) / "orch-codex-output.txt")
            command = self._build_exec_command(executable, output_last_message_path)
            outcome = self._run_exec_subprocess(command, scratch_dir, child_env, prompt)
            if isinstance(outcome, AnalysisResponse):
                return outcome
            return self._interpret_exec_result(outcome, output_last_message_path)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def _run_doctor_check(
        self, executable: str, cwd: str, env: dict[str, str]
    ) -> AnalysisResponse | None:
        """Subscription-safety preflight. Returns None when safe to proceed,
        otherwise a controlled `AnalysisResponse` to return immediately
        without ever invoking `codex exec`.
        """
        command = self._build_doctor_command(executable)
        try:
            result = self._runner(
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
                message="Codex executable could not be launched for the subscription-safety check.",
            )
        except subprocess.TimeoutExpired:
            return AnalysisResponse(
                status=ProviderStatus.AUTH_REQUIRED,
                provider_name=self.name,
                message=(
                    "Could not verify Codex's authentication/provider configuration in time; "
                    "refusing to risk unintended billing."
                ),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AnalysisResponse(
                status=ProviderStatus.AUTH_REQUIRED,
                provider_name=self.name,
                message=(
                    "Could not verify Codex's authentication/provider configuration; refusing to "
                    "risk unintended billing."
                ),
                diagnostic=str(exc),
            )

        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            return AnalysisResponse(
                status=ProviderStatus.AUTH_REQUIRED,
                provider_name=self.name,
                message=(
                    "Codex's diagnostic report could not be parsed; refusing to risk unintended "
                    "billing."
                ),
                diagnostic=result.stdout[:2000],
            )

        is_safe, reason = _classify_subscription_safety(report)
        if not is_safe:
            return AnalysisResponse(
                status=ProviderStatus.AUTH_REQUIRED,
                provider_name=self.name,
                message=reason,
            )

        # ChatGPT auth alone is NOT proof the next request stays within
        # included subscription usage (see module docstring "BILLING-SOURCE
        # SAFETY") -- purchased credits and auto-top-up can both be active
        # on an otherwise normal ChatGPT-authenticated session. Skipped
        # entirely when the user has explicitly set allow_paid_fallback.
        if not self.allow_paid_fallback:
            category, billing_reason = _classify_billing_source(report)
            if category != BillingCategory.INCLUDED_SUBSCRIPTION_USAGE:
                return AnalysisResponse(
                    status=ProviderStatus.BILLING_UNCERTAIN,
                    provider_name=self.name,
                    message=billing_reason,
                )
        return None

    def _run_exec_subprocess(
        self, command: list[str], cwd: str, env: dict[str, str], prompt: str
    ) -> subprocess.CompletedProcess[str] | AnalysisResponse:
        try:
            # Codex, like Claude Code, is expected to emit UTF-8. Without an
            # explicit encoding, subprocess.run() decodes with
            # locale.getpreferredencoding() (e.g. cp1252 on Windows),
            # mangling non-ASCII output. errors="replace" keeps a malformed
            # byte from crashing analysis outright.
            return self._runner(
                command,
                cwd=cwd,
                env=env,
                input=prompt,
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
                message="Codex executable could not be launched.",
            )
        except subprocess.TimeoutExpired:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Codex project analysis timed out.",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Codex could not be executed.",
                diagnostic=str(exc),
            )

    def _interpret_exec_result(
        self, result: subprocess.CompletedProcess[str], output_last_message_path: str
    ) -> AnalysisResponse:
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return AnalysisResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Codex appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return AnalysisResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Codex requires authentication (try `codex login`).",
                    diagnostic=combined[:2000],
                )
            return AnalysisResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Codex exited with an error during project analysis.",
                diagnostic=combined[:2000],
            )

        session_id = _extract_session_id_from_jsonl(result.stdout)

        output_path = Path(output_last_message_path)
        if not output_path.exists():
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex did not produce a final output message.",
                diagnostic=combined[:2000],
            )

        try:
            raw_message = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's output message file could not be read: {exc}",
            )

        if not raw_message.strip():
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's final output message was empty.",
            )

        inner_text = _strip_markdown_fence(raw_message)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's analysis result was not valid JSON.",
                diagnostic=raw_message[:2000],
            )

        try:
            analysis = parse_project_analysis(inner)
        except InvalidAnalysisResponseError as exc:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's analysis response had missing or invalid fields: {exc}",
            )

        return AnalysisResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            analysis=analysis,
            session_id=session_id,
            message="Project analysis complete.",
        )

    def _interpret_exec_plan_result(
        self,
        result: subprocess.CompletedProcess[str],
        output_last_message_path: str,
        *,
        goal: str,
    ) -> PlanResponse:
        """Mirrors `_interpret_exec_result` exactly, but for `PlanResponse`/
        `ProjectPlan` instead of `AnalysisResponse`/`ProjectAnalysis`.
        """
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return PlanResponse(
                    status=ProviderStatus.USAGE_LIMITED,
                    provider_name=self.name,
                    message="Codex appears to be usage-limited right now.",
                    diagnostic=combined[:2000],
                )
            if _looks_like_auth_required(combined):
                return PlanResponse(
                    status=ProviderStatus.AUTH_REQUIRED,
                    provider_name=self.name,
                    message="Codex requires authentication (try `codex login`).",
                    diagnostic=combined[:2000],
                )
            return PlanResponse(
                status=ProviderStatus.FAILED,
                provider_name=self.name,
                message="Codex exited with an error during task planning.",
                diagnostic=combined[:2000],
            )

        session_id = _extract_session_id_from_jsonl(result.stdout)

        output_path = Path(output_last_message_path)
        if not output_path.exists():
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex did not produce a final output message.",
                diagnostic=combined[:2000],
            )

        try:
            raw_message = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's output message file could not be read: {exc}",
            )

        if not raw_message.strip():
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's final output message was empty.",
            )

        inner_text = _strip_markdown_fence(raw_message)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message="Codex's plan result was not valid JSON.",
                diagnostic=raw_message[:2000],
            )

        try:
            plan = parse_project_plan(inner, goal=goal)
        except InvalidPlanResponseError as exc:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE,
                provider_name=self.name,
                session_id=session_id,
                message=f"Codex's plan response had missing or invalid fields: {exc}",
            )

        return PlanResponse(
            status=ProviderStatus.SUCCESS,
            provider_name=self.name,
            plan=plan,
            session_id=session_id,
            message="Task plan complete.",
        )
