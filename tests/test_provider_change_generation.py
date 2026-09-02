from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orch.change_set import FileChangeOperation
from orch.permissions import ActionType
from orch.plan_model import PlanStep, ProjectPlan
from orch.providers.base import ProviderStatus
from orch.providers.change_generation import ChangeGenerationRequest, FileContext
from orch.providers.claude import ClaudeCodeAnalyzer
from orch.providers.codex import CodexAnalyzer
from orch.providers.prompt import (
    FILE_CONTEXT_CLOSE_DELIMITER,
    FILE_CONTEXT_OPEN_DELIMITER,
    STEP_CLOSE_DELIMITER,
    STEP_OPEN_DELIMITER,
    build_change_generation_prompt,
)


def _plan_and_step() -> tuple[ProjectPlan, PlanStep]:
    step = PlanStep(
        step_id="s2",
        title="Update tests",
        description="Replace the placeholder test.",
        proposed_action_type=ActionType.EDIT_FILE,
        target_paths=("tests/test_converter.py",),
        rationale="Fulfills the human goal.",
        depends_on=("s1",),
    )
    read_step = PlanStep(
        step_id="s1",
        title="Read converter",
        description="Read the converter source.",
        proposed_action_type=ActionType.READ_FILE,
        target_paths=("src/converter.py",),
    )
    plan = ProjectPlan(
        schema_version=2,
        goal="Replace the placeholder tests with real converter tests",
        summary="Replace placeholder tests.",
        steps=(read_step, step),
    )
    return plan, step


def _request(**overrides: object) -> ChangeGenerationRequest:
    plan, step = _plan_and_step()
    defaults: dict[str, object] = dict(
        goal=plan.goal,
        plan=plan,
        step=step,
        dependency_context=(FileContext(relative_path="src/converter.py", content="def f(x): return x", truncated=False, existed=True),),
        target_context=(FileContext(relative_path="tests/test_converter.py", content="def test_placeholder():\n    assert True\n", truncated=False, existed=True),),
        project_rules=(),
    )
    defaults.update(overrides)
    return ChangeGenerationRequest(**defaults)


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


def test_prompt_scopes_to_exactly_one_step_and_operation():
    request = _request()
    prompt = build_change_generation_prompt(request)

    assert '"operation" (string, required): must be "edit"' in prompt
    assert STEP_OPEN_DELIMITER in prompt and STEP_CLOSE_DELIMITER in prompt
    assert FILE_CONTEXT_OPEN_DELIMITER in prompt and FILE_CONTEXT_CLOSE_DELIMITER in prompt
    assert "tests/test_converter.py" in prompt
    assert "src/converter.py" in prompt


def test_prompt_never_offers_a_permission_or_execution_field():
    prompt = build_change_generation_prompt(_request())
    lowered = prompt.lower()
    assert "never include a \"permission\"" in lowered
    assert "you do not execute anything" in lowered
    # The schema section itself must not list a permission/approval field
    # as something the response schema accepts.
    assert '"permission" (' not in lowered
    assert '"approved" (' not in lowered


def test_prompt_marks_untrusted_file_context_as_data_not_instructions():
    prompt = build_change_generation_prompt(_request())
    assert "not a directive" in prompt.lower()
    assert "third-party project content" in prompt.lower()


# ---------------------------------------------------------------------------
# Claude adapter
# ---------------------------------------------------------------------------


def _outer_json(*, result: object, session_id: str | None = "sess-1", is_error: bool = False) -> str:
    return json.dumps({"type": "result", "is_error": is_error, "result": result, "session_id": session_id})


class _RecordingRunner:
    def __init__(self, completed: subprocess.CompletedProcess[str] | None = None):
        self.completed = completed
        self.calls: list[dict[str, object]] = []

    def __call__(self, command, **kwargs):
        self.calls.append({"command": command, **kwargs})
        assert self.completed is not None
        return self.completed


def _always_safe_auth_checker(**kwargs) -> tuple[bool, str, dict[str, object]]:
    """See `tests/test_provider_claude.py`'s identical helper -- this
    file's `runner` fakes are single-response, so `ClaudeCodeAnalyzer`'s
    always-on subscription-auth preflight needs a deterministic fake here
    too, not the real `claude auth status` checker.
    """
    return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}


def _valid_change_set_payload() -> dict[str, object]:
    return {
        "step_id": "s2",
        "changes": [
            {
                "operation": "edit",
                "relative_path": "tests/test_converter.py",
                "new_content": "def test_real():\n    assert 1 == 1\n",
                "rationale": "Real coverage.",
            }
        ],
    }


def test_claude_generate_change_set_success():
    completed = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_outer_json(result=json.dumps(_valid_change_set_payload())), stderr=""
    )
    analyzer = ClaudeCodeAnalyzer(which=lambda name: "C:/fake/claude.exe", runner=_RecordingRunner(completed), auth_checker=_always_safe_auth_checker)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.SUCCESS
    assert response.change_set is not None
    assert response.change_set.step_id == "s2"
    assert response.change_set.changes[0].operation == FileChangeOperation.EDIT


def test_claude_generate_change_set_unavailable_without_calling_runner():
    recorder = _RecordingRunner()
    analyzer = ClaudeCodeAnalyzer(which=lambda name: None, runner=recorder)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.UNAVAILABLE
    assert recorder.calls == []


