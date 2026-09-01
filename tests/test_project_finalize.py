from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from orch.errors import ProjectAlreadyInitializedError, ProjectProfileWriteError
from orch.project_finalize import FinalizationStatus, finalize_project_initialization
from orch.project_profile import HumanAnswer, build_project_profile
from orch.project_registry import ProjectRegistry


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(registry_path=tmp_path / "orch-home" / "projects.json")


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "myproject"
    root.mkdir()
    return root


def _profile(project_root: Path, **overrides):
    defaults = dict(
        project_name="myproject",
        project_root=str(project_root),
        purpose="A test project.",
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
        human_answers=(HumanAnswer(question="Entry point?", answer="main.py", skipped=False, answered_at="t"),),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
        analysis_confidence="high",
    )
    defaults.update(overrides)
    return build_project_profile(**defaults)


# ---------------------------------------------------------------------------
# File layout
# ---------------------------------------------------------------------------


def test_finalization_creates_orch_dir(project_root: Path, registry: ProjectRegistry):
    result = finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert result.status == FinalizationStatus.COMPLETE
    assert (project_root / ".orch").is_dir()


def test_project_yaml_exists_and_parses(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "project.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["project_name"] == "myproject"
    assert data["commands"]["test"] == ["pytest"]


def test_context_md_exists(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert (project_root / ".orch" / "context.md").is_file()


def test_rules_md_exists(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert (project_root / ".orch" / "rules.md").is_file()


def test_orch_gitignore_exists(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert (project_root / ".orch" / ".gitignore").is_file()


def test_state_dir_exists(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert (project_root / ".orch" / "state").is_dir()


def test_logs_dir_exists(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert (project_root / ".orch" / "logs").is_dir()


def test_gitignore_ignores_state_and_logs_only(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    gitignore = (project_root / ".orch" / ".gitignore").read_text(encoding="utf-8")
    assert "state/" in gitignore
    assert "logs/" in gitignore
    assert "project.yaml" not in gitignore
    assert "context.md" not in gitignore
    assert "rules.md" not in gitignore


# ---------------------------------------------------------------------------
# Content safety
# ---------------------------------------------------------------------------


def test_project_yaml_never_contains_secret_like_keys(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "project.yaml").read_text(encoding="utf-8")
    for forbidden in ("api_key", "password", "secret", "access_token", "ANTHROPIC_API_KEY"):
        assert forbidden not in text.lower()


def test_project_yaml_does_not_dump_raw_snapshot(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "project.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert "captured_files" not in data
    assert "tree" not in data
    assert "excluded" not in data


# ---------------------------------------------------------------------------
# Refuse-if-exists
# ---------------------------------------------------------------------------


def test_existing_orch_dir_refuses_init(project_root: Path, registry: ProjectRegistry):
    (project_root / ".orch").mkdir()
    with pytest.raises(ProjectAlreadyInitializedError):
        finalize_project_initialization(project_root, _profile(project_root), registry=registry)


def test_refusal_does_not_touch_existing_orch_dir_contents(project_root: Path, registry: ProjectRegistry):
    orch_dir = project_root / ".orch"
    orch_dir.mkdir()
    (orch_dir / "project.yaml").write_text("existing: true\n", encoding="utf-8")

    with pytest.raises(ProjectAlreadyInitializedError):
        finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert (orch_dir / "project.yaml").read_text(encoding="utf-8") == "existing: true\n"


# ---------------------------------------------------------------------------
# Write safety: staging cleanup on failure
# ---------------------------------------------------------------------------


def test_simulated_write_failure_does_not_create_orch_dir_or_register(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    import orch.project_finalize as finalize_module

    def _boom(staging_dir, orch_dir):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(finalize_module, "_commit_staging_dir", _boom)

    with pytest.raises(ProjectProfileWriteError):
        finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert not (project_root / ".orch").exists()
    assert registry.list_projects() == []


def test_write_failure_cleans_up_staging_artifacts(project_root: Path, registry: ProjectRegistry, monkeypatch):
    import orch.project_finalize as finalize_module

    def _boom(staging_dir, orch_dir):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(finalize_module, "_commit_staging_dir", _boom)

    with pytest.raises(ProjectProfileWriteError):
        finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    leftovers = [p for p in project_root.iterdir() if p.name.startswith(".orch.init.tmp-")]
    assert leftovers == []


def test_registration_only_happens_after_profile_files_succeed(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    import orch.project_finalize as finalize_module

    calls: list[str] = []
    original_commit = finalize_module._commit_staging_dir

    def _tracking_commit(staging_dir, orch_dir):
        calls.append("write")
        original_commit(staging_dir, orch_dir)

    monkeypatch.setattr(finalize_module, "_commit_staging_dir", _tracking_commit)

    original_add_project = registry.add_project

    def _tracking_add_project(*args, **kwargs):
        calls.append("register")
        return original_add_project(*args, **kwargs)

    monkeypatch.setattr(registry, "add_project", _tracking_add_project)

    finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert calls == ["write", "register"]


# ---------------------------------------------------------------------------
# Registration failure after a successful write
# ---------------------------------------------------------------------------


def test_registration_failure_after_write_is_reported_accurately(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    def _boom(*args, **kwargs):
        raise OSError("registry disk is full")

    monkeypatch.setattr(registry, "add_project", _boom)

    result = finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert result.status == FinalizationStatus.REGISTRATION_FAILED
    assert result.registered_project is None
    assert "registry disk is full" in result.error_message


def test_registration_failure_does_not_destroy_the_orch_dir(
    project_root: Path, registry: ProjectRegistry, monkeypatch
):
    def _boom(*args, **kwargs):
        raise OSError("registry disk is full")

    monkeypatch.setattr(registry, "add_project", _boom)

    finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert (project_root / ".orch" / "project.yaml").is_file()


# ---------------------------------------------------------------------------
# Registry consistency
# ---------------------------------------------------------------------------


def test_successful_finalization_registers_project(project_root: Path, registry: ProjectRegistry):
    result = finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    assert result.registered_project is not None
    assert result.registered_project.name == "myproject"
    assert registry.find_by_root(project_root) is not None


def test_duplicate_canonical_path_is_not_duplicated(project_root: Path, registry: ProjectRegistry):
    registry.add_project(project_root, name="myproject")
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    matching = [p for p in registry.list_projects() if str(project_root.resolve()) in p.root]
    assert len(matching) == 1


# ---------------------------------------------------------------------------
# Portability: committed .orch/ files must not encode the initializing
# machine's absolute local project path (e.g. a Windows-style user path
# such as C:\Users\someone\Projects\example). The canonical local root
# belongs only to the global ProjectRegistry, which is machine-local and
# never committed. `project_root` here (from the `project_root` fixture)
# is itself a real, absolute Windows-style path under pytest's tmp_path.
# ---------------------------------------------------------------------------


def test_absolute_local_root_not_written_into_project_yaml(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "project.yaml").read_text(encoding="utf-8")

    assert str(project_root) not in text
    assert str(project_root.resolve()) not in text
    data = yaml.safe_load(text)
    assert "project_root" not in data


def test_context_md_does_not_contain_absolute_local_root(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "context.md").read_text(encoding="utf-8")

    assert str(project_root) not in text
    assert str(project_root.resolve()) not in text


def test_rules_md_does_not_contain_absolute_local_root(project_root: Path, registry: ProjectRegistry):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "rules.md").read_text(encoding="utf-8")

    assert str(project_root) not in text
    assert str(project_root.resolve()) not in text


def test_registry_entry_retains_canonical_local_root(project_root: Path, registry: ProjectRegistry):
    result = finalize_project_initialization(project_root, _profile(project_root), registry=registry)

    assert result.registered_project is not None
    assert result.registered_project.root == str(project_root.resolve())
    registered = registry.find_by_root(project_root)
    assert registered is not None
    assert registered.root == str(project_root.resolve())


def test_profile_remains_otherwise_complete_without_project_root(
    project_root: Path, registry: ProjectRegistry
):
    finalize_project_initialization(project_root, _profile(project_root), registry=registry)
    text = (project_root / ".orch" / "project.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)

    assert data["project_name"] == "myproject"
    assert data["purpose"] == "A test project."
    assert data["project_type"] == "library"
    assert data["languages"] == ["Python"]
    assert data["commands"] == {"test": ["pytest"], "build": [], "run": []}
    assert data["human_answers"]  # still present and structured
    assert data["permissions"]["automatic"]
    assert data["initialization"]["analyzer_name"] == "claude"
