from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
import yaml

import orch.cli as cli
from orch.cli import main
from orch.orchestration_session import OrchestrationStatus, new_orchestration_session
from orch.roadmap_loader import roadmap_yaml_path
from orch.roadmap_orchestrator import RoadmapRunView, StageView
from orch.roadmap_state import RoadmapStatus, StageAttempt, StageStatus, new_roadmap_run_state

from tests.test_cli import initialized_project  # noqa: F401 -- reused pytest fixture


def _write_roadmap(project_root: Path, stages: list[dict]) -> None:
    data = {"name": "TaskFlow", "goal": "Build TaskFlow.", "stages": stages}
    path = roadmap_yaml_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _one_stage_roadmap(project_root: Path) -> None:
    _write_roadmap(project_root, [{"id": "only", "title": "Only Stage", "objective": "Do the thing."}])


def _roadmap_state(project_root: Path, **overrides):
    state = new_roadmap_run_state(
        project_name="myproject", project_root=str(project_root), roadmap_name="TaskFlow",
        roadmap_fingerprint_value="fp", original_goal="Build TaskFlow.",
        stage_ids_and_titles=(("only", "Only Stage"),),
    )
    fields = dict(status=RoadmapStatus.PROJECT_COMPLETE, current_stage_index=0)
    fields.update(overrides)
    return dataclasses.replace(state, **fields)


# ---------------------------------------------------------------------------
# orch roadmap validate
# ---------------------------------------------------------------------------


def test_roadmap_validate_valid(initialized_project: Path, capsys):
    _one_stage_roadmap(initialized_project)
    exit_code = main(["roadmap", "validate", str(initialized_project)])
    assert exit_code == cli.EXIT_ROADMAP_VALID
    assert "Only Stage" in capsys.readouterr().out


def test_roadmap_validate_missing_file(initialized_project: Path, capsys):
    exit_code = main(["roadmap", "validate", str(initialized_project)])
    assert exit_code == cli.EXIT_ROADMAP_INVALID
    assert "roadmap.yaml" in capsys.readouterr().err


