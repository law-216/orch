from __future__ import annotations

import time

import pytest

pytest.importorskip("fastapi")

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from tests.api_test_helpers import api_client, registry  # noqa: E402,F401


@pytest.fixture(autouse=True)
def orch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "orch-home-state"
    monkeypatch.setenv("ORCH_HOME", str(home))
    return home


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "fakehome"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


@pytest.fixture(autouse=True)
def force_scripted_analyzer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCH_FORCE_SCRIPTED_ANALYZER", "1")


def _poll_until(client: TestClient, session_id: str, stages: set[str], *, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    body = client.get(f"/api/v1/init/sessions/{session_id}").json()
    while body["stage"] not in stages and time.monotonic() < deadline:
        time.sleep(0.01)
        body = client.get(f"/api/v1/init/sessions/{session_id}").json()
    return body


def test_new_directory_endpoint_creates_directory(api_client: TestClient, fake_home: Path):
    resp = api_client.post(
        "/api/v1/init/new-directory",
        json={"parent_location_id": "home", "parent_relative_path": "", "name": "my-app", "description": "A tiny app."},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["outcome"] == "created"
    assert body["readme_written"] is True
    assert (fake_home / "my-app").is_dir()
    assert (fake_home / "my-app" / "README.md").is_file()


def test_new_directory_endpoint_conflict_returns_409(api_client: TestClient, fake_home: Path):
    target = fake_home / "existing"
    target.mkdir()
    (target / "file.txt").write_text("keep me", encoding="utf-8")

    resp = api_client.post(
        "/api/v1/init/new-directory",
        json={"parent_location_id": "home", "parent_relative_path": "", "name": "existing"},
    )

    assert resp.status_code == 409
    assert (target / "file.txt").read_text(encoding="utf-8") == "keep me"


def test_get_unknown_session_returns_404(api_client: TestClient):
    resp = api_client.get("/api/v1/init/sessions/does-not-exist")
    assert resp.status_code == 404


def test_answer_endpoint_rejects_wrong_stage_with_409(api_client: TestClient, fake_home: Path):
    (fake_home / "myproject").mkdir()
    resp = api_client.post(
        "/api/v1/init/sessions",
        json={"creation_mode": "existing_folder", "location_id": "home", "relative_path": "myproject"},
    )
    session_id = resp.json()["session_id"]

    resp = api_client.post(f"/api/v1/init/sessions/{session_id}/answer", json={"answer": "x", "skipped": False})

    assert resp.status_code == 409


def test_init_session_full_happy_path_with_scripted_analyzer(api_client: TestClient, fake_home: Path):
    project_dir = fake_home / "myproject"
    project_dir.mkdir()

    resp = api_client.post(
        "/api/v1/init/sessions",
        json={"creation_mode": "existing_folder", "location_id": "home", "relative_path": "myproject"},
    )
    assert resp.status_code == 200
    session = resp.json()
    assert session["stage"] == "inspecting"
    session_id = session["session_id"]

    resp = api_client.post(f"/api/v1/init/sessions/{session_id}/analyze")
    assert resp.status_code == 200

    final = _poll_until(api_client, session_id, {"questions", "failed"})
    assert final["stage"] == "questions"
    assert final["questions"]
    assert final["analyzer_name"] == "scripted"

    for _ in final["questions"]:
        resp = api_client.post(f"/api/v1/init/sessions/{session_id}/answer", json={"skipped": True})
        assert resp.status_code == 200

    final = _poll_until(api_client, session_id, {"profile_review", "failed"})
    assert final["stage"] == "profile_review"
    assert final["profile_draft"] is not None
    assert final["profile_draft"]["project_name"] == "myproject"

    resp = api_client.patch(
        f"/api/v1/init/sessions/{session_id}/profile", json={"project_name": "renamed-project"}
    )
    assert resp.status_code == 200
    assert resp.json()["profile_draft"]["project_name"] == "renamed-project"

    resp = api_client.post(f"/api/v1/init/sessions/{session_id}/finalize")
    assert resp.status_code == 200
    body = resp.json()
    assert body["stage"] == "completed"
    assert body["project_id"]
    assert (project_dir / ".orch").is_dir()

    resp = api_client.get(f"/api/v1/projects/{body['project_id']}")
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed-project"

    resp = api_client.get("/api/v1/projects")
    assert any(p["project_id"] == body["project_id"] for p in resp.json())


def test_finalize_rejects_before_profile_review(api_client: TestClient, fake_home: Path):
    (fake_home / "myproject").mkdir()
    resp = api_client.post(
        "/api/v1/init/sessions",
        json={"creation_mode": "existing_folder", "location_id": "home", "relative_path": "myproject"},
    )
    session_id = resp.json()["session_id"]

    resp = api_client.post(f"/api/v1/init/sessions/{session_id}/finalize")

    assert resp.status_code == 409


def test_cancel_removes_empty_new_project_directory(api_client: TestClient, fake_home: Path):
    resp = api_client.post(
        "/api/v1/init/new-directory",
        json={"parent_location_id": "home", "parent_relative_path": "", "name": "brand-new"},
    )
    assert resp.status_code == 200

    resp = api_client.post(
        "/api/v1/init/sessions",
        json={"creation_mode": "new_empty_project", "location_id": "home", "relative_path": "brand-new"},
    )
    session_id = resp.json()["session_id"]

    resp = api_client.post(f"/api/v1/init/sessions/{session_id}/cancel")

    assert resp.status_code == 200
    assert resp.json()["stage"] == "cancelled"
    assert not (fake_home / "brand-new").exists()
