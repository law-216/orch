from pathlib import Path

import pytest

from orch.errors import (
    ProjectAlreadyInitializedError,
    ProjectPathNotADirectoryError,
    ProjectPathNotFoundError,
)
from orch.project_init import (
    InitStage,
    ProjectInitSession,
    RegistryStatus,
    prepare_project_initialization,
    reorder_analyzers_preferring,
    run_project_analysis,
    run_reconciliation_with_fallback,
)
from orch.project_profile import HumanAnswer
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


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def basic_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "README.md").write_text("# My Project\n", encoding="utf-8")
    return root


def _snapshot_files(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_existing_directory_can_be_prepared(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    assert isinstance(session, ProjectInitSession)
    assert session.identity.root == basic_project.resolve()
    assert session.stage == InitStage.LOCAL_PREPARATION_COMPLETE


def test_missing_path_fails_cleanly(tmp_path: Path, registry: ProjectRegistry):
    with pytest.raises(ProjectPathNotFoundError):
        prepare_project_initialization(tmp_path / "does-not-exist", registry=registry)


def test_file_instead_of_directory_fails_cleanly(tmp_path: Path, registry: ProjectRegistry):
    file_path = tmp_path / "not_a_dir.txt"
    file_path.write_text("content", encoding="utf-8")
    with pytest.raises(ProjectPathNotADirectoryError):
        prepare_project_initialization(file_path, registry=registry)


def test_current_directory_used_when_no_path_given(basic_project: Path, registry: ProjectRegistry, monkeypatch):
    monkeypatch.chdir(basic_project)
    session = prepare_project_initialization(Path("."), registry=registry)
    assert session.identity.root == basic_project.resolve()


def test_existing_orch_dir_causes_refusal(basic_project: Path, registry: ProjectRegistry):
    (basic_project / ".orch").mkdir()
    with pytest.raises(ProjectAlreadyInitializedError):
        prepare_project_initialization(basic_project, registry=registry)


def test_preparing_initialization_does_not_create_orch_dir(basic_project: Path, registry: ProjectRegistry):
    prepare_project_initialization(basic_project, registry=registry)
    assert not (basic_project / ".orch").exists()


def test_preparing_initialization_does_not_modify_target(basic_project: Path, registry: ProjectRegistry):
    before = _snapshot_files(basic_project)
    before_mtimes = {
        str(p.relative_to(basic_project)): p.stat().st_mtime
        for p in basic_project.rglob("*")
        if p.is_file()
    }

    prepare_project_initialization(basic_project, registry=registry)

    after = _snapshot_files(basic_project)
    assert before == after
    for p in basic_project.rglob("*"):
        if p.is_file():
            rel = str(p.relative_to(basic_project))
            assert p.stat().st_mtime == before_mtimes[rel]


def test_snapshot_included_in_session(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    assert session.snapshot.project_root == str(basic_project.resolve())
    assert "README.md" in session.snapshot.documentation_files


def test_git_is_optional(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    assert session.git_detected is False
    assert session.snapshot.git_info.is_git_repo is False


def test_preparing_initialization_does_not_register_project(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    assert session.registry_status == RegistryStatus.NOT_REGISTERED
    assert registry.list_projects() == []


def test_registry_status_reflects_existing_registration(basic_project: Path, registry: ProjectRegistry):
    registry.add_project(basic_project)
    session = prepare_project_initialization(basic_project, registry=registry)
    assert session.registry_status == RegistryStatus.ALREADY_REGISTERED


def test_proposed_name_defaults_to_folder_name(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    assert session.proposed_name == "myproject"


class _FakeAnalyzer(ProjectAnalyzer):
    """A test double that never touches a subprocess or the filesystem."""

    name = "fake"

    def __init__(self, response: AnalysisResponse) -> None:
        self._response = response
        self.received_requests: list[AnalysisRequest] = []
        self.received_reconciliation_requests: list[ReconciliationRequest] = []

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        self.received_requests.append(request)
        return self._response

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        self.received_reconciliation_requests.append(request)
        return self._response

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("plan() should never be called by these tests")


def test_run_project_analysis_uses_session_snapshot(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    response = AnalysisResponse(status=ProviderStatus.UNAVAILABLE, provider_name="fake")
    analyzer = _FakeAnalyzer(response)

    result = run_project_analysis(session, analyzer=analyzer)

    assert result is response
    assert len(analyzer.received_requests) == 1
    assert analyzer.received_requests[0].snapshot is session.snapshot


def test_run_project_analysis_does_not_create_orch_dir(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE))

    run_project_analysis(session, analyzer=analyzer)

    assert not (basic_project / ".orch").exists()


def test_run_project_analysis_does_not_register_project(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE))

    run_project_analysis(session, analyzer=analyzer)

    assert registry.list_projects() == []


def test_run_project_analysis_does_not_modify_target(basic_project: Path, registry: ProjectRegistry):
    session = prepare_project_initialization(basic_project, registry=registry)
    before = _snapshot_files(basic_project)

    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE))
    run_project_analysis(session, analyzer=analyzer)

    after = _snapshot_files(basic_project)
    assert before == after


# ---------------------------------------------------------------------------
# run_reconciliation_with_fallback: mirrors run_project_analysis_with_fallback
# but for the second-pass ReconciliationRequest, reusing the same
# AnalyzerRouter selection/failover policy rather than a separate copy.
# ---------------------------------------------------------------------------


def _original_analysis():
    from orch.project_analysis import ProjectAnalysis

    return ProjectAnalysis(
        purpose="A command-line temperature converter.",
        project_type="cli tool",
        languages=("Python",),
        run_commands=("python src/converter.py",),
        questions=("Is this meant to be run from the command line?",),
    )


def _one_answer() -> tuple[HumanAnswer, ...]:
    return (
        HumanAnswer(
            question="Is this a CLI?",
            answer="It is only meant to be imported and tested.",
            skipped=False,
            answered_at="t",
        ),
    )


def test_run_reconciliation_with_fallback_uses_session_snapshot(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    revised = AnalysisResponse(
        status=ProviderStatus.SUCCESS,
        provider_name="fake",
        analysis=_original_analysis(),
    )
    analyzer = _FakeAnalyzer(revised)

    result = run_reconciliation_with_fallback(
        session, _original_analysis(), _one_answer(), analyzers=[analyzer]
    )

    assert result.success is True
    assert len(analyzer.received_reconciliation_requests) == 1
    assert analyzer.received_reconciliation_requests[0].snapshot is session.snapshot
    assert analyzer.received_reconciliation_requests[0].human_answers == _one_answer()


def test_run_reconciliation_with_fallback_falls_back_across_chain(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    failing = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE, provider_name="claude"))
    failing.name = "claude"
    succeeding = _FakeAnalyzer(
        AnalysisResponse(status=ProviderStatus.SUCCESS, provider_name="codex", analysis=_original_analysis())
    )
    succeeding.name = "codex"

    result = run_reconciliation_with_fallback(
        session, _original_analysis(), _one_answer(), analyzers=[failing, succeeding]
    )

    assert result.success is True
    assert result.provider_name == "codex"


def test_run_reconciliation_with_fallback_does_not_create_orch_dir_or_register(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.UNAVAILABLE))

    run_reconciliation_with_fallback(session, _original_analysis(), _one_answer(), analyzers=[analyzer])

    assert not (basic_project / ".orch").exists()
    assert registry.list_projects() == []


def test_run_reconciliation_with_fallback_never_falls_back_to_stale_analysis_on_failure(
    basic_project: Path, registry: ProjectRegistry
):
    session = prepare_project_initialization(basic_project, registry=registry)
    analyzer = _FakeAnalyzer(AnalysisResponse(status=ProviderStatus.FAILED))

    result = run_reconciliation_with_fallback(
        session, _original_analysis(), _one_answer(), analyzers=[analyzer]
    )

    assert result.success is False
    assert result.analysis is None  # never silently reuses the original analysis


# ---------------------------------------------------------------------------
# reorder_analyzers_preferring: generic, name-based reordering used to make
# reconciliation prefer whichever provider won the initial analysis.
# ---------------------------------------------------------------------------


class _NamedAnalyzer(ProjectAnalyzer):
    """Minimal `ProjectAnalyzer` stand-in that only exists to carry a name.

    Deliberately uses names that are neither "claude" nor "codex" for the
    genericity tests -- `reorder_analyzers_preferring` must not special-case
    any specific provider identity.
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("not exercised by these tests")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        raise AssertionError("not exercised by these tests")

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("not exercised by these tests")


def test_reorder_analyzers_preferring_moves_named_provider_to_front():
    a, b, c = _NamedAnalyzer("provider-a"), _NamedAnalyzer("provider-b"), _NamedAnalyzer("provider-c")
    reordered = reorder_analyzers_preferring([a, b, c], "provider-c")
    assert [x.name for x in reordered] == ["provider-c", "provider-a", "provider-b"]


def test_reorder_analyzers_preferring_preserves_relative_order_of_the_rest():
    a, b, c, d = (
        _NamedAnalyzer("w"),
        _NamedAnalyzer("x"),
        _NamedAnalyzer("y"),
        _NamedAnalyzer("z"),
    )
    reordered = reorder_analyzers_preferring([a, b, c, d], "y")
    assert [x.name for x in reordered] == ["y", "w", "x", "z"]


def test_reorder_analyzers_preferring_is_noop_when_preferred_not_present():
    a, b = _NamedAnalyzer("provider-a"), _NamedAnalyzer("provider-b")
    reordered = reorder_analyzers_preferring([a, b], "provider-nonexistent")
    assert [x.name for x in reordered] == ["provider-a", "provider-b"]


def test_reorder_analyzers_preferring_is_noop_when_preferred_is_none_or_empty():
    a, b = _NamedAnalyzer("provider-a"), _NamedAnalyzer("provider-b")
    assert [x.name for x in reorder_analyzers_preferring([a, b], None)] == ["provider-a", "provider-b"]
    assert [x.name for x in reorder_analyzers_preferring([a, b], "")] == ["provider-a", "provider-b"]


def test_reorder_analyzers_preferring_already_first_is_unchanged():
    a, b = _NamedAnalyzer("provider-a"), _NamedAnalyzer("provider-b")
    reordered = reorder_analyzers_preferring([a, b], "provider-a")
    assert [x.name for x in reordered] == ["provider-a", "provider-b"]


# ---------------------------------------------------------------------------
# run_reconciliation_with_fallback(preferred_provider_name=...): the initial
# winning provider is tried FIRST for reconciliation, ahead of the normal
# configured primary, with normal fallback/retry if it fails.
# ---------------------------------------------------------------------------


class _ScriptedReconcileAnalyzer(ProjectAnalyzer):
    """Like `_FakeAnalyzer`, but scripted with one response per call and a
    shared call-order list, for tests that need to observe WHICH provider
    the router tried first after reordering.
    """

    def __init__(self, name: str, responses: list[AnalysisResponse], call_order: list[str]) -> None:
        self.name = name
        self._responses = list(responses)
        self._call_order = call_order
        self.call_count = 0

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        raise AssertionError("analyze() should never be called during reconciliation")

    def reconcile(self, request: ReconciliationRequest) -> AnalysisResponse:
        self.call_count += 1
        self._call_order.append(self.name)
        if not self._responses:
            raise AssertionError(f"{self.name} called more times than scripted")
        return self._responses.pop(0)

    def plan(self, request: PlanRequest) -> PlanResponse:
        raise AssertionError("plan() should never be called by these tests")


def test_reconciliation_prefers_the_fallback_winner_first_not_the_configured_primary(
    basic_project: Path, registry: ProjectRegistry
):
    """Task's core example: configured = [claude, codex], initial winner =
    codex (claude failed during first-pass analysis) => reconciliation
    order must be [codex, claude], not the normally-configured [claude,
    codex].
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    claude = _ScriptedReconcileAnalyzer(
        "claude", [AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis())], call_order
    )
    codex = _ScriptedReconcileAnalyzer(
        "codex", [AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis())], call_order
    )

    result = run_reconciliation_with_fallback(
        session,
        _original_analysis(),
        _one_answer(),
        analyzers=[claude, codex],  # normal configured order
        preferred_provider_name="codex",  # codex won the initial analysis
    )

    assert result.success is True
    assert result.provider_name == "codex"
    assert call_order == ["codex"]  # codex tried first; claude never called
    assert claude.call_count == 0


