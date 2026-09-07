"""Tests for `orch.providers.anthropic_api.AnthropicApiAnalyzer`.

Every test injects a FAKE `anthropic` module into `sys.modules` -- no real
`anthropic` package is required, and no real network/API call ever
happens. Credentials always come from `orch.credentials
.InMemoryCredentialStore`. Fake secrets always use the unmistakable
literal `orch-test-secret-DO-NOT-USE-12345`.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from orch.credentials import InMemoryCredentialStore, SecretValue
from orch.project_analysis import ProjectAnalysis
from orch.project_snapshot import build_project_snapshot
from orch.providers.anthropic_api import DEFAULT_MODEL, AnthropicApiAnalyzer
from orch.providers.base import AnalysisRequest, PlanRequest, ProviderStatus, ReconciliationRequest
from orch.providers.change_generation import ChangeGenerationRequest
from orch.providers.domain import ProviderConnectionType, ProviderVendor

FAKE_SECRET = "orch-test-secret-DO-NOT-USE-12345"


# ---------------------------------------------------------------------------
# Fixtures / fake `anthropic` module infrastructure.
# ---------------------------------------------------------------------------


class _FakeErrors:
    class AnthropicError(Exception):
        pass

    class APIError(AnthropicError):
        pass

    class APIStatusError(APIError):
        pass

    class AuthenticationError(APIStatusError):
        pass

    class PermissionDeniedError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    class InternalServerError(APIStatusError):
        pass

    class OverloadedError(APIStatusError):
        pass

    class ServiceUnavailableError(APIStatusError):
        pass

    class BadRequestError(APIStatusError):
        pass

    class NotFoundError(APIStatusError):
        pass

    class APIConnectionError(APIError):
        pass

    class APIResponseValidationError(APIError):
        pass


class _Block:
    def __init__(self, text: str, block_type: str = "text") -> None:
        self.type = block_type
        self.text = text


class _FakeResponse:
    def __init__(self, text: str, message_id: str = "msg_fake_123") -> None:
        self.id = message_id
        self.content = [_Block(text)]


class _FakeMessages:
    def __init__(self, *, text: str | None = None, exc: Exception | None = None) -> None:
        self._text = text
        self._exc = exc
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self._exc is not None:
            raise self._exc
        return _FakeResponse(self._text or "")


class _FakeAnthropicClient:
    instances: list["_FakeAnthropicClient"] = []

    def __init__(self, *, api_key, max_retries, timeout):
        self.api_key = api_key
        self.max_retries = max_retries
        self.timeout = timeout
        self.messages = _FakeMessages(text=_FakeAnthropicClient.next_text, exc=_FakeAnthropicClient.next_exc)
        _FakeAnthropicClient.instances.append(self)

    next_text: str | None = None
    next_exc: Exception | None = None


def _install_fake_anthropic_module(monkeypatch, *, text: str | None = None, exc: Exception | None = None):
    _FakeAnthropicClient.instances = []
    _FakeAnthropicClient.next_text = text
    _FakeAnthropicClient.next_exc = exc

    fake_module = types.ModuleType("anthropic")
    for name in dir(_FakeErrors):
        if not name.startswith("_"):
            setattr(fake_module, name, getattr(_FakeErrors, name))
    fake_module.Anthropic = _FakeAnthropicClient

    monkeypatch.setitem(sys.modules, "anthropic", fake_module)
    return fake_module


_VALID_ANALYSIS_JSON: dict[str, object] = {
    "purpose": "A simple test project.",
    "project_type": "library",
    "languages": ["Python"],
    "frameworks": [],
    "source_directories": ["src"],
    "test_directories": ["tests"],
    "entry_points": [],
    "test_commands": ["python -m pytest"],
    "build_commands": [],
    "run_commands": [],
    "important_files": ["README.md"],
    "architectural_notes": [],
    "existing_instructions": [],
    "uncertainties": [],
    "questions": [],
    "confidence": "medium",
    "warnings": [],
}


@pytest.fixture
def basic_project(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "README.md").write_text("# My Project\n\nA simple test project.\n", encoding="utf-8")
    return root


def _ready_analyzer(*, connection_id: str = "anthropic-api", credential_store=None) -> AnthropicApiAnalyzer:
    store = credential_store if credential_store is not None else InMemoryCredentialStore()
    if not store.exists(connection_id):
        store.set(connection_id, SecretValue(FAKE_SECRET))
    return AnthropicApiAnalyzer(
        connection_id=connection_id, credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )


# ---------------------------------------------------------------------------
# A. Identity.
# ---------------------------------------------------------------------------


def test_identity_vendor_and_connection_type():
    analyzer = AnthropicApiAnalyzer()
    assert analyzer.identity.vendor is ProviderVendor.ANTHROPIC
    assert analyzer.identity.connection_type is ProviderConnectionType.API_KEY
    assert analyzer.name == "anthropic_api"


def test_default_model_is_a_non_dated_alias():
    assert DEFAULT_MODEL == "claude-sonnet-5"
    assert not any(char.isdigit() and DEFAULT_MODEL.count("-") > 2 for char in DEFAULT_MODEL[-8:])


# ---------------------------------------------------------------------------
# B. Satisfies the ProjectAnalyzer contract; S. valid response parses through
# the exact existing domain contract.
# ---------------------------------------------------------------------------


def test_analyze_success_parses_through_existing_domain_contract(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.SUCCESS
    assert isinstance(result.analysis, ProjectAnalysis)
    assert result.analysis.purpose == "A simple test project."
    assert result.session_id == "msg_fake_123"


def test_analyze_strips_markdown_fence(monkeypatch, basic_project):
    fenced = "```json\n" + json.dumps(_VALID_ANALYSIS_JSON) + "\n```"
    _install_fake_anthropic_module(monkeypatch, text=fenced)
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.SUCCESS


def test_reconcile_uses_the_same_transport(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)
    from orch.project_analysis import parse_project_analysis
    from orch.project_profile import HumanAnswer

    original = parse_project_analysis(_VALID_ANALYSIS_JSON)
    result = analyzer.reconcile(
        ReconciliationRequest(original_analysis=original, human_answers=(), snapshot=snapshot)
    )

    assert result.status == ProviderStatus.SUCCESS


def test_generate_change_set_uses_the_existing_change_set_contract(monkeypatch, basic_project):
    valid_change_set = {"step_id": "s1", "changes": []}
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(valid_change_set))
    analyzer = _ready_analyzer()
    from orch.plan_model import parse_project_plan

    plan = parse_project_plan(
        {
            "summary": "Test plan.",
            "steps": [
                {
                    "step_id": "s1", "title": "Do a thing", "description": "Do a thing.",
                    "proposed_action_type": "edit_file", "target_paths": ["a.py"],
                }
            ],
            "assumptions": [], "uncertainties": [], "verification_strategy": "run tests",
        },
        goal="Do a thing.",
    )
    request = ChangeGenerationRequest(goal="Do a thing.", plan=plan, step=plan.steps[0])

    result = analyzer.generate_change_set(request)

    assert result.status == ProviderStatus.SUCCESS
    assert result.change_set is not None


# ---------------------------------------------------------------------------
# C. Credential retrieved by connection id. 1/2. Two connections retain
# independent credential refs -- "anthropic-api-work" never reads
# "anthropic-api-personal".
# ---------------------------------------------------------------------------


def test_credential_retrieved_by_connection_id(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-work-11111"))
    store.set("anthropic-api-personal", SecretValue("orch-test-secret-personal-22222"))
    analyzer = AnthropicApiAnalyzer(
        connection_id="anthropic-api-work", credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )
    snapshot = build_project_snapshot(basic_project)

    analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert _FakeAnthropicClient.instances[-1].api_key == "orch-test-secret-work-11111"


def test_two_connections_never_cross_read_each_others_credential(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    store = InMemoryCredentialStore()
    store.set("anthropic-api-work", SecretValue("orch-test-secret-work-11111"))
    store.set("anthropic-api-personal", SecretValue("orch-test-secret-personal-22222"))
    snapshot = build_project_snapshot(basic_project)

    work_analyzer = AnthropicApiAnalyzer(
        connection_id="anthropic-api-work", credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )
    personal_analyzer = AnthropicApiAnalyzer(
        connection_id="anthropic-api-personal", credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )

    work_analyzer.analyze(AnalysisRequest(snapshot=snapshot))
    personal_analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    used_keys = [inst.api_key for inst in _FakeAnthropicClient.instances]
    assert used_keys == ["orch-test-secret-work-11111", "orch-test-secret-personal-22222"]


# ---------------------------------------------------------------------------
# D. Missing credential -> truthful auth/config state.
# ---------------------------------------------------------------------------


def test_missing_credential_returns_auth_required(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch)
    store = InMemoryCredentialStore()
    analyzer = AnthropicApiAnalyzer(
        connection_id="anthropic-api", credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.AUTH_REQUIRED
    assert not _FakeAnthropicClient.instances  # never even attempted a call


# ---------------------------------------------------------------------------
# E. ANTHROPIC_API_KEY environment variable is never used as a fallback.
# ---------------------------------------------------------------------------


def test_env_anthropic_api_key_is_never_used(monkeypatch, basic_project):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "orch-test-secret-FROM-ENV-should-never-be-used")
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert _FakeAnthropicClient.instances[-1].api_key == FAKE_SECRET
    assert _FakeAnthropicClient.instances[-1].api_key != "orch-test-secret-FROM-ENV-should-never-be-used"


def test_missing_credential_never_falls_back_to_env_var(monkeypatch, basic_project):
    """Even when ANTHROPIC_API_KEY is set in the environment, a missing
    CredentialStore entry must still be reported as AUTH_REQUIRED --
    proving the env var is never consulted as an alternate source.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "orch-test-secret-FROM-ENV-should-never-be-used")
    _install_fake_anthropic_module(monkeypatch)
    store = InMemoryCredentialStore()
    analyzer = AnthropicApiAnalyzer(
        connection_id="anthropic-api", credential_store=store,
        provider_metered_api_enabled=True, subscription_only=False,
    )
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.AUTH_REQUIRED
    assert not _FakeAnthropicClient.instances


