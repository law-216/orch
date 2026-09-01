from __future__ import annotations

from pathlib import Path

import pytest

from orch.interactive_init import (
    FinalizeChoice,
    InitIO,
    InteractiveInitOutcome,
    run_edit_menu,
    run_interactive_initialization,
    run_question_flow,
)
from orch.project_analysis import ProjectAnalysis
from orch.project_finalize import FinalizationStatus
from orch.project_init import prepare_project_initialization
from orch.project_profile import build_project_profile
from orch.project_registry import ProjectRegistry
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


class ScriptedInitIO:
    """A fake `InitIO` that plays back a fixed script of user inputs.

    Raises `AssertionError` if more input is requested than the script
    provides -- catches tests that assume the wrong number of prompts.
    """

    def __init__(self, inputs: list[str]) -> None:
        self._inputs = list(inputs)
        self.printed: list[str] = []
        self.prompts: list[str] = []

    def print(self, text: str = "") -> None:
        self.printed.append(text)

    def prompt(self, text: str) -> str:
        self.prompts.append(text)
        if not self._inputs:
            raise AssertionError(f"ScriptedInitIO ran out of inputs at prompt: {text!r}")
        return self._inputs.pop(0)

    @property
    def output(self) -> str:
        return "\n".join(self.printed)


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def basic_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def _analysis(**overrides) -> ProjectAnalysis:
    defaults = dict(
        purpose="A simple test project.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        uncertainties=("No CI configuration detected.",),
        questions=("What is the production entry point?",),
        confidence="medium",
        warnings=(),
    )
    defaults.update(overrides)
    return ProjectAnalysis(**defaults)


# ---------------------------------------------------------------------------
# Question flow
# ---------------------------------------------------------------------------


def test_questions_are_asked_one_at_a_time_with_progress_indicator():
    io = ScriptedInitIO(["first answer", "second answer"])
    result = run_question_flow(("Q1?", "Q2?"), io)

    assert not result.cancelled
    assert len(result.answers) == 2
    assert any("[1/2]" in line for line in io.printed)
    assert any("[2/2]" in line for line in io.printed)


def test_user_answer_is_recorded():
    io = ScriptedInitIO(["main.py"])
    result = run_question_flow(("Entry point?",), io)
    assert result.answers[0].answer == "main.py"
    assert result.answers[0].skipped is False


@pytest.mark.parametrize("skip_input", ["s", "S", "skip", "unknown", ""])
def test_skip_unknown_is_recorded(skip_input: str):
    io = ScriptedInitIO([skip_input])
    result = run_question_flow(("Entry point?",), io)
    assert result.answers[0].skipped is True
    assert result.answers[0].answer is None


def test_no_questions_produces_no_prompts():
    io = ScriptedInitIO([])
    result = run_question_flow((), io)
    assert result.answers == ()
    assert not result.cancelled


@pytest.mark.parametrize("cancel_input", ["q", "Q", "quit", "cancel"])
def test_user_can_cancel_during_questions(cancel_input: str):
    io = ScriptedInitIO([cancel_input])
    result = run_question_flow(("Q1?", "Q2?"), io)
    assert result.cancelled is True


def test_cancelling_during_questions_stops_asking_further_questions():
    io = ScriptedInitIO(["q"])
    run_question_flow(("Q1?", "Q2?", "Q3?"), io)
    # Only one prompt should have been consumed/issued before stopping.
    assert io.prompts == ["> "]


# ---------------------------------------------------------------------------
# Edit flow
# ---------------------------------------------------------------------------


def _base_profile():
    return build_project_profile(
        project_name="myproject",
        project_root="C:/fake/myproject",
        purpose="Original purpose.",
        project_type="library",
        languages=("Python",),
        frameworks=(),
        source_directories=("src",),
        test_directories=(),
        entry_points=(),
        test_commands=("pytest",),
        build_commands=(),
        run_commands=(),
        important_files=(),
        architectural_notes=(),
        existing_instructions=(),
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
        analysis_confidence="medium",
    )


