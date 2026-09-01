from __future__ import annotations

import pytest

from orch.change_set import ChangeSet, FileChange, FileChangeOperation
from orch.errors import InvalidChangeSetError


# ---------------------------------------------------------------------------
# FileChange.from_dict
# ---------------------------------------------------------------------------


def test_valid_create_change():
    fc = FileChange.from_dict(
        {"operation": "create", "relative_path": "src/new.py", "new_content": "x = 1\n"}
    )
    assert fc.operation == FileChangeOperation.CREATE
    assert fc.relative_path == "src/new.py"
    assert fc.new_content == "x = 1\n"


def test_valid_edit_change():
    fc = FileChange.from_dict(
        {"operation": "edit", "relative_path": "src/existing.py", "new_content": "x = 2\n"}
    )
    assert fc.operation == FileChangeOperation.EDIT


def test_valid_delete_change():
    fc = FileChange.from_dict({"operation": "delete", "relative_path": "src/old.py"})
    assert fc.operation == FileChangeOperation.DELETE
    assert fc.new_content is None


def test_delete_with_content_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "delete", "relative_path": "src/old.py", "new_content": "x"})


def test_create_missing_content_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "create", "relative_path": "src/new.py"})


def test_edit_missing_content_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "edit", "relative_path": "src/x.py"})


def test_unrecognized_operation_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "rename", "relative_path": "src/x.py", "new_content": "x"})


def test_unknown_field_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict(
            {"operation": "create", "relative_path": "src/x.py", "new_content": "x", "extra": 1}
        )


@pytest.mark.parametrize("field_name", ["permission", "approved", "outcome"])
def test_permission_and_approval_fields_rejected(field_name):
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict(
            {"operation": "create", "relative_path": "src/x.py", "new_content": "x", field_name: True}
        )


@pytest.mark.parametrize("path", ["/etc/passwd", "C:/Windows/x", "C:\\Windows\\x"])
def test_absolute_path_rejected(path):
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "delete", "relative_path": path})


@pytest.mark.parametrize("path", ["../secret.txt", "src/../../escape.txt", "a/../../.."])
def test_dotdot_path_rejected(path):
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "delete", "relative_path": path})


def test_empty_path_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict({"operation": "delete", "relative_path": ""})


def test_not_a_dict_rejected():
    with pytest.raises(InvalidChangeSetError):
        FileChange.from_dict("not-a-dict")


# ---------------------------------------------------------------------------
# ChangeSet.from_dict
# ---------------------------------------------------------------------------


def test_valid_change_set_round_trips():
    data = {
        "step_id": "s1",
        "changes": [
            {"operation": "create", "relative_path": "a.py", "new_content": "x = 1\n"},
            {"operation": "delete", "relative_path": "b.py"},
        ],
    }
    cs = ChangeSet.from_dict(data)
    assert cs.step_id == "s1"
    assert len(cs.changes) == 2
    assert cs.to_dict() == {
        "step_id": "s1",
        "changes": [
            {"operation": "create", "relative_path": "a.py", "new_content": "x = 1\n", "rationale": ""},
            {"operation": "delete", "relative_path": "b.py", "new_content": None, "rationale": ""},
        ],
    }


def test_change_set_missing_step_id_rejected():
    with pytest.raises(InvalidChangeSetError):
        ChangeSet.from_dict({"changes": []})


def test_change_set_unknown_field_rejected():
    with pytest.raises(InvalidChangeSetError):
        ChangeSet.from_dict({"step_id": "s1", "changes": [], "approved": True})


def test_change_set_changes_must_be_list():
    with pytest.raises(InvalidChangeSetError):
        ChangeSet.from_dict({"step_id": "s1", "changes": "nope"})


def test_change_set_empty_changes_allowed():
    cs = ChangeSet.from_dict({"step_id": "s1", "changes": []})
    assert cs.changes == ()


def test_change_set_never_applies_anything(tmp_path):
    """Parsing a ChangeSet is pure data construction -- no file is ever
    touched, even when its (hypothetical) target path exists.
    """
    target = tmp_path / "a.py"
    target.write_text("original\n", encoding="utf-8")
    before = target.read_bytes()

    ChangeSet.from_dict(
        {
            "step_id": "s1",
            "changes": [{"operation": "edit", "relative_path": "a.py", "new_content": "changed\n"}],
        }
    )

    assert target.read_bytes() == before