def test_reconciliation_falls_back_when_preferred_winner_fails_during_reconciliation(
    basic_project: Path, registry: ProjectRegistry
):
    """If the initial winner is no longer available/fails during
    reconciliation, normal fallback to the remaining configured provider(s)
    applies -- exactly like any other failure.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    claude = _ScriptedReconcileAnalyzer(
        "claude", [AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis())], call_order
    )
    codex = _ScriptedReconcileAnalyzer("codex", [AnalysisResponse(status=ProviderStatus.UNAVAILABLE)], call_order)

    result = run_reconciliation_with_fallback(
        session,
        _original_analysis(),
        _one_answer(),
        analyzers=[claude, codex],
        preferred_provider_name="codex",
    )

    assert result.success is True
    assert result.provider_name == "claude"
    assert call_order == ["codex", "claude"]


def test_reconciliation_retry_policy_still_applies_after_reordering(
    basic_project: Path, registry: ProjectRegistry
):
    """Preferring the initial winner must not disturb the existing
    INVALID_RESPONSE retry-once-before-fallback rule.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    claude = _ScriptedReconcileAnalyzer("claude", [], call_order)
    codex = _ScriptedReconcileAnalyzer(
        "codex",
        [
            AnalysisResponse(status=ProviderStatus.INVALID_RESPONSE),
            AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis()),
        ],
        call_order,
    )

    result = run_reconciliation_with_fallback(
        session,
        _original_analysis(),
        _one_answer(),
        analyzers=[claude, codex],
        preferred_provider_name="codex",
    )

    assert result.success is True
    assert result.provider_name == "codex"
    assert codex.call_count == 2  # 1 original + 1 retry, both on the preferred provider
    assert claude.call_count == 0  # never fell through -- the retry succeeded


