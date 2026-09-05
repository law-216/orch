from __future__ import annotations

from pathlib import Path

import pytest

from orch.errors import InitSessionCorruptionError, InitSessionNotFoundError
from orch.init_session_state import (
    delete_init_session,
    init_sessions_dir,
    load_init_session,
    save_init_session,
)
from orch.project_analysis import ProjectAnalysis
from orch.project_init_session import (
    CREATION_MODE_EXISTING_FOLDER,
    InitSession,
    InitSessionStage,
    new_init_session_id,
)
from orch.project_profile import HumanAnswer, build_project_profile


@pytest.fixture(autouse=True)
def orch_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "orch-home"
    monkeypatch.setenv("ORCH_HOME", str(home))
    return home


def _analysis(**overrides) -> ProjectAnalysis:
    defaults = dict(purpose="Do a thing.", project_type="cli", questions=("What entry point?",))
    defaults.update(overrides)
    return ProjectAnalysis(**defaults)


def _session(project_root: Path, **overrides) -> InitSession:
    defaults = dict(
        session_id=new_init_session_id(),
        project_root=str(project_root),
        creation_mode=CREATION_MODE_EXISTING_FOLDER,
        stage=InitSessionStage.QUESTIONS,
    )
    defaults.update(overrides)
    return InitSession(**defaults)


# ---------------------------------------------------------------------------
# to_dict / from_dict round trip
# ---------------------------------------------------------------------------


def test_round_trip_minimal_session(tmp_path: Path):
    session = _session(tmp_path)

    restored = InitSession.from_dict(session.to_dict())

    assert restored == session


def test_round_trip_with_analysis_and_answers(tmp_path: Path):
    session = _session(
        tmp_path,
        stage=InitSessionStage.RECONCILING,
        analyzer_name="claude",
        analysis=_analysis(),
        questions=("What entry point?",),
        current_question_index=1,
        answers=(HumanAnswer(question="What entry point?", answer="main.py", skipped=False, answered_at="t"),),
        reconciled_analysis=_analysis(purpose="Revised purpose."),
    )

    restored = InitSession.from_dict(session.to_dict())

    assert restored == session
    assert restored.analysis.purpose == "Do a thing."
    assert restored.reconciled_analysis.purpose == "Revised purpose."


def test_round_trip_with_profile_draft(tmp_path: Path):
    profile = build_project_profile(
        project_name="myproject",
        project_root=str(tmp_path),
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
        human_answers=(),
        analysis_uncertainties=(),
        analysis_warnings=(),
        snapshot_warnings=(),
        analyzer_name="claude",
        analysis_confidence="high",
    )
    session = _session(tmp_path, stage=InitSessionStage.PROFILE_REVIEW, profile_draft=profile)

    restored = InitSession.from_dict(session.to_dict())

    assert restored.profile_draft.project_name == "myproject"
    assert restored.profile_draft.test_commands == ("pytest",)


def test_from_dict_rejects_non_mapping():
    with pytest.raises(InitSessionCorruptionError):
        InitSession.from_dict("not a dict")


def test_from_dict_rejects_unknown_creation_mode(tmp_path: Path):
    data = _session(tmp_path).to_dict()
    data["creation_mode"] = "bogus"
    with pytest.raises(InitSessionCorruptionError):
        InitSession.from_dict(data)


def test_from_dict_rejects_missing_required_field(tmp_path: Path):
    data = _session(tmp_path).to_dict()
    del data["session_id"]
    with pytest.raises(InitSessionCorruptionError):
        InitSession.from_dict(data)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_save_and_load_init_session(tmp_path: Path, orch_home: Path):
    session = _session(tmp_path)

    path = save_init_session(session)

    assert path == init_sessions_dir() / f"{session.session_id}.json"
    loaded = load_init_session(session.session_id)
    assert loaded == session


def test_load_missing_session_raises_not_found(orch_home: Path):
    with pytest.raises(InitSessionNotFoundError):
        load_init_session(new_init_session_id())


@pytest.mark.parametrize("bad_id", ["", ".", "..", "a/b", "a\\b"])
def test_load_rejects_unsafe_ids(orch_home: Path, bad_id: str):
    with pytest.raises(InitSessionNotFoundError):
        load_init_session(bad_id)


def test_corrupt_session_file_raises(tmp_path: Path, orch_home: Path):
    session = _session(tmp_path)
    save_init_session(session)
    path = init_sessions_dir() / f"{session.session_id}.json"
    path.write_text("not json", encoding="utf-8")

    with pytest.raises(InitSessionCorruptionError):
        load_init_session(session.session_id)


def test_save_is_atomic_no_leftover_tmp_file(tmp_path: Path, orch_home: Path):
    session = _session(tmp_path)
    save_init_session(session)

    tmp_files = list(init_sessions_dir().glob("*.tmp"))
    assert tmp_files == []


def test_delete_init_session_removes_file(tmp_path: Path, orch_home: Path):
    session = _session(tmp_path)
    save_init_session(session)

    delete_init_session(session.session_id)

    with pytest.raises(InitSessionNotFoundError):
        load_init_session(session.session_id)


def test_delete_init_session_is_safe_when_missing(orch_home: Path):
    delete_init_session(new_init_session_id())
