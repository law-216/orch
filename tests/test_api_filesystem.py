from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from tests.api_test_helpers import api_client, registry  # noqa: E402,F401


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "fakehome"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


def test_locations_endpoint_lists_home_and_projects(api_client: TestClient, fake_home: Path):
    (fake_home / "Projects").mkdir()

    resp = api_client.get("/api/v1/init/locations")

    assert resp.status_code == 200
    location_ids = {loc["location_id"] for loc in resp.json()}
    assert {"home", "projects"} <= location_ids


def test_default_location_prefers_projects_when_it_exists(api_client: TestClient, fake_home: Path):
    (fake_home / "Projects").mkdir()

    resp = api_client.get("/api/v1/init/locations")

    assert resp.status_code == 200
    locations = {loc["location_id"]: loc for loc in resp.json()}
    assert locations["projects"]["is_default"] is True
    assert locations["home"]["is_default"] is False


def test_default_location_falls_back_to_home(api_client: TestClient, fake_home: Path):
    resp = api_client.get("/api/v1/init/locations")

    assert resp.status_code == 200
    locations = {loc["location_id"]: loc for loc in resp.json()}
    assert locations["home"]["is_default"] is True


def test_locations_endpoint_includes_full_metadata(api_client: TestClient, fake_home: Path):
    resp = api_client.get("/api/v1/init/locations")

    assert resp.status_code == 200
    home = next(loc for loc in resp.json() if loc["location_id"] == "home")
    assert home["display_path"] == "~"
    assert home["exists"] is True
    assert isinstance(home["writable"], bool)
    assert str(fake_home) not in home["display_path"]


def test_browse_endpoint_returns_child_directories(api_client: TestClient, fake_home: Path):
    (fake_home / "subdir").mkdir()
    (fake_home / "file.txt").write_text("hi", encoding="utf-8")

    resp = api_client.get("/api/v1/init/browse", params={"location_id": "home"})

    assert resp.status_code == 200
    body = resp.json()
    assert [e["name"] for e in body["entries"]] == ["subdir"]


def test_browse_endpoint_rejects_traversal_with_400(api_client: TestClient, fake_home: Path):
    resp = api_client.get("/api/v1/init/browse", params={"location_id": "home", "relative_path": ".."})

    assert resp.status_code == 400


def test_browse_endpoint_unknown_location_returns_404(api_client: TestClient, fake_home: Path):
    resp = api_client.get("/api/v1/init/browse", params={"location_id": "bogus"})

    assert resp.status_code == 404
