from __future__ import annotations

from pathlib import Path

import pytest

from orch.project_analysis import ProjectAnalysis
from orch.project_snapshot import ProjectSnapshot, build_project_snapshot
from orch.providers import KNOWN_PROVIDER_NAMES, PROVIDERS
from orch.providers.base import AnalysisRequest, ProviderStatus, ReconciliationRequest
from orch.providers.scripted import ScriptedAnalyzer


@pytest.fixture
def snapshot(tmp_path: Path) -> ProjectSnapshot:
    return build_project_snapshot(tmp_path)


def test_scripted_analyzer_never_registered_as_a_selectable_provider():
    assert "scripted" not in PROVIDERS
    assert "scripted" not in KNOWN_PROVIDER_NAMES


def test_analyze_returns_deterministic_success_response(snapshot: ProjectSnapshot):
    analyzer = ScriptedAnalyzer()
    request = AnalysisRequest(snapshot=snapshot)

    first = analyzer.analyze(request)
    second = analyzer.analyze(request)

    assert first.status == ProviderStatus.SUCCESS
    assert first.provider_name == "scripted"
    assert isinstance(first.analysis, ProjectAnalysis)
    assert first.analysis.questions
    assert first.analysis == second.analysis


def test_reconcile_resolves_all_questions(snapshot: ProjectSnapshot):
    analyzer = ScriptedAnalyzer()
    original = analyzer.analyze(AnalysisRequest(snapshot=snapshot)).analysis
    request = ReconciliationRequest(original_analysis=original, human_answers=(), snapshot=snapshot)

    response = analyzer.reconcile(request)

    assert response.status == ProviderStatus.SUCCESS
    assert response.analysis.questions == ()
    assert response.analysis.purpose == original.purpose


def test_check_availability_is_always_available():
    assert ScriptedAnalyzer().check_availability().available is True
