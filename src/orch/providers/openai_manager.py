"""OpenAI/ChatGPT manager adapter -- Orch's first `ManagerProvider` implementation.

Reuses the SAME Codex CLI transport and subscription/billing safety
preflight `orch.providers.codex.CodexAnalyzer` already implements and this
codebase already trusts (`_classify_subscription_safety`,
`_classify_billing_source`, `build_child_environment`,
`BLOCKED_ENV_VARS_SUBSCRIPTION_ONLY`, `_looks_like_usage_limit`,
`_looks_like_auth_required`, `_strip_markdown_fence`,
`_extract_session_id_from_jsonl`) -- imported directly rather than
re-derived, so there is exactly ONE place that decides whether a Codex CLI
invocation would stay within included ChatGPT subscription usage. See
`orch.orchestrator`'s "DO NOT CONFUSE CODEX WITH MANAGER SEMANTICS": this
module is architecturally the MANAGER role, never the worker -- it uses
its OWN manager-specific prompts (`orch.providers.manager_prompt`) and its
OWN strict `orch.manager_decision.ManagerDecision` output contract, never
a `ChangeSet`/`ProjectPlan`. It is not a renamed `CodexAnalyzer`.

BILLING SAFETY (read before touching this file): exactly like
`CodexAnalyzer`, `_classify_billing_source`'s verified-signal list is
EMPTY as of this writing (no released Codex CLI version exposes a
verified, machine-readable signal that the next request would draw only
on included ChatGPT subscription allowance -- see `orch.providers.codex`'s
"BILLING-SOURCE SAFETY" for the full investigation). That means, in
`subscription_only=True, allow_paid_fallback=False` mode (Orch's
documented default), a real manager call through this adapter ALWAYS
currently returns `ProviderStatus.BILLING_UNCERTAIN` before ever invoking
`codex exec` -- this is the intended, fail-closed behavior this
milestone's billing rule requires, not a bug or an unfinished stub. The
transport/prompt/parsing code below is fully implemented and exercised by
this module's own tests (with an injected doctor-check response that
DOES pass, to prove the rest of the pipeline is real) so that a future,
version-verified billing signal (added to
`orch.providers.codex._VERIFIED_INCLUDED_USAGE_SIGNALS`) makes a real
manager call work immediately, with no further change needed here.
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
from orch.errors import InvalidManagerDecisionError, SnapshotTooLargeForAnalysisError
from orch.manager_decision import parse_manager_decision
from orch.providers.base import ProviderAvailability, ProviderStatus
from orch.providers.codex import (
    _classify_billing_source,
    _classify_subscription_safety,
    _extract_session_id_from_jsonl,
    _looks_like_auth_required,
    _looks_like_usage_limit,
    _strip_markdown_fence,
    build_child_environment,
)
from orch.providers.manager_base import ManagerEvaluationRequest, ManagerGoalRequest, ManagerProvider, ManagerResponse
from orch.providers.manager_prompt import build_manager_evaluation_prompt, build_manager_goal_prompt

DEFAULT_EXECUTABLE_NAME = "codex"
DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_SNAPSHOT_BYTES = 1_500_000


class OpenAIManagerProvider(ManagerProvider):
    """Codex-CLI-backed `ManagerProvider` for read-only strategic decisions.

    Subprocess execution is injectable via `runner` and executable
    resolution via `which`, so tests never need a real Codex/ChatGPT
    installation or a real subprocess call -- mirrors `CodexAnalyzer`'s
    identical testing posture exactly.
    """

    name = "openai"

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
        self.allow_paid_fallback = allow_paid_fallback
        self.timeout_seconds = timeout_seconds
        self.max_snapshot_bytes = max_snapshot_bytes

    def _resolve_executable(self) -> str | None:
        return self._which(self._executable_name)

    def check_availability(self) -> ProviderAvailability:
        resolved = self._resolve_executable()
        if not resolved:
            return ProviderAvailability(False, f"Codex CLI ('{self._executable_name}') was not found on PATH.")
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

    def _run_doctor_check(self, executable: str, cwd: str, env: dict[str, str]) -> ManagerResponse | None:
        """Subscription/billing safety preflight -- mirrors
        `CodexAnalyzer._run_doctor_check` exactly, reusing the SAME
        classification helpers (see module docstring). Returns `None` when
        safe to proceed, otherwise a controlled `ManagerResponse` to return
        immediately without ever invoking `codex exec`.
        """
        command = self._build_doctor_command(executable)
        try:
            result = self._runner(
                command, cwd=cwd, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=self.timeout_seconds,
            )
        except FileNotFoundError:
            return ManagerResponse(
                status=ProviderStatus.UNAVAILABLE, provider_name=self.name,
                message="Codex executable could not be launched for the subscription-safety check.",
            )
        except subprocess.TimeoutExpired:
            return ManagerResponse(
                status=ProviderStatus.AUTH_REQUIRED, provider_name=self.name,
                message="Could not verify Codex's authentication/provider configuration in time; refusing to risk unintended billing.",
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return ManagerResponse(
                status=ProviderStatus.AUTH_REQUIRED, provider_name=self.name,
                message="Could not verify Codex's authentication/provider configuration; refusing to risk unintended billing.",
                diagnostic=str(exc),
            )

        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            return ManagerResponse(
                status=ProviderStatus.AUTH_REQUIRED, provider_name=self.name,
                message="Codex's diagnostic report could not be parsed; refusing to risk unintended billing.",
                diagnostic=result.stdout[:2000],
            )

        is_safe, reason = _classify_subscription_safety(report)
        if not is_safe:
            return ManagerResponse(status=ProviderStatus.AUTH_REQUIRED, provider_name=self.name, message=reason)

        if not self.allow_paid_fallback:
            category, billing_reason = _classify_billing_source(report)
            if category != BillingCategory.INCLUDED_SUBSCRIPTION_USAGE:
                return ManagerResponse(status=ProviderStatus.BILLING_UNCERTAIN, provider_name=self.name, message=billing_reason)
        return None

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

    def _interpret_exec_result(self, result: subprocess.CompletedProcess[str], output_last_message_path: str) -> ManagerResponse:
        combined = f"{result.stdout}\n{result.stderr}"

        if result.returncode != 0:
            if _looks_like_usage_limit(combined):
                return ManagerResponse(status=ProviderStatus.USAGE_LIMITED, provider_name=self.name, message="Codex appears to be usage-limited right now.", diagnostic=combined[:2000])
            if _looks_like_auth_required(combined):
                return ManagerResponse(status=ProviderStatus.AUTH_REQUIRED, provider_name=self.name, message="Codex requires authentication (try `codex login`).", diagnostic=combined[:2000])
            return ManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Codex exited with an error during a manager decision.", diagnostic=combined[:2000])

        session_id = _extract_session_id_from_jsonl(result.stdout)

        output_path = Path(output_last_message_path)
        if not output_path.exists():
            return ManagerResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=session_id, message="Codex did not produce a final output message.", diagnostic=combined[:2000])

        try:
            raw_message = output_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return ManagerResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=session_id, message=f"Codex's output message file could not be read: {exc}")

        if not raw_message.strip():
            return ManagerResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=session_id, message="Codex's final output message was empty.")

        inner_text = _strip_markdown_fence(raw_message)
        try:
            inner = json.loads(inner_text)
        except json.JSONDecodeError:
            return ManagerResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=session_id, message="Codex's manager-decision result was not valid JSON.", diagnostic=raw_message[:2000])

        try:
            decision = parse_manager_decision(inner)
        except InvalidManagerDecisionError as exc:
            return ManagerResponse(status=ProviderStatus.INVALID_RESPONSE, provider_name=self.name, session_id=session_id, message=f"Codex's manager-decision response had missing or invalid fields: {exc}")

        return ManagerResponse(status=ProviderStatus.SUCCESS, provider_name=self.name, decision=decision, session_id=session_id, message="Manager decision complete.")

    def _run_prompt(self, prompt: str, *, scratch_prefix: str) -> ManagerResponse:
        executable = self._resolve_executable()
        if executable is None:
            return ManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message="OpenAI manager provider is unavailable: Codex CLI not found.")
        child_env = build_child_environment(subscription_only=self.subscription_only, base_env=self._env_provider())

        scratch_dir = tempfile.mkdtemp(prefix=scratch_prefix)
        try:
            if self.subscription_only:
                safety_response = self._run_doctor_check(executable, scratch_dir, child_env)
                if safety_response is not None:
                    return safety_response

            output_last_message_path = str(Path(scratch_dir) / "orch-openai-manager-output.txt")
            command = self._build_exec_command(executable, output_last_message_path)
            outcome = self._run_exec_subprocess(command, scratch_dir, child_env, prompt)
            if isinstance(outcome, ManagerResponse):
                return outcome
            return self._interpret_exec_result(outcome, output_last_message_path)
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
            )
        except SnapshotTooLargeForAnalysisError as exc:
            return ManagerResponse(status=ProviderStatus.FAILED, provider_name=self.name, message="Project snapshot is too large to send for a manager decision.", diagnostic=str(exc))

        return self._run_prompt(prompt, scratch_prefix="orch-openai-manager-goal-")

    def evaluate_result(self, request: ManagerEvaluationRequest) -> ManagerResponse:
        availability = self.check_availability()
        if not availability.available:
            return ManagerResponse(status=ProviderStatus.UNAVAILABLE, provider_name=self.name, message=f"OpenAI manager provider is unavailable: {availability.reason or 'not installed.'}")

        prompt = build_manager_evaluation_prompt(
            request.original_goal, request.delegated_task, request.worker_result, request.execution_summary, request.project,
            human_answers=request.human_answers,
        )
        return self._run_prompt(prompt, scratch_prefix="orch-openai-manager-eval-")