def test_reconciliation_preferred_provider_not_in_chain_falls_through_unchanged(
    basic_project: Path, registry: ProjectRegistry
):
    """A preferred name that isn't in the configured chain at all (e.g. a
    provider that has since been removed from config) must not error --
    normal configured order is used unchanged.
    """
    session = prepare_project_initialization(basic_project, registry=registry)
    call_order: list[str] = []
    claude = _ScriptedReconcileAnalyzer(
        "claude", [AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis())], call_order
    )

    result = run_reconciliation_with_fallback(
        session,
        _original_analysis(),
        _one_answer(),
        analyzers=[claude],
        preferred_provider_name="some-removed-provider",
    )

    assert result.success is True
    assert call_order == ["claude"]


# ---------------------------------------------------------------------------
# Billing safety must survive reordering: moving Codex to the front of the
# reconciliation chain must not weaken or bypass its subscription/billing
# preflight -- the real CodexAnalyzer is used here (with a fake subprocess
# runner), not a test double, so this exercises the actual gate.
# ---------------------------------------------------------------------------


def test_billing_safety_preserved_when_codex_is_reordered_to_the_front(
    basic_project: Path, registry: ProjectRegistry
):
    import json
    import subprocess

    from orch.providers.codex import CodexAnalyzer

    class _DoctorOnlyRunner:
        """A fake subprocess runner for a real `CodexAnalyzer` that answers
        the `doctor` preflight with a fully "safe" (chatgpt auth, no stored
        API key, openai provider) report, and asserts `exec` is never
        reached -- exactly what must happen when billing source cannot be
        confirmed under the strict (`allow_paid_fallback=False`) default.
        """

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def __call__(self, command, **kwargs):
            self.calls.append(command)
            assert command[1] == "doctor", "exec must never be invoked when billing is uncertain"
            doctor_report = {
                "checks": {
                    "auth.credentials": {
                        "details": {"stored auth mode": "chatgpt", "stored API key": "false"}
                    },
                    "config.load": {"details": {"model provider": "openai"}},
                }
            }
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=json.dumps(doctor_report), stderr=""
            )

    session = prepare_project_initialization(basic_project, registry=registry)
    doctor_runner = _DoctorOnlyRunner()
    real_codex = CodexAnalyzer(
        which=lambda name: "C:/fake/codex.exe",
        runner=doctor_runner,
        subscription_only=True,
        allow_paid_fallback=False,  # Orch's real, strict default
    )
    call_order: list[str] = []
    fake_claude = _ScriptedReconcileAnalyzer(
        "claude", [AnalysisResponse(status=ProviderStatus.SUCCESS, analysis=_original_analysis())], call_order
    )

    # Normal configured order is [claude, codex], but codex "won" the
    # initial analysis, so it is preferred first for reconciliation.
    result = run_reconciliation_with_fallback(
        session,
        _original_analysis(),
        _one_answer(),
        analyzers=[fake_claude, real_codex],
        preferred_provider_name="codex",
    )

    # Codex was tried first (per the preference), refused due to
    # unconfirmed billing source, and never called `exec` -- then Claude
    # succeeded as the normal fallback.
    assert len(doctor_runner.calls) == 1
    assert doctor_runner.calls[0][1] == "doctor"
    assert result.success is True
    assert result.provider_name == "claude"
    codex_attempt = next(a for a in result.attempts if a.provider_name == "codex")
    assert codex_attempt.status == ProviderStatus.BILLING_UNCERTAIN