def test_roadmap_validate_never_raises_orch_error_as_traceback(initialized_project: Path):
    path = roadmap_yaml_path(initialized_project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("name: TaskFlow\ngoal: g\nstages: []\n", encoding="utf-8")
    exit_code = main(["roadmap", "validate", str(initialized_project)])
    assert exit_code == cli.EXIT_ROADMAP_INVALID


# ---------------------------------------------------------------------------
# orch roadmap start
# ---------------------------------------------------------------------------


def test_roadmap_start_passes_through_iteration_flags(initialized_project: Path, monkeypatch):
    captured = {}

    def _fake(target, **k):
        captured.update(k)
        return _roadmap_state(initialized_project)

    monkeypatch.setattr(cli, "start_roadmap_run", _fake)

    exit_code = main(["roadmap", "start", str(initialized_project), "--max-stage-iterations", "7", "--max-total-iterations", "42"])

    assert exit_code == cli.EXIT_ROADMAP_PROJECT_COMPLETE
    assert captured["max_stage_iterations"] == 7
    assert captured["max_total_iterations"] == 42


def test_roadmap_start_project_complete_shows_progress(initialized_project: Path, capsys, monkeypatch):
    monkeypatch.setattr(cli, "start_roadmap_run", lambda target, **k: _roadmap_state(initialized_project))
    exit_code = main(["roadmap", "start", str(initialized_project)])
    assert exit_code == cli.EXIT_ROADMAP_PROJECT_COMPLETE
    out = capsys.readouterr().out
    assert "TaskFlow" in out
    assert "Only Stage" in out


def test_roadmap_start_awaiting_human_input_shows_answer_command(initialized_project: Path, capsys, monkeypatch):
    state = _roadmap_state(
        initialized_project, status=RoadmapStatus.AWAITING_HUMAN_INPUT,
        stages=(dataclasses.replace(_roadmap_state(initialized_project).stages[0], status=StageStatus.WAITING_FOR_HUMAN),),
    )
    monkeypatch.setattr(cli, "start_roadmap_run", lambda target, **k: state)
    exit_code = main(["roadmap", "start", str(initialized_project)])
    assert exit_code == cli.EXIT_ROADMAP_AWAITING_HUMAN_INPUT
    out = capsys.readouterr().out
    assert "orch roadmap answer" in out
    assert "orch roadmap resume" in out


def test_roadmap_start_never_raises_orch_error_as_traceback(initialized_project: Path, monkeypatch):
    from orch.errors import RoadmapNotFoundError

    def _raise(target, **k):
        raise RoadmapNotFoundError("no roadmap")

    monkeypatch.setattr(cli, "start_roadmap_run", _raise)
    exit_code = main(["roadmap", "start", str(initialized_project)])
    assert exit_code == cli.EXIT_GENERAL_ERROR


# ---------------------------------------------------------------------------
# orch roadmap resume
# ---------------------------------------------------------------------------


def test_roadmap_resume_passes_through_run_id_and_override(initialized_project: Path, monkeypatch):
    captured = {}

    def _fake(target, roadmap_run_id, **k):
        captured["roadmap_run_id"] = roadmap_run_id
        captured.update(k)
        return _roadmap_state(initialized_project)

    monkeypatch.setattr(cli, "resume_roadmap_run", _fake)
    exit_code = main(["roadmap", "resume", str(initialized_project), "rr-123", "--max-total-iterations", "99"])

    assert exit_code == cli.EXIT_ROADMAP_PROJECT_COMPLETE
    assert captured["roadmap_run_id"] == "rr-123"
    assert captured["max_total_iterations_override"] == 99


def test_roadmap_resume_refusal_exit_code(initialized_project: Path, monkeypatch):
    from orch.errors import RoadmapFingerprintMismatchError

    def _raise(target, roadmap_run_id, **k):
        raise RoadmapFingerprintMismatchError("changed")

    monkeypatch.setattr(cli, "resume_roadmap_run", _raise)
    exit_code = main(["roadmap", "resume", str(initialized_project), "rr-123"])
    assert exit_code == cli.EXIT_ROADMAP_RESUME_REFUSED


# ---------------------------------------------------------------------------
# orch roadmap answer
# ---------------------------------------------------------------------------


def test_roadmap_answer_records_and_shows_resume_command(initialized_project: Path, capsys, monkeypatch):
    from orch.roadmap_orchestrator import SubmitRoadmapAnswersOutcome

    captured = {}

    def _fake(target, roadmap_run_id, answers):
        captured["roadmap_run_id"] = roadmap_run_id
        captured["answers"] = answers
        return SubmitRoadmapAnswersOutcome(recorded=True, message="Answer(s) recorded. Run 'orch roadmap resume' to continue.")

    monkeypatch.setattr(cli, "submit_roadmap_human_answers", _fake)
    exit_code = main(["roadmap", "answer", str(initialized_project), "rr-123", "--answer", "Use plan B."])

    assert exit_code == cli.EXIT_ROADMAP_ANSWER_RECORDED
    assert captured["roadmap_run_id"] == "rr-123"
    assert captured["answers"] == ["Use plan B."]
    assert "orch roadmap resume" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# orch roadmap status
# ---------------------------------------------------------------------------


def test_roadmap_status_renders_attempt_history(initialized_project: Path, capsys, monkeypatch):
    state = _roadmap_state(initialized_project)
    session = new_orchestration_session(
        project_name="myproject", project_root=str(initialized_project), original_goal="Build TaskFlow.",
    )
    session = dataclasses.replace(session, status=OrchestrationStatus.STAGE_CYCLE_COMPLETE)
    state = dataclasses.replace(
        state,
        stages=(
            dataclasses.replace(
                state.stages[0],
                attempts=(
                    StageAttempt(
                        orchestration_id=session.orchestration_id, attempt_number=1, started_at="t",
                        ended_at="t2", ended_status="stage_cycle_complete", iterations_used=1,
                    ),
                ),
            ),
        ),
    )
    view = RoadmapRunView(state=state, stages=(StageView(record=state.stages[0], sessions=(session,)),))
    monkeypatch.setattr(cli, "describe_roadmap_run", lambda target, roadmap_run_id, **k: view)

    exit_code = main(["roadmap", "status", str(initialized_project), state.roadmap_run_id])
    assert exit_code == cli.EXIT_SUCCESS
    out = capsys.readouterr().out
    assert session.orchestration_id in out
    assert "stage_cycle_complete" in out