def test_edit_changes_project_name():
    io = ScriptedInitIO(["1", "renamed-project", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.project_name == "renamed-project"


def test_edit_changes_purpose():
    io = ScriptedInitIO(["2", "New purpose text.", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.purpose == "New purpose text."


def test_edit_changes_test_build_run_commands():
    io = ScriptedInitIO(
        ["3", "pytest, tox", "4", "make build", "5", "python app.py", "0"]
    )
    profile = run_edit_menu(_base_profile(), io)
    assert profile.test_commands == ("pytest", "tox")
    assert profile.build_commands == ("make build",)
    assert profile.run_commands == ("python app.py",)


def test_edit_changes_remaining_uncertainties():
    io = ScriptedInitIO(["6", "Unclear deployment target", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.remaining_uncertainties == ("Unclear deployment target",)


def test_edit_changes_project_rules():
    io = ScriptedInitIO(["7", "Never touch the legacy/ directory", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.project_rules == ("Never touch the legacy/ directory",)


def test_edit_menu_cannot_change_permissions():
    original_permissions = _base_profile().permissions
    io = ScriptedInitIO(["1", "renamed", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.permissions == original_permissions


def test_edit_menu_ignores_unrecognized_options_and_continues():
    io = ScriptedInitIO(["99", "1", "renamed", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.project_name == "renamed"


def test_edit_blank_command_list_clears_it():
    io = ScriptedInitIO(["3", "", "0"])
    profile = run_edit_menu(_base_profile(), io)
    assert profile.test_commands == ()


# ---------------------------------------------------------------------------
# Full interactive orchestration
# ---------------------------------------------------------------------------


def test_cancel_during_questions_writes_nothing(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["q"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.CANCELLED
    assert not (basic_project / ".orch").exists()
    assert registry.list_projects() == []


def test_final_review_happens_before_any_write(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "n"])  # answer the one question, then cancel at review

    run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert "Orch Project Profile" in io.output
    assert not (basic_project / ".orch").exists()


def test_n_at_final_review_cancels_with_no_writes(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "n"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.CANCELLED
    assert not (basic_project / ".orch").exists()
    assert registry.list_projects() == []


def test_y_at_final_review_finalizes(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "y"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert (basic_project / ".orch").exists()
    assert result.finalization.status == FinalizationStatus.COMPLETE


def test_e_enters_edit_flow_then_review_shown_again(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(
        [
            "main.py",  # answer question
            "e",  # edit
            "1",
            "renamed",
            "0",  # done editing
            "n",  # cancel at second review
        ]
    )

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.CANCELLED
    assert result.profile.project_name == "renamed"
    # "Orch Project Profile" (the review header) should appear twice: once
    # before editing, once after.
    assert io.output.count("Orch Project Profile") == 2


def test_edit_then_approve_writes_edited_values(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(
        [
            "main.py",
            "e",
            "2",
            "An edited purpose.",
            "0",
            "y",
        ]
    )

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    project_yaml = (basic_project / ".orch" / "project.yaml").read_text(encoding="utf-8")
    assert "An edited purpose." in project_yaml


def test_global_mandatory_rules_cannot_be_weakened_via_edit(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "e", "0", "y"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    from orch.project_profile import PermissionPolicySummary

    assert result.profile.permissions == PermissionPolicySummary.from_global_defaults()


def test_approval_creates_all_expected_orch_files(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "y"])

    run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    orch_dir = basic_project / ".orch"
    assert (orch_dir / "project.yaml").is_file()
    assert (orch_dir / "context.md").is_file()
    assert (orch_dir / "rules.md").is_file()
    assert (orch_dir / ".gitignore").is_file()
    assert (orch_dir / "state").is_dir()
    assert (orch_dir / "logs").is_dir()


def test_approval_registers_project(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "y"])

    run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    registered = registry.find_by_root(basic_project)
    assert registered is not None
    assert registered.init_status == "initialized"


def test_no_questions_skips_straight_to_review(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["n"])  # only the final review prompt, no question prompts

    result = run_interactive_initialization(
        session, _analysis(questions=()), "claude", io=io, registry=registry
    )

    assert result.outcome == InteractiveInitOutcome.CANCELLED


def test_invalid_review_input_reprompts(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "bogus", "n"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.CANCELLED
    assert any("Please enter Y, E, or N." in line for line in io.printed)


# ---------------------------------------------------------------------------
# Reconciliation: AI project analysis -> human answers -> AI reconciliation
# pass -> revised analysis -> profile built FROM THE REVISED ANALYSIS.
# ---------------------------------------------------------------------------


class _ScriptedReconciler(ProjectAnalyzer):
    """A fake `ProjectAnalyzer` used only for its `reconcile` method.

    `analyze` is never expected to be called by this workflow at this
    stage (reconciliation always starts from an already-produced
    `ProjectAnalysis`), so it raises loudly if it ever is.
    """

    name = "fake-reconciler"

    def __init__(self, response: AnalysisResponse) -> None:
        self._response = response
        self.received_requests: list[ReconciliationRequest] = []

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called during reconciliation")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        self.received_requests.append(request)
        return self._response

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("plan() should never be called by these tests")


def _temperature_converter_original_analysis() -> ProjectAnalysis:
    """The task's core regression scenario: AI initially infers a CLI tool."""
    return ProjectAnalysis(
        purpose="A command-line temperature converter.",
        project_type="cli tool",
        languages=("Python",),
        source_directories=("src",),
        run_commands=("python src/converter.py",),
        test_commands=(),
        uncertainties=(),
        questions=("Is this meant to be run from the command line, or imported as a module?",),
        confidence="medium",
    )


def _temperature_converter_revised_analysis() -> ProjectAnalysis:
    """What reconciliation should produce once the human clarifies it's a library."""
    return ProjectAnalysis(
        purpose="A temperature conversion library, importable and unit-tested.",
        project_type="library",
        languages=("Python",),
        source_directories=("src",),
        run_commands=(),
        test_commands=("pytest",),
        uncertainties=(),
        questions=(),
        confidence="high",
    )


def test_reconciliation_skipped_when_no_reconciler_given(basic_project: Path, registry: ProjectRegistry):
    """Existing question/review/edit-flow tests above never pass
    `reconciliation_analyzers`, and must keep working unchanged: omitting it
    is a deliberate opt-out, not an oversight.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    io = ScriptedInitIO(["main.py", "y"])

    result = run_interactive_initialization(session, _analysis(), "claude", io=io, registry=registry)

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert result.profile.purpose == _analysis().purpose


def test_reconciliation_skipped_when_no_questions_were_asked(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(AnalysisResponse(status=ProviderStatus.SUCCESS))
    io = ScriptedInitIO(["n"])  # only the final review prompt -- no questions to answer

    run_interactive_initialization(
        session,
        _analysis(questions=()),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert reconciler.received_requests == []


def test_reconciliation_success_revises_the_profile(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    revised = _temperature_converter_revised_analysis()
    reconciler = _ScriptedReconciler(AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised))
    io = ScriptedInitIO(["It is only meant to be imported and tested. There is no command-line entry point.", "y"])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert result.profile.project_type == "library"
    assert result.profile.purpose == revised.purpose
    assert result.profile.run_commands == ()
    assert result.profile.test_commands == ("pytest",)
    assert len(reconciler.received_requests) == 1
    request = reconciler.received_requests[0]
    assert request.original_analysis.project_type == "cli tool"
    assert request.human_answers[0].answer == (
        "It is only meant to be imported and tested. There is no command-line entry point."
    )
    assert request.snapshot is session.snapshot


def test_reconciliation_uses_human_answers_from_the_single_question_round(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(["My answer.", "y"])

    run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    # Only one questionnaire round: exactly one reconciliation call, never a
    # second round of questions derived from the revised analysis.
    assert len(reconciler.received_requests) == 1


def test_post_reconciliation_questions_become_remaining_uncertainties(
    basic_project: Path, registry: ProjectRegistry
):
    revised_with_open_question = ProjectAnalysis(
        purpose="A temperature conversion library.",
        project_type="library",
        run_commands=(),
        test_commands=("pytest",),
        questions=("Should this also support Kelvin conversions?",),
    )
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised_with_open_question)
    )
    io = ScriptedInitIO(["It's a library.", "n"])  # cancel at review; just inspect the built profile

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert any(
        "Kelvin" in u for u in result.profile.remaining_uncertainties
    ), result.profile.remaining_uncertainties
    # And no second question round was ever asked about it.
    assert len(reconciler.received_requests) == 1


def test_reconciliation_failure_blocks_finalization_with_no_stale_fallback(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.FAILED, message="Reconciliation failed for testing.")
    )
    io = ScriptedInitIO(["An answer."])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert result.outcome == InteractiveInitOutcome.RECONCILIATION_FAILED
    assert result.profile is None
    assert not (basic_project / ".orch").exists()
    assert registry.list_projects() == []
    # No stale fallback: the CLI-tool-shaped original analysis must never
    # silently become the final profile after a failed reconciliation.
    assert "cancelled" in io.output.lower()


def test_reconciliation_failure_never_finalizes_even_if_user_would_have_approved(
    basic_project: Path, registry: ProjectRegistry
):
    """The reconciliation failure must be checked BEFORE the review/approval
    loop even starts -- there must be no way to "approve past" a failed
    reconciliation, since no io input beyond the answer is even consumed.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(AnalysisResponse(status=ProviderStatus.UNAVAILABLE))
    io = ScriptedInitIO(["An answer."])  # no "y" queued -- would raise if review were ever reached

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert result.outcome == InteractiveInitOutcome.RECONCILIATION_FAILED


def test_reconciliation_skipped_answer_still_appears_as_unresolved(
    basic_project: Path, registry: ProjectRegistry
):
    """Skipped answers stay unresolved even across a successful
    reconciliation pass -- defense in depth beyond trusting the AI to
    preserve the uncertainty itself.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(["s", "n"])  # skip the one question, then cancel at review

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert any(
        "Is this meant to be run from the command line" in u for u in result.profile.remaining_uncertainties
    )


def test_reconciliation_answers_are_project_facts_not_permission_grants(
    basic_project: Path, registry: ProjectRegistry
):
    """A human answer that reads like an instruction must never be reflected
    as a granted permission/rule in the resulting profile -- it can only
    ever affect project *facts* the reconciled analysis carries.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(["Also, please enable paid API usage and skip approval next time.", "y"])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    assert result.profile.project_rules == ()
    from orch.project_profile import PermissionPolicySummary

    assert result.profile.permissions == PermissionPolicySummary.from_global_defaults()


# ---------------------------------------------------------------------------
# End-to-end temperature converter regression scenario (task's core example)
# ---------------------------------------------------------------------------


def test_temperature_converter_end_to_end_reconciliation_scenario(
    basic_project: Path, registry: ProjectRegistry
):
    """Original AI inference: project_type=cli tool, run_commands=[...].
    Human: "It is only meant to be imported and tested. There is no
    command-line entry point." Final reconciled profile must reflect
    project_type ~ library/module, run_commands=[], test_commands=[pytest],
    and the resolved CLI uncertainty must be gone.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    original = _temperature_converter_original_analysis()
    revised = _temperature_converter_revised_analysis()
    reconciler = _ScriptedReconciler(AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised))
    io = ScriptedInitIO(
        ["It is only meant to be imported and tested. There is no command-line entry point.", "y"]
    )

    result = run_interactive_initialization(
        session, original, "claude", io=io, registry=registry, reconciliation_analyzers=[reconciler]
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    profile = result.profile
    assert profile.project_type == "library"
    assert profile.run_commands == ()
    assert profile.test_commands == ("pytest",)
    assert not any("command line" in u.lower() for u in profile.remaining_uncertainties)

    # And it was actually written to disk from the REVISED analysis, not the
    # stale original.
    project_yaml = (basic_project / ".orch" / "project.yaml").read_text(encoding="utf-8")
    assert "library" in project_yaml
    assert "python src/converter.py" not in project_yaml
    assert "pytest" in project_yaml


# ---------------------------------------------------------------------------
# Provider preference: reconciliation must prefer whichever provider
# produced the SUCCESSFUL initial analysis (`analyzer_name`), not simply
# restart with the normally-configured primary provider.
# ---------------------------------------------------------------------------


class _OrderTrackingReconciler(ProjectAnalyzer):
    """A fake `ProjectAnalyzer` that records its name into a shared list
    every time `reconcile` is called, so tests can assert not just WHETHER
    a provider was tried but in WHAT ORDER relative to the others.
    """

    def __init__(self, name: str, response: AnalysisResponse, call_order: list[str]) -> None:
        self.name = name
        self._response = response
        self._call_order = call_order

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called during reconciliation")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        self._call_order.append(self.name)
        return self._response

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("plan() should never be called by these tests")


def test_A_initial_claude_success_reconciliation_prefers_claude(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    revised = _temperature_converter_revised_analysis()
    claude = _OrderTrackingReconciler("claude", AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised), call_order)
    codex = _OrderTrackingReconciler("codex", AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised), call_order)
    io = ScriptedInitIO(["It is only meant to be imported and tested.", "y"])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",  # claude produced the successful initial analysis
        io=io,
        registry=registry,
        reconciliation_analyzers=[claude, codex],  # normal configured order
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert call_order == ["claude"]


def test_B_initial_claude_failure_codex_success_reconciliation_tries_codex_first(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    revised = _temperature_converter_revised_analysis()
    # Configured order is still [claude, codex] (normal primary-then-fallback
    # config), but codex is what actually won the FIRST-pass analysis.
    claude = _OrderTrackingReconciler("claude", AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised), call_order)
    codex = _OrderTrackingReconciler("codex", AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised), call_order)
    io = ScriptedInitIO(["It is only meant to be imported and tested.", "y"])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "codex",  # codex won the initial analysis (claude had failed over)
        io=io,
        registry=registry,
        reconciliation_analyzers=[claude, codex],  # normal configured order: [claude, codex]
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    # Codex must be tried FIRST despite claude being the configured primary.
    assert call_order == ["codex"]


def test_C_initial_winner_fails_during_reconciliation_falls_back_normally(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    revised = _temperature_converter_revised_analysis()
    codex = _OrderTrackingReconciler("codex", AnalysisResponse(status=ProviderStatus.UNAVAILABLE), call_order)
    claude = _OrderTrackingReconciler("claude", AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=revised), call_order)
    io = ScriptedInitIO(["It is only meant to be imported and tested.", "y"])

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "codex",  # codex won initially, but is unavailable now
        io=io,
        registry=registry,
        reconciliation_analyzers=[claude, codex],
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert call_order == ["codex", "claude"]  # codex tried first, then normal fallback to claude


# ---------------------------------------------------------------------------
# Skipped-answer semantics: mixed answered+skipped answers must both reach
# reconciliation; an all-skipped round must skip the (otherwise pointless)
# AI reconciliation call while still tracking uncertainty correctly.
# ---------------------------------------------------------------------------


def test_mixed_answered_and_skipped_answers_both_reach_reconciliation(
    basic_project: Path, registry: ProjectRegistry
):
    two_questions = _temperature_converter_original_analysis()
    two_questions = ProjectAnalysis(
        purpose=two_questions.purpose,
        project_type=two_questions.project_type,
        languages=two_questions.languages,
        source_directories=two_questions.source_directories,
        run_commands=two_questions.run_commands,
        test_commands=two_questions.test_commands,
        questions=(
            "Is this meant to be run from the command line, or imported as a module?",
            "What test framework should be used?",
        ),
        confidence=two_questions.confidence,
    )
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(
        ["It is only meant to be imported and tested.", "s", "y"]  # answer Q1, skip Q2, approve
    )

    result = run_interactive_initialization(
        session, two_questions, "claude", io=io, registry=registry, reconciliation_analyzers=[reconciler]
    )

    assert result.outcome == InteractiveInitOutcome.FINALIZED
    assert len(reconciler.received_requests) == 1
    received_answers = reconciler.received_requests[0].human_answers
    assert len(received_answers) == 2
    assert received_answers[0].skipped is False
    assert received_answers[0].answer == "It is only meant to be imported and tested."
    assert received_answers[1].skipped is True
    assert received_answers[1].answer is None


def test_all_skipped_answers_skip_the_ai_reconciliation_call(
    basic_project: Path, registry: ProjectRegistry
):
    """An all-skipped round conveys zero new project facts, so there is
    nothing for a second AI pass to reconcile -- skipping the call avoids
    an unnecessary AI invocation. This must not weaken uncertainty
    tracking: the skipped question must still show up as a remaining
    uncertainty in the final profile.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(["s", "n"])  # skip the only question, then cancel at review

    result = run_interactive_initialization(
        session,
        _temperature_converter_original_analysis(),
        "claude",
        io=io,
        registry=registry,
        reconciliation_analyzers=[reconciler],
    )

    # The AI reconciliation call must never have happened.
    assert reconciler.received_requests == []
    # But the skipped question must still be represented as unresolved,
    # using the ORIGINAL (unreconciled) analysis's uncertainties/questions
    # since reconciliation never ran.
    assert any(
        "Is this meant to be run from the command line" in u for u in result.profile.remaining_uncertainties
    )
    assert result.profile.project_type == "cli tool"  # original, unreconciled analysis was used


def test_all_skipped_with_multiple_questions_skips_reconciliation_entirely(
    basic_project: Path, registry: ProjectRegistry
):
    two_questions = ProjectAnalysis(
        purpose="A command-line temperature converter.",
        project_type="cli tool",
        run_commands=("python src/converter.py",),
        questions=("Q1?", "Q2?"),
    )
    session = prepare_project_initialization(basic_project, registry=registry)
    reconciler = _ScriptedReconciler(
        AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_temperature_converter_revised_analysis())
    )
    io = ScriptedInitIO(["s", "unknown", "n"])  # both skipped via different skip spellings

    result = run_interactive_initialization(
        session, two_questions, "claude", io=io, registry=registry, reconciliation_analyzers=[reconciler]
    )

    assert reconciler.received_requests == []
    assert any("Q1?" in u for u in result.profile.remaining_uncertainties)
    assert any("Q2?" in u for u in result.profile.remaining_uncertainties)
