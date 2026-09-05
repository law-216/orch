"""A deterministic, zero-network `ProjectAnalyzer` double for live-provider-free GUI smoke testing.

This is NOT a general-purpose fake for automated tests (those already use
lightweight local doubles injected directly, e.g.
`tests.test_project_init._FakeAnalyzer`). It exists solely so the manual GUI
project-creation smoke test (see this milestone's smoke-test requirement)
can walk through initialization analysis without ever calling a real AI
provider.

`ScriptedAnalyzer` is deliberately NEVER added to `orch.providers.PROVIDERS`/
`KNOWN_PROVIDER_NAMES` -- it cannot be selected via `config/global.yaml`'s
`providers.default_analyzer`/`fallback_analyzers`, `orch.providers.create_analyzer`,
or any Settings UI. The only way to use it is for a caller to construct it
directly and pass it explicitly as an `analyzers=[...]` override (see
`orch.project_init_session_service`'s `ORCH_FORCE_SCRIPTED_ANALYZER`
environment-variable gate), so it can never be reached by accident through
ordinary configuration.
"""

from __future__ import annotations

import dataclasses

from orch.project_analysis import ProjectAnalysis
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

_SCRIPTED_ANALYSIS = ProjectAnalysis(
    purpose="A small command-line tool.",
    project_type="cli",
    languages=("Python",),
    frameworks=(),
    source_directories=(),
    test_directories=(),
    entry_points=(),
    test_commands=("pytest",),
    build_commands=(),
    run_commands=("python main.py",),
    important_files=(),
    architectural_notes=(),
    existing_instructions=(),
    uncertainties=(),
    questions=(
        "What units should be supported for conversion (e.g. Celsius, Fahrenheit, Kelvin)?",
        "Should the tool run interactively, or accept a single value via command-line arguments?",
    ),
    confidence="high",
    warnings=(),
)


class ScriptedAnalyzer(ProjectAnalyzer):
    """Deterministic `ProjectAnalyzer` for a zero-live-call manual GUI smoke test."""

    name = "scripted"

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        return AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name=self.name, analysis=_SCRIPTED_ANALYSIS)

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        # There is only ever one questionnaire round (see
        # `orch.interactive_init`); reconciliation resolves every question
        # rather than asking anything further.
        reconciled = dataclasses.replace(request.original_analysis, questions=())
        return AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name=self.name, analysis=reconciled)

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise NotImplementedError("ScriptedAnalyzer is analysis-only; it never produces a task plan.")
