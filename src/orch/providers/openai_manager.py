"""OpenAI/ChatGPT manager adapter -- Orch's first `ManagerProvider` implementation.

Reuses the SAME Codex CLI transport and subscription/billing safety
preflight `orch.providers.codex.CodexAnalyzer` already implements and this
codebase already trusts, via the shared `orch.providers.codex_account`
module (`run_billing_preflight`, `build_child_environment`,
`_looks_like_usage_limit`, `_looks_like_auth_required`,
`_strip_markdown_fence`, `_extract_session_id_from_jsonl`) -- imported
from that ONE shared place rather than re-derived or reached-into from a
sibling adapter's internals, so there is exactly ONE place that decides
whether a Codex CLI invocation would stay within included ChatGPT
subscription usage (see `orch.providers.codex_account`'s module docstring
for the full investigation). See `orch.orchestrator`'s "DO NOT CONFUSE
CODEX WITH MANAGER SEMANTICS": this module is architecturally the MANAGER
role, never the worker -- it uses its OWN manager-specific prompts
(`orch.providers.manager_prompt`) and its OWN strict
`orch.manager_decision.ManagerDecision` output contract, never a
`ChangeSet`/`ProjectPlan`. It is not a renamed `CodexAnalyzer`.

BILLING SAFETY (read before touching this file): exactly like
`CodexAnalyzer`, `orch.providers.codex_account`'s `codex doctor --json`
-based verified-signal list (`_VERIFIED_INCLUDED_USAGE_SIGNALS`) is EMPTY
as of this writing -- no released Codex CLI version exposes a verified,
machine-readable DOCTOR-REPORT field confirming the next request would
draw only on included ChatGPT subscription allowance (see that module's
"BILLING-SOURCE SAFETY"). That mechanism alone would make every real
manager call return `ProviderStatus.BILLING_UNCERTAIN` -- but it is NOT
the only gate `run_billing_preflight` applies. The AUTHORITATIVE signal is
`orch.providers.codex_account`'s app-server account/rate-limit preflight
(`query_account_rate_limits`/`classify_account_rate_limits`, or
`classify_no_paid_fallback` when a caller passes
`human_auto_reload_confirmed_off=True` -- see `orch orchestrate
--confirm-auto-reload-off`), which DOES let a real `codex exec` manager
call proceed once it positively confirms a healthy ChatGPT-subscription
account (see that module's "APP-SERVER ACCOUNT/RATE-LIMIT PREFLIGHT" /
"NO_PAID_FALLBACK POLICY"). So, in `subscription_only=True,
allow_paid_fallback=False` mode (Orch's documented default), a real
manager call through this adapter returns `BILLING_UNCERTAIN` ONLY when
the app-server preflight itself cannot be queried or cannot positively
confirm safety (e.g. in a test environment where it is deliberately left
unmocked) -- it is not an unconditional, permanent block. This is exactly
what the first real live-orchestration session
(`060c1af6b84e4c5eafe65a39ce2a13dd`) demonstrated: the app-server preflight
passed and a real `codex exec` manager-decision call WAS attempted (it
then failed at the transport layer on a stale, unsupported
`--ask-for-approval` CLI flag -- see `orch.providers.codex_cli_compat`,
added to prevent that class of failure from recurring silently). The
transport/prompt/parsing code below is fully implemented and exercised by
this module's own tests (with an injected doctor-check/app-server response
that DOES pass, to prove the rest of the pipeline is real); a future,
version-verified DOCTOR-REPORT billing signal (added to
`orch.providers.codex_account._VERIFIED_INCLUDED_USAGE_SIGNALS`) would
simply be an ADDITIONAL way to pass this gate, not a prerequisite for the
one that already works today.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from orch.errors import InvalidManagerDecisionError, InvalidStageManagerDecisionError, SnapshotTooLargeForAnalysisError
from orch.manager_decision import parse_manager_decision
from orch.providers.base import ProviderAvailability, ProviderStatus
from orch.providers.codex_account import (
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
from orch.providers.manager_base import (
    ManagerEvaluationRequest,
    ManagerGoalRequest,
    ManagerProvider,
    ManagerResponse,
    StageManagerEvaluationRequest,
    StageManagerGoalRequest,
    StageManagerResponse,
)
from orch.providers.manager_prompt import build_manager_evaluation_prompt, build_manager_goal_prompt
from orch.providers.roadmap_prompt import build_stage_manager_evaluation_prompt, build_stage_manager_goal_prompt
from orch.stage_decision import parse_stage_manager_decision

DEFAULT_EXECUTABLE_NAME = "codex"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000


@dataclass(frozen=True)
class _RawManagerOutcome:
    """SHARED TRANSPORT result, before schema-specific decision parsing --
    see `OpenAIManagerProvider._interpret_exec_result_raw`'s docstring.
    `raw_json` is set only when `status == ProviderStatus.SUCCESS` (a
    successfully decoded JSON object, not yet validated against either
    decision schema).
    """

    status: ProviderStatus
    session_id: str | None = None
    message: str = ""
    diagnostic: str = ""
    raw_json: object | None = None


class OpenAIManagerProvider(ManagerProvider):
    """Codex-CLI-backed `ManagerProvider` for read-only strategic decisions.

    Subprocess execution is injectable via `runner` and executable
    resolution via `which`, so tests never need a real Codex/ChatGPT
    installation or a real subprocess call -- mirrors `CodexAnalyzer`'s
    identical testing posture exactly.
    """

    name = "openai"

    # See `orch.providers.domain` module docstring -- vendor/connection-type
    # identity, additive alongside `name` above. Never used for routing,
    # auth, or billing decisions in this milestone.
    identity = ProviderIdentity(
        vendor=ProviderVendor.OPENAI,
        connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI,
        display_name="OpenAI / ChatGPT (Manager)",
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
        # (see `orch.providers.codex.CodexAnalyzer`'s identical parameter
        # for why this is separate from `runner`).
        self._popen_factory = popen_factory
        self._env_provider = env_provider or (lambda: os.environ)
        self.subscription_only = subscription_only
        self.allow_paid_fallback = allow_paid_fallback
        # See `CodexAnalyzer`'s identical parameter -- a HUMAN-supplied,
        # session-scoped assertion (never inferred/AI-supplied/permanent)
        # that switches this adapter's billing decision to the narrower
        # NO_PAID_FALLBACK policy. Defaults to False: the strict classifier
        # remains the default, unchanged, unless explicitly opted into.
        self.human_auto_reload_confirmed_off = human_auto_reload_confirmed_off
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes
        # Memoized `codex_cli_compat.check_codex_exec_capabilities` result --
        # see `_check_cli_capabilities` and `CodexAnalyzer`'s identical
        # field. Computed at most once per instance's lifetime.
        self._exec_capability_result: CliCapabilityResult | None = None

    def _resolve_executable(self) -> str | None:
        return self._which(self._executable_name)

    def check_availability(self) -> ProviderAvailability:
        resolved = self._resolve_executable()
        if not resolved:
            return ProviderAvailability(False, f"Codex CLI ('{self._executable_name}') was not found on PATH.")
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

    def _check_cli_capabilities(self, executable: str) -> ManagerResponse | None:
        """CLI-capability preflight -- see `orch.providers.codex_cli_compat`
        module docstring and `CodexAnalyzer._check_cli_capabilities`'s
        identical counterpart. Returns `None` when safe to proceed to a
        real `codex exec` invocation, otherwise a controlled
        `ManagerResponse` (`UNAVAILABLE`) to return immediately instead.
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
        return ManagerResponse(
            status=result.status, provider_name=self.name, message=result.message, diagnostic=result.diagnostic
        )

    def _run_doctor_check(self, executable: str, cwd: str, env: dict[str, str]) -> ManagerResponse | None:
        """Subscription/billing safety preflight. Returns `None` when safe
        to proceed, otherwise a controlled `ManagerResponse` to return
        immediately without ever invoking `codex exec`.

        Delegates entirely to `orch.providers.codex_account.run_billing_preflight`
        -- the ONE shared classification `orch.providers.codex.CodexAnalyzer`
        also uses (see module docstring "avoid duplicate billing logic");
        this method only converts a non-proceeding result into this
        adapter's own `ManagerResponse` type.
        """
        result = run_billing_preflight(
            executable=executable, cwd=cwd, env=env, runner=self._runner,
            timeout_seconds=self.timeout_seconds, subscription_only=True,
            allow_paid_fallback=self.allow_paid_fallback, popen_factory=self._popen_factory,
            human_auto_reload_confirmed_off=self.human_auto_reload_confirmed_off,
        )
        if result.proceed:
            return None
        return ManagerResponse(
            status=result.status, provider_name=self.name, message=result.message, diagnostic=result.diagnostic
        )

    def _run_exec_subprocess(
        self, command: list[str], cwd: str, env: dict[str, str], prompt: str
    ) -> subprocess.CompletedProcess[str] | ManagerResponse:
        try:
            return self._runner(
                command, cwd=cwd, env=env, input=prompt, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout_seconds,
            )
        except FileNotFoundError:
            return ManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message="Codex executable could not be launched.")
        except subprocess.TimeoutExpired:
            return ManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Manager decision request timed out.")
        except (OSError, subprocess.SubprocessError) as exc:
            return ManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Codex could not be executed.", diagnostic=str(exc))

    def _interpret_exec_result_raw(
        self, result: subprocess.CompletedProcess[str], output_last_message_path: str
    ) -> "_RawManagerOutcome":
        """SHARED TRANSPORT, DISTINCT DECISION SCHEMAS: parses the Codex CLI
        subprocess result up to (and including) "valid JSON object", but
        does NOT parse it into either `orch.manager_decision.ManagerDecision`
        or `orch.stage_decision.StageManagerDecision` -- that final,
        schema-specific step is the caller's job (`analyze_goal`/
        `evaluate_result` vs. `analyze_stage_goal`/`evaluate_stage_result`).
        This is the ONE place billing preflight, CLI-capability checks,
        subprocess invocation, output-last-message reading, markdown-fence
        stripping, and JSON decoding happen for EVERY manager call this
        provider makes, regardless of decision schema -- see
        `orch.providers.manager_base.ManagerProvider`'s docstring "SHARED
        TRANSPORT, DISTINCT DECISION SCHEMAS".
        """
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return _RawManagerOutcome(status=ProviderStatus.USAGE_LIMITED, message="Codex appears to be usage-limited right now.", diagnostic=combined[:2000])
            if _looks_like_auth_required(combined):
                return _RawManagerOutcome(status=ProviderStatus.AUTH_REQUIRED, message="Codex requires authentication (try `codex login`).", diagnostic=combined[:2000])
            return _RawManagerOutcome(status=ProviderStatus.FAILED, message="Codex exited with an error during a manager decision.", diagnostic=combined[:2000])

        session_id = _extract_session_id_from_jsonl(result.stdout)

        output_path = Path(output_last_message_path)
        if not output_path.exists():
            return _RawManagerOutcome(status=ProviderStatus.INVALID_RESPONSE, session_id=session_id, message="Codex did not produce a final output message.", diagnostic=combined[:2000])

        try:
            raw_message = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return _RawManagerOutcome(status=ProviderStatus.INVALID_RESPONSE, session_id=session_id, message=f"Codex's output message file could not be read: {exc}")

        if not raw_message.strip():
            return _RawManagerOutcome(status=ProviderStatus.INVALID_RESPONSE, session_id=session_id, message="Codex's final output message was empty.")

        inner_text = _strip_markdown_fence(raw_message)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return _RawManagerOutcome(status=ProviderStatus.INVALID_RESPONSE, session_id=session_id, message="Codex's manager-decision result was not valid JSON.", diagnostic=raw_message[:2000])

        return _RawManagerOutcome(status=ProviderStatus.SUCCESS, session_id=session_id, raw_json=inner)

    def _run_prompt_raw(self, prompt: str, *, scratch_prefix: str) -> "_RawManagerOutcome":
        executable = self._resolve_executable()
        if executable is None:
            return _RawManagerOutcome(status=ProviderStatus.UNAVAILABLE, message="OpenAI manager provider is unavailable: Codex CLI not found.")
        child_env = build_child_environment(subscription_only=self.subscription_only, base_env=self._env_provider())

        scratch_dir = tempfile.mkdtemp(prefix=scratch_prefix)
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return _RawManagerOutcome(
                        status=safety_response.status, message=safety_response.message, diagnostic=safety_response.diagnostic
                    )

            capability_response = self._check_cli_capabilities(executable)
            if capability_response is not None:
                return _RawManagerOutcome(
                    status=capability_response.status, message=capability_response.message, diagnostic=capability_response.diagnostic
                )

            output_last_message_path = str(Path(scratch_dir) / "orch-openai-manager-output.txt")
            command = self._build_exec_command(executable, output_last_message_path)
            outcome = self._run_exec_subprocess(command, scratch_dir, child_env, prompt)
            if isinstance(outcome, ManagerResponse):
                return _RawManagerOutcome(status=outcome.status, message=outcome.message, diagnostic=outcome.diagnostic)
            return self._interpret_exec_result_raw(outcome, output_last_message_path)
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def analyze_goal(self, request: ManagerGoalRequest) -> ManagerResponse:
        availability = self.check_availability()
        if not availability.available:
            return ManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message=f"OpenAI manager provider is unavailable: {availability.reason or 'not installed.'}")

        try:
            prompt = build_manager_goal_prompt(
                request.goal, request.project, request.snapshot,
                max_snapshot_bytes=self.max_snapshot_bytes, human_answers=request.human_answers,
                evidence=request.evidence,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return ManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Project snapshot is too large to send for a manager decision.", diagnostic=str(exc))

        raw = self._run_prompt_raw(prompt, scratch_prefix="orch-openai-manager-goal-")
        return self._to_manager_response(raw)

    def evaluate_result(self, request: ManagerEvaluationRequest) -> ManagerResponse:
        availability = self.check_availability()
        if not availability.available:
            return ManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message=f"OpenAI manager provider is unavailable: {availability.reason or 'not installed.'}")

        prompt = build_manager_evaluation_prompt(
            request.original_goal, request.delegated_task, request.worker_result, request.execution_summary, request.project,
            human_answers=request.human_answers, evidence=request.evidence,
            force_convergence_notice=request.force_convergence_notice,
        )
        raw = self._run_prompt_raw(prompt, scratch_prefix="orch-openai-manager-eval-")
        return self._to_manager_response(raw)

    def _to_manager_response(self, raw: "_RawManagerOutcome") -> ManagerResponse:
        if raw.status != ProviderStatus.SUCCESS:
            return ManagerResponse(status=raw.status, provider_name=self.name, session_id=raw.session_id, message=raw.message, diagnostic=raw.diagnostic)
        assert raw.raw_json is not None
        try:
            decision = parse_manager_decision(raw.raw_json)
        except InvalidManagerDecisionError as exc:
            return ManagerResponse(
                status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=raw.session_id,
                message=f"Codex's manager-decision response had missing or invalid fields: {exc}",
            )
        return ManagerResponse(status=ProviderStatus.SUCCESS, provider_name=self.name, decision=decision, session_id=raw.session_id, message="Manager decision complete.")

    def _to_stage_manager_response(self, raw: "_RawManagerOutcome") -> StageManagerResponse:
        if raw.status != ProviderStatus.SUCCESS:
            return StageManagerResponse(status=raw.status, provider_name=self.name, session_id=raw.session_id, message=raw.message, diagnostic=raw.diagnostic)
        assert raw.raw_json is not None
        try:
            decision = parse_stage_manager_decision(raw.raw_json)
        except InvalidStageManagerDecisionError as exc:
            return StageManagerResponse(
                status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=raw.session_id,
                message=f"Codex's stage-manager-decision response had missing or invalid fields: {exc}",
            )
        return StageManagerResponse(status=ProviderStatus.SUCCESS, provider_name=self.name, decision=decision, session_id=raw.session_id, message="Stage manager decision complete.")

    def analyze_stage_goal(self, request: StageManagerGoalRequest) -> StageManagerResponse:
        availability = self.check_availability()
        if not availability.available:
            return StageManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message=f"OpenAI manager provider is unavailable: {availability.reason or 'not installed.'}")

        try:
            prompt = build_stage_manager_goal_prompt(
                request.roadmap, request.current_stage_id, request.project, request.snapshot,
                capability_manifest=request.capability_manifest,
                prior_stage_summaries=request.prior_stage_summaries,
                prior_attempt_notes=request.prior_attempt_notes,
                max_snapshot_bytes=self.max_snapshot_bytes, human_answers=request.human_answers,
                evidence=request.evidence,
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return StageManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Project snapshot is too large to send for a stage manager decision.", diagnostic=str(exc))

        raw = self._run_prompt_raw(prompt, scratch_prefix="orch-openai-stage-manager-goal-")
        return self._to_stage_manager_response(raw)

    def evaluate_stage_result(self, request: StageManagerEvaluationRequest) -> StageManagerResponse:
        availability = self.check_availability()
        if not availability.available:
            return StageManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message=f"OpenAI manager provider is unavailable: {availability.reason or 'not installed.'}")

        prompt = build_stage_manager_evaluation_prompt(
            request.roadmap, request.current_stage_id, request.original_goal, request.delegated_task,
            request.worker_result, request.execution_summary, request.project,
            capability_manifest=request.capability_manifest, human_answers=request.human_answers,
            evidence=request.evidence, force_convergence_notice=request.force_convergence_notice,
        )
        raw = self._run_prompt_raw(prompt, scratch_prefix="orch-openai-stage-manager-eval-")
        return self._to_stage_manager_response(raw)
