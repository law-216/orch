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
locally installed ``codex-cli 0.152.1`` via ``codex --help``,
``codex exec --help``, ``codex login status``, and ``codex doctor --json``
-- never invented, and never assumed unavailable; re-verified against a
live ``codex exec --help`` after ``codex-cli`` 0.151.0 -> 0.152.1 silently
dropped ``-a/--ask-for-approval`` from ``exec``'s flag surface -- see
``orch.providers.codex_cli_compat``, which now checks this at runtime
instead of hard-coding a version number):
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
  - ``codex exec`` has NO interactive-approval flag at all as of
    ``codex-cli 0.152.1`` -- ``-a/--ask-for-approval`` was removed from
    ``codex exec --help`` (it survives only as a top-level/interactive-mode
    flag, which this adapter never invokes). This is not a safety
    regression: ``codex exec``'s subprocess has no interactive terminal
    attached, so there was never anything for an approval prompt to block
    on; execution failures are simply returned to the model, exactly the
    behavior the old ``never`` policy asked for explicitly. This adapter
    does NOT compensate by passing ``--approve-for-me`` (routes approvals
    through automatic review under the broader WORKSPACE-WRITE sandbox) or
    ``--dangerously-bypass-approvals-and-sandbox`` (skips sandboxing
    entirely) -- neither is needed, and both would weaken the
    ``--sandbox read-only`` isolation this adapter requires. See
    `orch.providers.codex_cli_compat` for the runtime preflight that
    confirms the CLI flags this adapter actually needs are still
    supported, rather than hard-coding another version assumption that
    would go stale on the next Codex release.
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
from orch.providers.codex_account import (
    BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY,
    _VERIFIED_INCLUDED_USAGE_SIGNALS,
    _classify_billing_source,
    _classify_subscription_safety,
    _extract_session_id_from_jsonl,
    _looks_like_auth_required,
    _looks_like_usage_limit,
    _strip_markdown_fence,
    build_child_environment,
    run_billing_preflight,
)
from orch.providers.codex_cli_compat import (
    DEFAULT_CAPABILITY_CHECK_TIMEOUT_SECONDS,
    CliCapabilityResult,
    check_codex_exec_capabilities,
)
from orch.providers.domain import ProviderConnectionType, ProviderIdentity, ProviderVendor
from orch.providers.prompt import (
    build_analysis_prompt,
    build_change_generation_prompt,
    build_planning_prompt,
    build_reconciliation_prompt,
)

