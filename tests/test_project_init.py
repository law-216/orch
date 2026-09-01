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
    run_project_analysis,
)
from orch.project_registry import ProjectRegistry
from orch.providers.base import (
    AnalysisRequest,
    AnalysisResponse,
    ProjectAnalyzer,
    ProviderAvailability,
    ProviderStatus,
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

    def check_availability(self) -> ProviderAvailability:
        return ProviderAvailability(True)

    def analyze(self, request: AnalysisRequest) -> AnalysisResponse:
        self.received_requests.append(request)
        return self._response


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
