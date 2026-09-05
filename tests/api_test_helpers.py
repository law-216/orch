"""Shared fixtures/helpers for `tests/test_api_*.py` -- NOT a test module
itself (no `test_` prefix, so pytest never collects it directly), mirroring
how `tests/test_executor.py`/`tests/test_roadmap_orchestrator.py` already
export reusable fixtures/fakes for other test files to import directly.

Every API test module should start with `pytest.importorskip("fastapi")`
so the full suite stays green for a `pip install -e ".[dev]"` checkout that
never installed the optional `ui` extra.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from pathlib import Path  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from orch.api.app import create_app  # noqa: E402
from orch.project_registry import ProjectRegistry, RegisteredProject  # noqa: E402

from tests.test_executor import _initialize  # noqa: E402
from tests.test_executor import project_root as project_root  # noqa: E402,F401 -- re-exported fixture
from tests.test_executor import registry as registry  # noqa: E402,F401 -- re-exported fixture


@pytest.fixture
def api_client(registry: ProjectRegistry) -> TestClient:
    app = create_app(registry=registry)
    return TestClient(app)


def register_project(project_root: Path, registry: ProjectRegistry) -> RegisteredProject:
    """Initialize (writes `.orch/`) AND register `project_root`, returning
    the resulting `RegisteredProject` (with its stable `project_id`) -- the
    identifier every API test uses in place of a raw filesystem path.
    """
    _initialize(project_root, registry)
    record = registry.find_by_root(project_root)
    assert record is not None
    return record