# ---------------------------------------------------------------------------
# F/G. Credential value never appears in diagnostics/logs/errors/serialized
# response. J/K (M4-style, reconfirmed at the analyzer level).
# ---------------------------------------------------------------------------


def test_credential_never_appears_in_error_diagnostic(monkeypatch, basic_project):
    exc = _FakeErrors.AuthenticationError(f"invalid key: {FAKE_SECRET}")
    _install_fake_anthropic_module(monkeypatch, exc=exc)
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert FAKE_SECRET not in result.diagnostic
    assert FAKE_SECRET not in result.message


def test_credential_never_appears_in_serialized_response(monkeypatch, basic_project):
    import dataclasses

    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    serialized = str(dataclasses.asdict(result) if dataclasses.is_dataclass(result) else vars(result))
    assert FAKE_SECRET not in serialized


# ---------------------------------------------------------------------------
# H/I. API_KEY execution blocked by default billing configuration;
# possessing a credential alone does not enable execution. 3/4. Explicit
# subscription_only=true / provider_metered_api_enabled=false matrix.
# ---------------------------------------------------------------------------


def test_default_constructor_blocks_execution(monkeypatch, basic_project):
    """Constructor defaults (subscription_only=True, provider_metered_api_enabled=False)
    must block execution even with a valid credential present.
    """
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    store = InMemoryCredentialStore()
    store.set("anthropic-api", SecretValue(FAKE_SECRET))
    analyzer = AnthropicApiAnalyzer(credential_store=store)  # defaults: blocked
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.BILLING_UNCERTAIN
    assert not _FakeAnthropicClient.instances


