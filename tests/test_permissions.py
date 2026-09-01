from pathlib import Path

import pytest

from orch.permissions import (
    ActionContext,
    ActionType,
    PermissionEngine,
    PermissionOutcome,
    is_path_within_root,
)


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    root = tmp_path / "example"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    return root


@pytest.fixture
def engine(project_root: Path) -> PermissionEngine:
    return PermissionEngine(project_root)


def test_read_file_inside_project_is_automatic(engine, project_root):
    ctx = ActionContext(ActionType.READ_FILE, target_path=project_root / "src" / "app.py")
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_edit_file_inside_project_is_automatic(engine, project_root):
    ctx = ActionContext(ActionType.EDIT_FILE, target_path=project_root / "tests" / "test_app.py")
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_run_normal_dev_command_is_automatic(engine):
    decision = engine.evaluate(ActionContext(ActionType.RUN_COMMAND, description="pytest"))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_install_normal_dev_dependency_is_automatic(engine):
    decision = engine.evaluate(ActionContext(ActionType.INSTALL_DEPENDENCY, description="pip install black"))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_local_git_commit_is_automatic(engine):
    decision = engine.evaluate(ActionContext(ActionType.GIT_COMMIT))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_local_git_branch_creation_is_automatic(engine):
    decision = engine.evaluate(ActionContext(ActionType.GIT_CREATE_BRANCH))
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_git_status_and_diff_are_automatic(engine):
    assert engine.evaluate(ActionContext(ActionType.GIT_STATUS)).outcome == PermissionOutcome.AUTOMATIC
    assert engine.evaluate(ActionContext(ActionType.GIT_DIFF)).outcome == PermissionOutcome.AUTOMATIC


def test_single_file_deletion_inside_project_is_automatic(engine, project_root):
    ctx = ActionContext(ActionType.DELETE_FILE, target_path=project_root / "src" / "old.py")
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.AUTOMATIC


def test_remote_git_push_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.GIT_PUSH, is_remote=True))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_merge_to_main_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.GIT_MERGE))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_bulk_file_deletion_requires_human_approval(engine, project_root):
    ctx = ActionContext(
        ActionType.BULK_DELETE_FILES,
        target_path=project_root / "src",
        is_bulk=True,
    )
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_bulk_directory_deletion_requires_human_approval(engine, project_root):
    ctx = ActionContext(
        ActionType.BULK_DELETE_DIRECTORIES,
        target_path=project_root / "src",
        is_bulk=True,
    )
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_deployment_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.DEPLOY, involves_production=True))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_cloud_infrastructure_change_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.CLOUD_INFRASTRUCTURE_CHANGE))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_production_credential_access_requires_human_approval(engine):
    decision = engine.evaluate(
        ActionContext(ActionType.ACCESS_PRODUCTION_CREDENTIALS, involves_production=True)
    )
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_paid_api_usage_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.PAID_API_USAGE, may_incur_cost=True))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_financial_transaction_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.FINANCIAL_TRANSACTION, may_incur_cost=True))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_live_trading_requires_human_approval(engine):
    decision = engine.evaluate(ActionContext(ActionType.LIVE_TRADE, may_incur_cost=True))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_access_outside_registered_project_requires_human_approval(engine, project_root):
    outside_path = project_root.parent / "some_other_file.txt"
    ctx = ActionContext(ActionType.READ_FILE, target_path=outside_path)
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_similar_sibling_path_cannot_bypass_project_root_check(project_root):
    # project_root is ".../example"; a sibling ".../example-2" must not be
    # treated as inside the project even though it shares a string prefix.
    sibling = project_root.parent / "example-2"
    sibling.mkdir()
    engine = PermissionEngine(project_root)

    ctx = ActionContext(ActionType.READ_FILE, target_path=sibling / "file.txt")
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_is_path_within_root_rejects_naive_prefix_match(tmp_path):
    root = tmp_path / "example"
    root.mkdir()
    sibling = tmp_path / "example-2" / "file.txt"
    assert not is_path_within_root(root, sibling)


def test_is_path_within_root_accepts_nested_path(tmp_path):
    root = tmp_path / "example"
    (root / "src").mkdir(parents=True)
    assert is_path_within_root(root, root / "src" / "app.py")


def test_is_path_within_root_accepts_root_itself(tmp_path):
    root = tmp_path / "example"
    root.mkdir()
    assert is_path_within_root(root, root)


def test_is_path_within_root_rejects_parent_traversal(tmp_path):
    root = tmp_path / "example"
    root.mkdir()
    traversal_path = root / ".." / "outside.txt"
    assert not is_path_within_root(root, traversal_path)


def test_unknown_action_type_defaults_to_human_approval(project_root):
    engine = PermissionEngine(project_root, action_policy={})
    decision = engine.evaluate(ActionContext(ActionType.RUN_COMMAND))
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED


def test_always_deny_overrides_default_policy(project_root):
    engine = PermissionEngine(project_root, always_deny=frozenset({ActionType.RUN_COMMAND}))
    decision = engine.evaluate(ActionContext(ActionType.RUN_COMMAND))
    assert decision.outcome == PermissionOutcome.DENIED


def test_involves_production_escalates_normally_automatic_action(engine, project_root):
    ctx = ActionContext(
        ActionType.EDIT_FILE,
        target_path=project_root / "src" / "app.py",
        involves_production=True,
    )
    decision = engine.evaluate(ctx)
    assert decision.outcome == PermissionOutcome.HUMAN_APPROVAL_REQUIRED
