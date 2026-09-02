"""Tests for evidence-based command proposal guidance.

Orch never runs the real analyzer in tests (no real Claude/Codex calls).
These tests verify two things deterministically, without any provider:

1. The trusted prompt text itself -- built by `orch.providers.prompt` --
   actually contains the evidence-discipline rules for "test_commands",
   "build_commands", and "run_commands", in both the first-pass analysis
   prompt and the reconciliation prompt, sourced from one shared constant
   so the two passes cannot drift apart.
2. The `ProjectAnalysis` schema/orchestration layer around it does not
   itself force or preserve unsupported commands -- e.g. reconciliation
   passes a provider's revised (possibly emptied) command lists through
   unmodified rather than re-merging them with the original analysis.

This does not (and cannot, without a real model) verify that the model
will actually follow the guidance -- only that the guidance is present,
shared, and that nothing in the orchestration code works against it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from orch.project_analysis import ProjectAnalysis, parse_project_analysis
from orch.project_profile import HumanAnswer
from orch.project_snapshot import build_project_snapshot
from orch.providers.base import AnalysisRequest, ProviderStatus, ReconciliationRequest
from orch.providers.claude import ClaudeCodeAnalyzer
from orch.providers.prompt import (
    COMMAND_EVIDENCE_RULES,
    build_analysis_prompt,
    build_reconciliation_prompt,
)


@pytest.fixture
def temperature_converter_project(tmp_path: Path) -> Path:
    root = tmp_path / "temperature-converter"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "README.md").write_text(
        "# Temperature Converter\n\n"
        "A small Python module for converting between Fahrenheit and Celsius.\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        "[project]\n"
        'name = "temperature-converter"\n'
        'version = "0.1.0"\n'
        'requires-python = ">=3.13"\n'
        "\n"
        "[tool.pytest.ini_options]\n"
        'testpaths = ["tests"]\n',
        encoding="utf-8",
    )
    (root / "src" / "converter.py").write_text(
        "def fahrenheit_to_celsius(fahrenheit: float) -> float:\n"
        "    return (fahrenheit - 32) * 5 / 9\n"
        "\n"
        "def celsius_to_fahrenheit(celsius: float) -> float:\n"
        "    return celsius * 9 / 5 + 32\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_converter.py").write_text(
        "from src.converter import fahrenheit_to_celsius\n"
        "\n"
        "def test_freezing_point():\n"
        "    assert fahrenheit_to_celsius(32) == 0\n",
        encoding="utf-8",
    )
    return root


def _original_analysis(**overrides: object) -> ProjectAnalysis:
    defaults: dict[str, object] = dict(
        purpose="A temperature conversion project.",
        project_type="cli tool",
        languages=("Python",),
        build_commands=("pip install .",),
        test_commands=(),
        run_commands=("python src/converter.py",),
        uncertainties=(
            "No packaging/build backend is declared in pyproject.toml, so the "
            "exact build/install behavior is unconfirmed.",
        ),
    )
    defaults.update(overrides)
    return ProjectAnalysis(**defaults)


def _answers(*pairs: tuple[str, str | None]) -> tuple[HumanAnswer, ...]:
    return tuple(HumanAnswer(question=q, answer=a, skipped=(a is None), answered_at="t") for q, a in pairs)


def _outer_json(*, result: object, session_id: str | None = "sess-1") -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": result,
            "session_id": session_id,
            "cost_usd": 0.0,
        }
    )


class _RecordingRunner:
    def __init__(self, completed: subprocess.CompletedProcess[str]) -> None:
        self.completed = completed
        self.calls: list[dict[str, object]] = []

    def __call__(self, command, **kwargs):
        self.calls.append({"command": command, **kwargs})
        return self.completed


def _always_safe_auth_checker(**kwargs) -> tuple[bool, str, dict[str, object]]:
    """See `tests/test_provider_claude.py`'s identical helper -- this test
    file's `runner` fake is single-response, so `ClaudeCodeAnalyzer`'s
    always-on subscription-auth preflight (see that class's "AUTH_CHECKER")
    needs a deterministic fake here too, not the real `claude auth status`
    checker.
    """
    return True, "", {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}


def _make_analyzer(completed: subprocess.CompletedProcess[str]) -> ClaudeCodeAnalyzer:
    return ClaudeCodeAnalyzer(
        which=lambda name: "C:/fake/claude.exe",
        runner=_RecordingRunner(completed),
        auth_checker=_always_safe_auth_checker,
        subscription_only=True,
    )


# ---------------------------------------------------------------------------
# 1-3, 6-9: the shared rules text itself
# ---------------------------------------------------------------------------


class TestCommandEvidenceRulesText:
    def test_rules_require_meaningful_evidence(self):
        assert "meaningful evidence" in COMMAND_EVIDENCE_RULES
        assert "convention alone is never sufficient evidence" in COMMAND_EVIDENCE_RULES

    def test_rules_permit_empty_command_lists(self):
        assert "no build command" in COMMAND_EVIDENCE_RULES
        assert "no run command" in COMMAND_EVIDENCE_RULES
        assert "build_commands: []" in COMMAND_EVIDENCE_RULES
        assert "correct, confident answer" in COMMAND_EVIDENCE_RULES
        assert "failure to find something" in COMMAND_EVIDENCE_RULES

    def test_rules_distinguish_install_from_build(self):
        assert "Installing dependencies is not the same as building" in COMMAND_EVIDENCE_RULES

    def test_rules_do_not_propose_run_from_source_existence_alone(self):
        assert "Do not propose a run command merely because a source file exists" in COMMAND_EVIDENCE_RULES

    def test_rules_accept_test_framework_config_as_sufficient_evidence(self):
        assert "test-framework configuration" in COMMAND_EVIDENCE_RULES
        assert "sufficient by itself to propose the corresponding test command" in COMMAND_EVIDENCE_RULES

    def test_rules_accept_package_manager_scripts_as_evidence(self):
        assert "package-manager\n  scripts" in COMMAND_EVIDENCE_RULES or "package-manager scripts" in COMMAND_EVIDENCE_RULES.replace(
            "\n  ", " "
        )

    def test_rules_accept_human_clarification_as_evidence(self):
        assert "direct human clarification" in COMMAND_EVIDENCE_RULES

    def test_rules_forbid_internal_contradiction(self):
        assert "internally consistent" in COMMAND_EVIDENCE_RULES
        assert "speculative command as actionable" in COMMAND_EVIDENCE_RULES


# ---------------------------------------------------------------------------
# 1-2: both prompts actually include the shared rules (no drift)
# ---------------------------------------------------------------------------


class TestPromptsIncludeSharedRules:
    def test_analysis_prompt_includes_command_evidence_rules(self, temperature_converter_project):
        snapshot = build_project_snapshot(temperature_converter_project)
        prompt = build_analysis_prompt(snapshot)
        assert COMMAND_EVIDENCE_RULES in prompt

    def test_reconciliation_prompt_includes_command_evidence_rules(self, temperature_converter_project):
        snapshot = build_project_snapshot(temperature_converter_project)
        prompt = build_reconciliation_prompt(_original_analysis(), _answers(("Q?", "A")), snapshot)
        assert COMMAND_EVIDENCE_RULES in prompt

    def test_reconciliation_prompt_instructs_fresh_reevaluation_not_preservation(
        self, temperature_converter_project
    ):
        snapshot = build_project_snapshot(temperature_converter_project)
        prompt = build_reconciliation_prompt(_original_analysis(), _answers(("Q?", "A")), snapshot)
        assert "Reapply the COMMAND EVIDENCE RULES" in prompt
        assert "not because it was proposed before" in prompt or "merely because it was proposed before" in prompt

    def test_reconciliation_prompt_says_human_answers_can_supply_command_evidence(
        self, temperature_converter_project
    ):
        snapshot = build_project_snapshot(temperature_converter_project)
        prompt = build_reconciliation_prompt(_original_analysis(), _answers(("Q?", "A")), snapshot)
        assert "supply new command evidence" in prompt


# ---------------------------------------------------------------------------
# 4-5: reconciliation does not re-inject/preserve unsupported commands
# ---------------------------------------------------------------------------


class TestReconciliationDoesNotForcePreservation:
    def test_revised_empty_build_commands_pass_through_unmodified(self, temperature_converter_project):
        # The mocked provider "decides" (per the evidence rules it was given)
        # that no build command is supported and returns []. Orch's own
        # orchestration code must not re-merge/restore the original
        # analysis's "pip install ." on top of that decision.
        revised = {
            "purpose": "A temperature conversion library.",
            "project_type": "library",
            "languages": ["Python"],
            "frameworks": [],
            "source_directories": ["src"],
            "test_directories": ["tests"],
            "entry_points": [],
            "test_commands": ["pytest"],
            "build_commands": [],
            "run_commands": [],
            "important_files": ["README.md", "pyproject.toml"],
            "architectural_notes": [],
            "existing_instructions": [],
            "uncertainties": [],
            "questions": [],
            "confidence": "high",
            "warnings": [],
        }
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=_outer_json(result=json.dumps(revised)), stderr=""
        )
        analyzer = _make_analyzer(completed)
        snapshot = build_project_snapshot(temperature_converter_project)
        request = ReconciliationRequest(
            original_analysis=_original_analysis(),
            human_answers=_answers(
                ("Is this a CLI?", "It is only meant to be imported and tested; no console-script entry point.")
            ),
            snapshot=snapshot,
        )
        response = analyzer.reconcile(request)

        assert response.status == ProviderStatus.SUCCESS
        assert response.analysis is not None
        assert response.analysis.build_commands == ()
        assert response.analysis.run_commands == ()
        assert response.analysis.test_commands == ("pytest",)

    def test_revised_dropped_run_command_is_not_restored_from_original(self, temperature_converter_project):
        revised = {
            "purpose": "A temperature conversion library.",
            "project_type": "library",
            "languages": ["Python"],
            "frameworks": [],
            "source_directories": ["src"],
            "test_directories": ["tests"],
            "entry_points": [],
            "test_commands": ["pytest"],
            "build_commands": [],
            "run_commands": [],
            "important_files": [],
            "architectural_notes": [],
            "existing_instructions": [],
            "uncertainties": [],
            "questions": [],
            "confidence": "high",
            "warnings": [],
        }
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=_outer_json(result=json.dumps(revised)), stderr=""
        )
        analyzer = _make_analyzer(completed)
        snapshot = build_project_snapshot(temperature_converter_project)
        original = _original_analysis(run_commands=("python src/converter.py",))
        request = ReconciliationRequest(
            original_analysis=original,
            human_answers=_answers(("Is this run directly?", "No, it is only imported.")),
            snapshot=snapshot,
        )
        response = analyzer.reconcile(request)

        assert response.status == ProviderStatus.SUCCESS
        assert response.analysis is not None
        # The original's "python src/converter.py" must not reappear just
        # because it was present before reconciliation.
        assert "python src/converter.py" not in response.analysis.run_commands
        assert response.analysis.run_commands == ()


# ---------------------------------------------------------------------------
# 9: schema itself does not force non-empty command lists / contradictions
# ---------------------------------------------------------------------------


class TestSchemaAllowsEmptyEvidenceBasedCommands:
    def test_parse_accepts_all_empty_command_lists(self):
        payload = {
            "purpose": "A tiny importable module.",
            "project_type": "library",
            "languages": ["Python"],
            "source_directories": ["src"],
            "test_directories": ["tests"],
            "test_commands": [],
            "build_commands": [],
            "run_commands": [],
            "questions": [],
            "uncertainties": [],
        }
        analysis = parse_project_analysis(payload)
        assert analysis.test_commands == ()
        assert analysis.build_commands == ()
        assert analysis.run_commands == ()

    def test_temperature_converter_expected_shape_is_representable(self):
        # Section 9 of the milestone: the ideal analysis for the fixed
        # snapshot is conceptually test=[pytest], build=[], run=[].
        payload = {
            "purpose": "A tiny importable temperature conversion module.",
            "project_type": "library",
            "languages": ["Python"],
            "source_directories": ["src"],
            "test_directories": ["tests"],
            "test_commands": ["pytest"],
            "build_commands": [],
            "run_commands": [],
            "questions": [],
            "uncertainties": [],
        }
        analysis = parse_project_analysis(payload)
        assert analysis.test_commands == ("pytest",)
        assert analysis.build_commands == ()
        assert analysis.run_commands == ()