DEFAULT_EXECUTABLE_NAME = "codex"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000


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

    # See `orch.providers.domain` module docstring -- vendor/connection-type
    # identity, additive alongside `name` above. Never used for routing,
    # auth, or billing decisions in this milestone.
    identity = ProviderIdentity(
        vendor=ProviderVendor.OPENAI,
        connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
        display_name="Codex",
    )

    def __init__(
        self,
        *,
        executable: str | None = None,
        which: Callable[[str], str | None] = shutil.which,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        popen_factory: Callable[..., object] = subprocess.Popen,
        env_provider: Callable[[], Mapping[str, str]] | None = None,
        subscription_only: bool = True,
        allow_paid_fallback: bool = False,
        human_auto_reload_confirmed_off: bool = False,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    ) -> None:
        self._executable_name = executable or DEFAULT_EXECUTABLE_NAME
        self._which = which
        self._runner = runner
        # Injectable ONLY for the app-server account/rate-limit preflight
        # (`orch.providers.codex_account.query_account_rate_limits`) -- a
        # SEPARATE, long-lived, bidirectional JSON-RPC subprocess, distinct
        # from `runner`'s one-shot `subprocess.run`-shaped calls. Tests
        # inject a fake here exactly like they already do for `runner`.
        self._popen_factory = popen_factory
        self._env_provider = env_provider or (lambda: os.environ)
        self.subscription_only = subscription_only
        # Mirrors `config/global.yaml`'s `billing.allow_paid_fallback`
        # (default False, matching Orch's documented strictest-by-default
        # policy). Only meaningful while `subscription_only` is True: it is
        # the explicit, user-controlled opt-in to proceed even when the
        # app-server account/rate-limit preflight cannot confirm
        # included-only usage -- see `orch.providers.codex_account`'s
        # module docstring "BILLING-SOURCE SAFETY".
        self.allow_paid_fallback = allow_paid_fallback
        # A HUMAN-supplied, session-scoped assertion (never inferred, never
        # AI-supplied, never a permanent account fact -- see
        # `orch.providers.codex_account.NoPaidFallbackContext`) that
        # switches the billing decision from the strict, always-available
        # multi-bucket classifier to the narrower NO_PAID_FALLBACK policy
        # (proves no PAID usage is possible, not that Orch knows the exact
        # bucket). Defaults to False -- the strict classifier remains this
        # adapter's default behavior, completely unchanged, unless a
        # caller explicitly opts in (e.g. `orch orchestrate
        # --confirm-auto-reload-off`).
        self.human_auto_reload_confirmed_off = human_auto_reload_confirmed_off
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes
        # Memoized `codex_cli_compat.check_codex_exec_capabilities` result --
        # see `_check_cli_capabilities`. `None` means "not checked yet this
        # instance's lifetime"; computed at most once per `CodexAnalyzer`
        # instance (a long-lived orchestration loop reuses one instance
        # across many calls, and the installed CLI's flag surface cannot
        # change mid-process), never persisted across instances/processes.
        self._exec_capability_result: CliCapabilityResult | None = None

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

    def _build_exec_command(self, executable: str, output_last_message_path: str) -> list[str]:
        return [
            executable,
            "exec",
            "-",
            "--json",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "--output-last-message",
            output_last_message_path,
        ]

    def _check_cli_capabilities(self, executable: str) -> AnalysisResponse | None:
        """CLI-capability preflight -- see `orch.providers.codex_cli_compat`
        module docstring. Returns `None` when safe to proceed to a real
        `codex exec` invocation, otherwise a controlled `AnalysisResponse`
        (`UNAVAILABLE`) to return immediately instead. `plan()`/
        `generate_change_set()` convert this into their own response type
        the same way they already convert `_run_doctor_check`'s result.
        Memoized on `self` (see `__init__`) so a long-lived instance only
        pays this cost once, not on every call.
        """
        if self._exec_capability_result is None:
            self._exec_capability_result = check_codex_exec_capabilities(
                executable=executable,
                runner=self._runner,
                timeout_seconds=min(self.timeout_seconds, DEFAULT_CAPABILITY_CHECK_TIMEOUT_SECONDS),
            )
        result = self._exec_capability_result
        if result.proceed:
            return None
        return AnalysisResponse(
            status=result.status, provider_name=self.name, message=result.message, diagnostic=result.diagnostic
        )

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
        child_env = build_child_environment(
            subscription_only=self.subscription_only, base_env=self._env_provider()
        )

        scratch_dir = tempfile.mkdtemp(prefix="orch-codex-planning-")
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return _as_plan_response(safety_response)

            capability_response = self._check_cli_capabilities(executable)
            if capability_response is not None:
                return _as_plan_response(capability_response)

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

            capability_response = self._check_cli_capabilities(executable)
            if capability_response is not None:
                return ChangeGenerationResponse(
                    status=capability_response.status,
                    provider_name=capability_response.provider_name,
                    session_id=capability_response.session_id,
                    message=capability_response.message,
                    diagnostic=capability_response.diagnostic,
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

            capability_response = self._check_cli_capabilities(executable)
            if capability_response is not None:
                return capability_response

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

        Delegates entirely to `orch.providers.codex_account.run_billing_preflight`
        -- the ONE shared classification `orch.providers.openai_manager.OpenAIManagerProvider`
        also uses (see that module's "avoid duplicate billing logic"); this
        method only converts a non-proceeding result into this adapter's
        own `AnalysisResponse` type.
        """
        result = run_billing_preflight(
            executable=executable, cwd=cwd, env=env, runner=self._runner,
            timeout_seconds=self.timeout_seconds, subscription_only=True,
            allow_paid_fallback=self.allow_paid_fallback, popen_factory=self._popen_factory,
            human_auto_reload_confirmed_off=self.human_auto_reload_confirmed_off,
        )
        if result.proceed:
            return None
        return AnalysisResponse(
            status=result.status, provider_name=self.name, message=result.message, diagnostic=result.diagnostic
        )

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