# ---------------------------------------------------------------------------
# Phase 4A M5 -- connection-aware build_provider_chain.
# ---------------------------------------------------------------------------


def test_build_provider_chain_default_config_unchanged():
    """The connection-aware path must produce the exact same classes as
    the pre-M5 name-based path for today's default/legacy-derived config.
    """
    from orch.project_init import build_provider_chain
    from orch.providers.claude import ClaudeCodeAnalyzer
    from orch.providers.codex import CodexAnalyzer

    chain = build_provider_chain()

    assert len(chain) == 2
    assert isinstance(chain[0], ClaudeCodeAnalyzer)
    assert isinstance(chain[1], CodexAnalyzer)


def test_build_provider_chain_preserves_actual_connection_id():
    """A connection's REAL `.id` (not a synthetic default) must reach the
    constructed `AnthropicApiAnalyzer` -- the core M5 correction.
    """
    from orch.config import OrchConfig, ProviderConnectionConfig, ProviderRoleAssignments, ProvidersConfig
    from orch.project_init import build_provider_chain
    from orch.providers.anthropic_api import AnthropicApiAnalyzer
    from orch.providers.domain import ProviderConnectionType, ProviderVendor

    config = OrchConfig(
        providers=ProvidersConfig(
            default_analyzer="claude",
            fallback_analyzers=("codex",),
            connections=(
                ProviderConnectionConfig(
                    id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
                ),
                ProviderConnectionConfig(
                    id="anthropic-api-work", vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY
                ),
            ),
            roles=ProviderRoleAssignments(manager="codex-cli", primary_worker="anthropic-api-work"),
        )
    )

    chain = build_provider_chain(config)

    assert len(chain) == 1
    assert isinstance(chain[0], AnthropicApiAnalyzer)
    assert chain[0]._connection_id == "anthropic-api-work"
    assert chain[0]._connection_id != "anthropic-api"  # never the synthetic default


