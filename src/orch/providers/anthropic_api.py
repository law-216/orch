"""Anthropic API (`API_KEY` connection type) adapter -- Orch's first
provider-metered, non-subscription worker (Phase 4A M5).

Coexists with `orch.providers.claude.ClaudeCodeAnalyzer` (Anthropic +
`LOCAL_SUBSCRIPTION_CLI`) as a completely separate connection/transport to
the SAME vendor -- neither replaces the other. Implements the exact same
`orch.providers.base.ProjectAnalyzer` contract (`analyze`/`reconcile`/
`plan`) plus the duck-typed `generate_change_set` every other worker
implements, using the EXACT SAME prompt builders
(`orch.providers.prompt`) and structured-response parsers
(`orch.project_analysis.parse_project_analysis`,
`orch.plan_model.parse_project_plan`, `orch.change_set.ChangeSet.from_dict`)
Claude Code and Codex already use -- the only thing that differs at the
provider boundary is HOW the prompt reaches the model (an HTTP call via
the official `anthropic` SDK instead of a CLI subprocess) and HOW auth
works (a locally-stored API credential instead of a CLI login session).

BILLING IS DOUBLY FAIL-CLOSED BY DEFAULT (read before touching this file):
a real Anthropic API call requires BOTH of Orch's own local billing gates
to be true, checked BEFORE ever touching the credential store or the
network:

  1. `subscription_only` must be `False`. This is Orch's existing,
     UNCHANGED umbrella safety flag (`config/global.yaml`'s
     `billing.subscription_only`, default `True`) -- it is NOT redefined
     to mean "only applies to LOCAL_SUBSCRIPTION_CLI"; it continues to
     mean "Orch may not knowingly initiate ANY non-included-plan usage,"
     and a provider-metered API call is exactly that.
  2. `provider_metered_api_enabled` must be `True`. This is the NEW,
     connection-type-specific explicit authorization
     (`config/global.yaml`'s `billing.provider_metered_api_enabled`,
     default `False`) -- a SEPARATE decision from (1), and also separate
     from `allow_paid_fallback` (which remains Codex-CLI-specific and is
     never read by this module).

Both default to the fail-closed value, so API execution is blocked twice
over out of the box. Possessing a valid credential NEVER substitutes for
either gate -- see `_run_billing_and_credential_preflight`.

CREDENTIAL IDENTITY IS CONNECTION-ORIENTED, NEVER A SYNTHETIC DEFAULT: the
credential looked up is ALWAYS `self._connection_id` -- normally the real
`orch.config.ProviderConnectionConfig.id` selected for the role, threaded
through end-to-end by `orch.providers.create_analyzer_from_connection`
(see that function). `connection_id="anthropic-api"` is only this class's
OWN constructor default (for direct/standalone construction, e.g.
`create_analyzer("anthropic_api")`); it is never silently substituted for
an already-resolved connection's real id. Two connections
(`anthropic-api-personal`/`anthropic-api-work`) therefore always resolve
to two independent `CredentialStore` entries.

NO IMPLICIT `ANTHROPIC_API_KEY` FALLBACK: the official SDK's own
documented credential-resolution order falls back to the
`ANTHROPIC_API_KEY` environment variable when no credential is passed to
its constructor -- but ONLY when nothing is passed. This module NEVER
constructs the SDK client without an explicit, non-empty `api_key=`
sourced from `CredentialStore.get(self._connection_id).reveal()`, and
never constructs it at all when that lookup returns `None` (see the
preflight below) -- so the SDK's environment fallback path is never
reachable through this module, regardless of what a user happens to have
set in their shell.

NO DUPLICATE RETRY LAYER: the SDK client is always constructed with
`max_retries=0`; `orch.providers.router.AnalyzerRouter`'s own
`RetryPolicy` remains the SOLE retry authority, exactly as it already is
for `ClaudeCodeAnalyzer`/`CodexAnalyzer` (neither of which has its own
retry logic either).

`anthropic` (the official SDK) is imported LAZILY, inside methods only --
mirrors `orch.credentials.KeyringCredentialStore`'s identical pattern --
so importing this module, or even constructing this class, never requires
Orch's optional `api-anthropic` extra to be installed; only a real
`analyze`/`reconcile`/`plan`/`generate_change_set` call does, and that
call reports `UNAVAILABLE` cleanly if it is not.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from orch.credentials import CredentialStore, create_default_credential_store
from orch.diagnostic_text import bounded_diagnostic
from orch.errors import (
    CredentialStoreUnavailableError,
    InvalidAnalysisResponseError,
    InvalidChangeSetError,
    InvalidPlanResponseError,
    SnapshotTooLargeForAnalysisError,
)
from orch.change_set import ChangeSet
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
from orch.providers.response_parsing import strip_markdown_fence

DEFAULT_CONNECTION_ID = "anthropic-api"

# A non-dated, auto-updating model alias -- deliberately never a
# short-lived dated snapshot name -- injectable via the constructor so no
# specific model identifier is hardcoded into orchestration logic.
DEFAULT_MODEL = "claude-sonnet-5"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000


def _as_plan_response(response: AnalysisResponse) -> PlanResponse:
    """Mirrors `orch.providers.claude`'s identical helper -- converts a
    transport/preflight-level `AnalysisResponse` into the equivalent
    `PlanResponse`, for `plan()`'s error paths that share `analyze`'s
    transport. Never called for a successful response.
    """
    return PlanResponse(
        status=response.status,
        provider_name=response.provider_name,
        session_id=response.session_id,
        message=response.message,
        diagnostic=response.diagnostic,
    )


@dataclass(frozen=True)
class _PreflightResult:
    """Outcome of `_run_billing_and_credential_preflight` -- see that
    method. `api_key` is set only when `proceed` is True.
    """

    proceed: bool
    api_key: str | None = None
    status: ProviderStatus = ProviderStatus.AUTH_REQUIRED
    message: str = ""


@dataclass(frozen=True)
class _RawOutcome:
    """SHARED TRANSPORT result, before schema-specific decision parsing --
    mirrors `orch.providers.openai_manager._RawManagerOutcome`'s identical
    role. `raw_json` is set only when `status == ProviderStatus.SUCCESS`.
    """

    status: ProviderStatus
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""
    raw_json: object | None = None


class AnthropicApiAnalyzer(ProjectAnalyzer):
    """Anthropic API-backed `ProjectAnalyzer` for read-only project
    analysis/planning/change-generation, gated behind explicit local
    billing authorization -- see module docstring.
    """

    name = "anthropic_api"

    identity = ProviderIdentity(
        vendor=ProviderVendor.ANTHROPIC,
        connection_type=ProviderConnectionType.API_KEY,
        display_name="Anthropic API",
    )

    def __init__(
        self,
        *,
        connection_id: str = DEFAULT_CONNECTION_ID,
        credential_store: CredentialStore | None = None,
        provider_metered_api_enabled: bool = False,
        subscription_only: bool = True,
        model: str = DEFAULT_MODEL,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_snapshot_bytes: int = DEFAULT_MAX_SNAPSHOT_BYTES,
    ) -> None:
        self._connection_id = connection_id
        self._credential_store = credential_store if credential_store is not None else create_default_credential_store()
        # See module docstring "BILLING IS DOUBLY FAIL-CLOSED BY DEFAULT".
        self.provider_metered_api_enabled = provider_metered_api_enabled
        self.subscription_only = subscription_only
        self.model = model
        self.max_tokens = max_tokens
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes

    def check_availability(self) -> ProviderAvailability:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return ProviderAvailability(
                False, "The 'anthropic' package is not installed (see Orch's 'api-anthropic' optional extra)."
            )
        return ProviderAvailability(True)

    def _run_billing_and_credential_preflight(self) -> _PreflightResult:
        """Checked BEFORE ever touching the credential store or the
        network -- see module docstring. Gate order: `subscription_only`
        first (the umbrella flag), then `provider_metered_api_enabled`
        (the connection-type-specific explicit authorization), then
        credential presence. Never fabricates "available" -- only ever
        returns `proceed=True` when every deterministic local prerequisite
        is genuinely satisfied.
        """
        if self.subscription_only:
            return _PreflightResult(
                False,
                status=ProviderStatus.BILLING_UNCERTAIN,
                message=(
                    "billing.subscription_only is enabled; Orch will not use provider-metered Anthropic API "
                    "usage while this is true, regardless of any other configuration."
                ),
            )
        if not self.provider_metered_api_enabled:
            return _PreflightResult(
                False,
                status=ProviderStatus.BILLING_UNCERTAIN,
                message="billing.provider_metered_api_enabled is not enabled; provider-metered API usage is not authorized.",
            )
        try:
            secret = self._credential_store.get(self._connection_id)
        except CredentialStoreUnavailableError:
            return _PreflightResult(
                False, status=ProviderStatus.UNAVAILABLE, message="Secure credential backend is unavailable."
            )
        if secret is None:
            return _PreflightResult(
                False,
                status=ProviderStatus.AUTH_REQUIRED,
                message=f"No Anthropic API credential is configured for connection '{self._connection_id}'.",
            )
        return _PreflightResult(True, api_key=secret.reveal())

    def _run_prompt_raw(self, prompt: str, *, api_key: str) -> _RawOutcome:
        """The ONE place billing/credential preflight results in a real
        network call, subprocess-equivalent error handling, markdown-fence
        stripping, and JSON decoding happen -- mirrors
        `orch.providers.openai_manager.OpenAIManagerProvider._run_prompt_raw`'s
        identical "shared transport, distinct decision schemas" role.
        """
        try:
            import anthropic
        except ImportError:
            return _RawOutcome(
                status=ProviderStatus.UNAVAILABLE,
                message="Anthropic API provider is unavailable: the 'anthropic' package is not installed.",
            )

        try:
            # `max_retries=0`: AnalyzerRouter remains the sole retry
            # authority -- see module docstring "NO DUPLICATE RETRY LAYER".
            # `api_key` is ALWAYS this exact, explicit string -- never
            # omitted -- so the SDK's own ANTHROPIC_API_KEY environment
            # fallback is never reachable through this call.
            client = anthropic.Anthropic(api_key=api_key, max_retries=0, timeout=self.timeout_seconds)
            response = client.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            return _RawOutcome(
                status=ProviderStatus.AUTH_REQUIRED,
                message="Anthropic API authentication failed.",
                diagnostic=bounded_diagnostic(str(exc)),
            )
        except anthropic.RateLimitError as exc:
            return _RawOutcome(
                status=ProviderStatus.USAGE_LIMITED,
                message="Anthropic API usage/rate limit reached.",
                diagnostic=bounded_diagnostic(str(exc)),
            )
        except (
            anthropic.APIConnectionError,
            anthropic.InternalServerError,
            anthropic.OverloadedError,
            anthropic.ServiceUnavailableError,
        ) as exc:
            return _RawOutcome(
                status=ProviderStatus.UNAVAILABLE,
                message="Anthropic API is currently unavailable.",
                diagnostic=bounded_diagnostic(str(exc)),
            )
        except anthropic.APIResponseValidationError as exc:
            return _RawOutcome(
                status=ProviderStatus.INVALID_RESPONSE,
                message="Anthropic API returned a response the SDK could not validate.",
                diagnostic=bounded_diagnostic(str(exc)),
            )
        except anthropic.AnthropicError as exc:
            return _RawOutcome(
                status=ProviderStatus.FAILED,
                message="Anthropic API request failed.",
                diagnostic=bounded_diagnostic(str(exc)),
            )

        session_id = getattr(response, "id", None)
        content = getattr(response, "content", None) or []
        text_parts = [block.text for block in content if getattr(block, "type", None) == "text" and hasattr(block, "text")]
        raw_text = "".join(text_parts)

        if not raw_text.strip():
            return _RawOutcome(
                status=ProviderStatus.INVALID_RESPONSE,
                session_id=session_id,
                message="Anthropic API's response did not include any text content.",
            )

        inner_text = strip_markdown_fence(raw_text)
        try:
            parsed = json.loads(inner_text)
        except json.JSONDecodeError:
            return _RawOutcome(
                status=ProviderStatus.INVALID_RESPONSE,
                session_id=session_id,
                message="Anthropic API's response was not valid JSON.",
                diagnostic=bounded_diagnostic(raw_text),
            )

        return _RawOutcome(status=ProviderStatus.SUCCESS, session_id=session_id, raw_json=parsed)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE, provider_name=self.name,
                message=f"Anthropic API provider is unavailable: {availability.reason or 'not installed.'}",
            )

        preflight = self._run_billing_and_credential_preflight()
        if not preflight.proceed:
            return AnalysisResponse(status=preflight.status, provider_name=self.name, message=preflight.message)

        try:
            prompt = build_analysis_prompt(request.snapshot, max_snapshot_bytes=self.max_snapshot_bytes)
        except SnapshotTooLargeForAnalysisError as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED, provider_name=self.name,
                message="Project snapshot is too large to send for AI analysis.", diagnostic=str(exc),
            )

        raw = self._run_prompt_raw(prompt, api_key=preflight.api_key)
        return self._to_analysis_response(raw)

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        availability = self.check_availability()
        if not availability.available:
            return AnalysisResponse(
                status=ProviderStatus.UNAVAILABLE, provider_name=self.name,
                message=f"Anthropic API provider is unavailable: {availability.reason or 'not installed.'}",
            )

        preflight = self._run_billing_and_credential_preflight()
        if not preflight.proceed:
            return AnalysisResponse(status=preflight.status, provider_name=self.name, message=preflight.message)

        try:
            prompt = build_reconciliation_prompt(
                request.original_analysis, request.human_answers, request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return AnalysisResponse(
                status=ProviderStatus.FAILED, provider_name=self.name,
                message="Project snapshot is too large to send for AI reconciliation.", diagnostic=str(exc),
            )

        raw = self._run_prompt_raw(prompt, api_key=preflight.api_key)
        return self._to_analysis_response(raw)

    def plan(self, request: PlanRequest) -> PlanResponse:
        availability = self.check_availability()
        if not availability.available:
            return PlanResponse(
                status=ProviderStatus.UNAVAILABLE, provider_name=self.name,
                message=f"Anthropic API provider is unavailable: {availability.reason or 'not installed.'}",
            )

        preflight = self._run_billing_and_credential_preflight()
        if not preflight.proceed:
            return _as_plan_response(
                AnalysisResponse(status=preflight.status, provider_name=self.name, message=preflight.message)
            )

        try:
            prompt = build_planning_prompt(
                request.goal, request.project, request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes,
                advisory_decomposition=request.advisory_decomposition,
                supported_action_types=request.supported_action_types,
                human_answers=request.human_answers,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return PlanResponse(
                status=ProviderStatus.FAILED, provider_name=self.name,
                message="Project snapshot is too large to send for AI planning.", diagnostic=str(exc),
            )

        raw = self._run_prompt_raw(prompt, api_key=preflight.api_key)
        return self._to_plan_response(raw, goal=request.goal)

    def generate_change_set(self, request: ChangeGenerationRequest) -> ChangeGenerationResponse:
        availability = self.check_availability()
        if not availability.available:
            return ChangeGenerationResponse(
                status=ProviderStatus.UNAVAILABLE, provider_name=self.name,
                message=f"Anthropic API provider is unavailable: {availability.reason or 'not installed.'}",
            )

        preflight = self._run_billing_and_credential_preflight()
        if not preflight.proceed:
            return ChangeGenerationResponse(status=preflight.status, provider_name=self.name, message=preflight.message)

        prompt = build_change_generation_prompt(request)
        raw = self._run_prompt_raw(prompt, api_key=preflight.api_key)
        return self._to_change_generation_response(raw)

    def _to_analysis_response(self, raw: _RawOutcome) -> AnalysisResponse:
        if raw.status != ProviderStatus.SUCCESS:
            return AnalysisResponse(
                status=raw.status, provider_name=self.name, session_id=raw.session_id,
                message=raw.message, diagnostic=raw.diagnostic,
            )
        assert raw.raw_json is not None
        try:
            analysis = parse_project_analysis(raw.raw_json)
        except InvalidAnalysisResponseError as exc:
            return AnalysisResponse(
                status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=raw.session_id,
                message=f"Anthropic API's analysis response had missing or invalid fields: {exc}",
            )
        return AnalysisResponse(
            status=ProviderStatus.SUCCESS, provider_name=self.name, analysis=analysis,
            session_id=raw.session_id, message="Project analysis complete.",
        )

    def _to_plan_response(self, raw: _RawOutcome, *, goal: str) -> PlanResponse:
        if raw.status != ProviderStatus.SUCCESS:
            return PlanResponse(
                status=raw.status, provider_name=self.name, session_id=raw.session_id,
                message=raw.message, diagnostic=raw.diagnostic,
            )
        assert raw.raw_json is not None
        try:
            plan = parse_project_plan(raw.raw_json, goal=goal)
        except InvalidPlanResponseError as exc:
            return PlanResponse(
                status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=raw.session_id,
                message=f"Anthropic API's plan response had missing or invalid fields: {exc}",
            )
        return PlanResponse(
            status=ProviderStatus.SUCCESS, provider_name=self.name, plan=plan,
            session_id=raw.session_id, message="Task plan complete.",
        )

    def _to_change_generation_response(self, raw: _RawOutcome) -> ChangeGenerationResponse:
        if raw.status != ProviderStatus.SUCCESS:
            return ChangeGenerationResponse(
                status=raw.status, provider_name=self.name, session_id=raw.session_id,
                message=raw.message, diagnostic=raw.diagnostic,
            )
        assert raw.raw_json is not None
        try:
            change_set = ChangeSet.from_dict(raw.raw_json)
        except InvalidChangeSetError as exc:
            return ChangeGenerationResponse(
                status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=raw.session_id,
                message=f"Anthropic API's change-set response had missing or invalid fields: {exc}",
            )
        return ChangeGenerationResponse(
            status=ProviderStatus.SUCCESS, provider_name=self.name, change_set=change_set,
            session_id=raw.session_id, message="Change set generated.",
        )