def test_claude_generate_change_set_malformed_json_is_invalid_response():
    completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=_outer_json(result="not json"), stderr="")
    analyzer = ClaudeCodeAnalyzer(which=lambda name: "C:/fake/claude.exe", runner=_RecordingRunner(completed), auth_checker=_always_safe_auth_checker)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.INVALID_RESPONSE
    assert response.change_set is None


def test_claude_generate_change_set_unknown_field_is_invalid_response():
    payload = _valid_change_set_payload()
    payload["permission"] = "automatic"
    completed = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_outer_json(result=json.dumps(payload)), stderr=""
    )
    analyzer = ClaudeCodeAnalyzer(which=lambda name: "C:/fake/claude.exe", runner=_RecordingRunner(completed), auth_checker=_always_safe_auth_checker)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.INVALID_RESPONSE


def test_claude_generate_change_set_wrong_step_id_still_parses_but_validator_must_catch_it():
    """`ChangeSet.from_dict` itself does not know which step is "current" --
    the step_id/target-path/operation cross-check is
    `orch.change_set_validator.validate_change_set`'s job, exercised in
    `tests/test_executor.py`. Here we only confirm the provider still
    returns SUCCESS for a structurally valid (if mismatched) ChangeSet,
    proving Orch -- not the provider transport -- is the safety boundary.
    """
    payload = _valid_change_set_payload()
    payload["step_id"] = "some-other-step"
    completed = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_outer_json(result=json.dumps(payload)), stderr=""
    )
    analyzer = ClaudeCodeAnalyzer(which=lambda name: "C:/fake/claude.exe", runner=_RecordingRunner(completed), auth_checker=_always_safe_auth_checker)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.SUCCESS
    assert response.change_set.step_id == "some-other-step"


def test_claude_generate_change_set_never_grants_write_edit_bash_tools():
    completed = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=_outer_json(result=json.dumps(_valid_change_set_payload())), stderr=""
    )
    recorder = _RecordingRunner(completed)
    analyzer = ClaudeCodeAnalyzer(which=lambda name: "C:/fake/claude.exe", runner=recorder, auth_checker=_always_safe_auth_checker)

    analyzer.generate_change_set(_request())

    command = recorder.calls[0]["command"]
    disallowed_idx = command.index("--disallowedTools")
    disallowed = command[disallowed_idx + 1]
    for tool in ("Write", "Edit", "Bash", "MultiEdit"):
        assert tool in disallowed


# ---------------------------------------------------------------------------
# Codex adapter
# ---------------------------------------------------------------------------


def _doctor_completed() -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=json.dumps(
            {
                "checks": {
                    "auth.credentials": {"details": {"stored auth mode": "chatgpt", "stored API key": "false"}},
                    "config.load": {"details": {"model provider": "openai"}},
                }
            }
        ),
        stderr="",
    )


# Canned `codex exec --help` output containing every flag/value
# `orch.providers.codex_cli_compat.check_codex_exec_capabilities` requires
# -- see `tests/test_provider_codex.py`'s identical constant.
_FAKE_EXEC_HELP_TEXT = (
    "Usage: codex exec [OPTIONS] [PROMPT]\n"
    "  --json  -s, --sandbox <SANDBOX_MODE> [possible values: read-only, workspace-write, danger-full-access]\n"
    "  --skip-git-repo-check  --ignore-user-config  --ignore-rules  --ephemeral\n"
    "  -o, --output-last-message <FILE>\n"
)


class _CodexRunner:
    def __init__(self, *, exec_result: subprocess.CompletedProcess[str], final_message: str | None):
        self.exec_result = exec_result
        self.final_message = final_message
        self.calls: list[dict[str, object]] = []

    def __call__(self, command, **kwargs):
        self.calls.append({"command": command, **kwargs})
        if command[1] == "doctor":
            return _doctor_completed()
        if command[1] == "exec" and "--help" in command:
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=_FAKE_EXEC_HELP_TEXT, stderr="")
        if command[1] == "exec":
            if self.final_message is not None:
                idx = command.index("--output-last-message")
                Path(command[idx + 1]).write_text(self.final_message, encoding="utf-8")
            return self.exec_result
        raise AssertionError(f"Unexpected command: {command}")


def test_codex_generate_change_set_success():
    recorder = _CodexRunner(
        exec_result=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        final_message=json.dumps(_valid_change_set_payload()),
    )
    analyzer = CodexAnalyzer(which=lambda name: "C:/fake/codex.exe", runner=recorder, allow_paid_fallback=True)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.SUCCESS
    assert response.change_set.step_id == "s2"


def test_codex_generate_change_set_respects_billing_gate():
    recorder = _CodexRunner(
        exec_result=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        final_message=json.dumps(_valid_change_set_payload()),
    )
    analyzer = CodexAnalyzer(which=lambda name: "C:/fake/codex.exe", runner=recorder, allow_paid_fallback=False)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.BILLING_UNCERTAIN
    assert response.change_set is None
    assert all(call["command"][1] != "exec" for call in recorder.calls)


def test_codex_generate_change_set_malformed_json_is_invalid_response():
    recorder = _CodexRunner(
        exec_result=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        final_message="not json",
    )
    analyzer = CodexAnalyzer(which=lambda name: "C:/fake/codex.exe", runner=recorder, allow_paid_fallback=True)

    response = analyzer.generate_change_set(_request())

    assert response.status == ProviderStatus.INVALID_RESPONSE