# 1/2 (additional regression list). Two Anthropic API connection ids
# retain independent CredentialStore refs; selecting one never reads the
# other's credential.
@pytest.mark.parametrize("connection_id", ["anthropic-api-personal", "anthropic-api-work"])
def test_build_provider_chain_two_anthropic_connections_stay_independent(connection_id: str):
    from orch.config import OrchConfig, ProviderConnectionConfig, ProviderRoleAssignments, ProvidersConfig
    from orch.credentials import InMemoryCredentialStore, SecretValue
    from orch.project_init import build_provider_chain
    from orch.providers.domain import ProviderConnectionType, ProviderVendor

    store = InMemoryCredentialStore()
    store.set("anthropic-api-personal", SecretValue("orch-test-secret-personal-11111"))
    store.set("anthropic-api-work", SecretValue("orch-test-secret-work-22222"))

    config = OrchConfig(
        providers=ProvidersConfig(
            default_analyzer="claude",
            fallback_analyzers=("codex",),
            connections=(
                ProviderConnectionConfig(
                    id="codex-cli", vendor=ProviderVendor.OPENAI, connection_type=ProviderConnectionType.LOCAL_SUBSCRIPTION_CLI
                ),
                ProviderConnectionConfig(
                    id=connection_id, vendor=ProviderVendor.ANTHROPIC, connection_type=ProviderConnectionType.API_KEY
                ),
            ),
            roles=ProviderRoleAssignments(manager="codex-cli", primary_worker=connection_id),
        )
    )

    chain = build_provider_chain(config)
    analyzer = chain[0]
    analyzer._credential_store = store  # inject the shared spy store post-construction

    # Both gates default False on this analyzer -- only the CREDENTIAL LOOKUP
    # matters for this test, so authorize just enough to reach it.
    analyzer.subscription_only = False
    analyzer.provider_metered_api_enabled = True
    preflight_result = analyzer._run_billing_and_credential_preflight()

    expected_secret = "orch-test-secret-personal-11111" if connection_id == "anthropic-api-personal" else "orch-test-secret-work-22222"
    other_secret = "orch-test-secret-work-22222" if connection_id == "anthropic-api-personal" else "orch-test-secret-personal-11111"
    assert preflight_result.api_key == expected_secret
    assert preflight_result.api_key != other_secret


# 8 (of the additional regression list). Claude usage exhaustion cannot
# reach Anthropic API through either new-style or legacy fallback
# configuration.
def test_claude_usage_limit_never_reaches_anthropic_api_via_router():
    """Even if an AnthropicApiAnalyzer instance existed, AnalyzerRouter only
    ever calls analyzers actually present in the chain it was given --
    there is no code path where a Claude failure causes Orch to construct
    or invoke a DIFFERENT analyzer not already in that chain. This proves
    the chain `build_provider_chain` builds for default/legacy config
    NEVER includes an Anthropic API analyzer at all.
    """
    from orch.project_init import build_provider_chain
    from orch.providers.anthropic_api import AnthropicApiAnalyzer

    chain = build_provider_chain()

    assert not any(isinstance(analyzer, AnthropicApiAnalyzer) for analyzer in chain)