def test_subscription_only_true_blocks_regardless_of_metered_flag(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    store = InMemoryCredentialStore()
    store.set("anthropic-api", SecretValue(FAKE_SECRET))
    analyzer = AnthropicApiAnalyzer(
        credential_store=store, subscription_only=True, provider_metered_api_enabled=True,
    )
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.BILLING_UNCERTAIN
    assert "subscription_only" in result.message
    assert not _FakeAnthropicClient.instances


def test_provider_metered_api_enabled_false_blocks_regardless_of_credential(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    store = InMemoryCredentialStore()
    store.set("anthropic-api", SecretValue(FAKE_SECRET))
    analyzer = AnthropicApiAnalyzer(
        credential_store=store, subscription_only=False, provider_metered_api_enabled=False,
    )
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.BILLING_UNCERTAIN
    assert "provider_metered_api_enabled" in result.message
    assert not _FakeAnthropicClient.instances


# J. Explicit provider-metered API authorization enables an explicitly
# assigned Anthropic API worker.
def test_both_gates_true_plus_credential_allows_execution(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()  # provider_metered_api_enabled=True, subscription_only=False
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.SUCCESS
    assert len(_FakeAnthropicClient.instances) == 1


# K. allow_paid_fallback=false still prevents nothing here because this
# module never reads allow_paid_fallback at all -- proving it is NOT
# overloaded/conflated with provider_metered_api_enabled.
def test_allow_paid_fallback_is_never_read_by_this_analyzer():
    import inspect

    source = inspect.getsource(AnthropicApiAnalyzer)
    assert "allow_paid_fallback" not in source


# M. Project/roadmap content cannot enable API billing -- static proof that
# the analyzer never reads anything from a ProjectProfile/snapshot for its
# billing decision (only constructor-supplied booleans, which only ever
# come from global config -- see orch.project_init).
def test_billing_gates_are_constructor_only_never_derived_from_project_content(basic_project):
    analyzer = AnthropicApiAnalyzer()
    snapshot = build_project_snapshot(basic_project)
    # The preflight takes no arguments derived from `snapshot`/project
    # content at all -- it only reads `self.subscription_only`/
    # `self.provider_metered_api_enabled`, set exclusively at construction.
    preflight = analyzer._run_billing_and_credential_preflight()
    assert preflight.proceed is False  # defaults are fail-closed
    del snapshot  # never passed to the preflight -- nothing to read from it


# ---------------------------------------------------------------------------
# T/U/V/W. Error/status mapping.
# ---------------------------------------------------------------------------


def test_malformed_json_becomes_invalid_response(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text="this is not json {{{")
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.INVALID_RESPONSE


def test_missing_required_field_becomes_invalid_response(monkeypatch, basic_project):
    incomplete = dict(_VALID_ANALYSIS_JSON)
    del incomplete["purpose"]
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(incomplete))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.INVALID_RESPONSE


def test_empty_text_response_becomes_invalid_response(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text="   ")
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.INVALID_RESPONSE


def test_authentication_error_maps_to_auth_required(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.AuthenticationError("bad key"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.AUTH_REQUIRED


def test_permission_denied_error_maps_to_auth_required(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.PermissionDeniedError("forbidden"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.AUTH_REQUIRED


def test_rate_limit_error_maps_to_usage_limited(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.RateLimitError("slow down"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.USAGE_LIMITED


@pytest.mark.parametrize(
    "exc_cls",
    [_FakeErrors.APIConnectionError, _FakeErrors.InternalServerError, _FakeErrors.OverloadedError, _FakeErrors.ServiceUnavailableError],
)
def test_transient_provider_errors_map_to_unavailable(monkeypatch, basic_project, exc_cls):
    _install_fake_anthropic_module(monkeypatch, exc=exc_cls("transient"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.UNAVAILABLE


def test_api_response_validation_error_maps_to_invalid_response(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.APIResponseValidationError("bad shape"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.INVALID_RESPONSE


def test_generic_anthropic_error_maps_to_failed(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.BadRequestError("bad request"))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert result.status == ProviderStatus.FAILED


def test_anthropic_package_not_installed_is_unavailable(monkeypatch, basic_project):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    analyzer = _ready_analyzer()

    availability = analyzer.check_availability()

    assert availability.available is False


# X. API diagnostic is bounded/sanitized.
def test_diagnostic_is_bounded_and_sanitized(monkeypatch, basic_project):
    long_secret_looking_message = "sk-ant-" + ("a" * 200)
    _install_fake_anthropic_module(monkeypatch, exc=_FakeErrors.BadRequestError(long_secret_looking_message))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    result = analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert len(result.diagnostic) < len(long_secret_looking_message)
    assert "sk-ant-" not in result.diagnostic  # redacted by bounded_diagnostic()


# ---------------------------------------------------------------------------
# Retry behavior -- max_retries=0, AnalyzerRouter remains sole authority.
# ---------------------------------------------------------------------------


def test_client_constructed_with_max_retries_zero(monkeypatch, basic_project):
    _install_fake_anthropic_module(monkeypatch, text=json.dumps(_VALID_ANALYSIS_JSON))
    analyzer = _ready_analyzer()
    snapshot = build_project_snapshot(basic_project)

    analyzer.analyze(AnalysisRequest(snapshot=snapshot))

    assert _FakeAnthropicClient.instances[-1].max_retries == 0


# ---------------------------------------------------------------------------
# No Anthropic -> Codex module dependency (Correction 5).
# ---------------------------------------------------------------------------


def test_module_has_no_codex_dependency():
    """No IMPORT dependency on the Codex-specific account module -- prose
    mentions comparing this adapter to Codex/ClaudeCode are fine and
    expected in the module docstring; an actual `import ... codex ...`
    statement is not.
    """
    import ast

    import orch.providers.anthropic_api as mod

    source = Path(mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.append(node.module)

    assert not any("codex" in name.lower() for name in imported_modules), imported_modules
