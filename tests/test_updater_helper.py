"""Maps to this milestone's testing list AE-AI: the updater helper only
accepts a staged artifact it independently re-verifies, waits for Orch's
process exit before running the installer, handles a non-zero installer
exit truthfully, relaunches exactly once on success, and never reports a
relaunch failure as an install failure.

No real subprocess/installer is ever launched here -- `subprocess.run`/
`subprocess.Popen` and the HTTP calls are monkeypatched at the module
level `orch.updater.helper` imports them under.
"""

from __future__ import annotations

import urllib.error
from pathlib import Path

import pytest

from orch.updater.helper import HelperArgs, build_helper_argv, run_update
from orch.updater.state import UpdateStatus, read_state

from tests.updater_test_support import sha256_hex


class _FakeCompletedProcess:
    def __init__(self, returncode: int) -> None:
        self.returncode = returncode


@pytest.fixture
def staged_installer(tmp_path: Path) -> Path:
    path = tmp_path / "OrchSetup.exe"
    path.write_bytes(b"fake installer bytes")
    return path


def _args(tmp_path: Path, staged_installer: Path, **overrides) -> HelperArgs:
    data = dict(
        installer_path=staged_installer,
        expected_sha256=sha256_hex(staged_installer.read_bytes()),
        expected_size=staged_installer.stat().st_size,
        install_dir=tmp_path / "install",
        bind_host="127.0.0.1",
        port=8765,
        control_id="secret-control-id",
        log_path=tmp_path / "install.log",
        state_path=tmp_path / "update-state.json",
    )
    data.update(overrides)
    return HelperArgs(**data)


def test_ae_helper_refuses_a_tampered_staged_artifact(tmp_path, staged_installer, monkeypatch):
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: True)
    ran_installer = []
    monkeypatch.setattr("orch.updater.helper.subprocess.run", lambda *a, **k: ran_installer.append(True))

    args = _args(tmp_path, staged_installer, expected_sha256="0" * 64)  # wrong hash
    record = run_update(args)

    assert record.status == UpdateStatus.FAILED
    assert "re-verified" in record.failure_reason
    assert ran_installer == []  # installer NEVER launched


def test_af_helper_waits_for_process_exit_before_running_installer(tmp_path, staged_installer, monkeypatch):
    calls = []
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: calls.append("shutdown"))

    def fake_wait(**kwargs):
        calls.append("wait")
        return True

    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", fake_wait)

    def fake_run(argv, timeout):
        calls.append("installer")
        return _FakeCompletedProcess(0)

    monkeypatch.setattr("orch.updater.helper.subprocess.run", fake_run)
    monkeypatch.setattr("orch.updater.helper._relaunch", lambda install_dir: True)

    run_update(_args(tmp_path, staged_installer))

    assert calls == ["shutdown", "wait", "installer"]


def test_af_helper_fails_if_process_never_exits(tmp_path, staged_installer, monkeypatch):
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: False)
    ran_installer = []
    monkeypatch.setattr("orch.updater.helper.subprocess.run", lambda *a, **k: ran_installer.append(True))

    record = run_update(_args(tmp_path, staged_installer))

    assert record.status == UpdateStatus.FAILED
    assert "did not exit" in record.failure_reason
    assert ran_installer == []


def test_ag_nonzero_installer_exit_is_handled_truthfully(tmp_path, staged_installer, monkeypatch):
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: True)
    monkeypatch.setattr("orch.updater.helper.subprocess.run", lambda *a, **k: _FakeCompletedProcess(1))
    relaunch_calls = []
    monkeypatch.setattr("orch.updater.helper._relaunch", lambda install_dir: relaunch_calls.append(install_dir) or True)

    record = run_update(_args(tmp_path, staged_installer))

    assert record.status == UpdateStatus.FAILED
    assert "exited with code 1" in record.failure_reason
    assert relaunch_calls == []  # never relaunches on a failed install


def test_ah_successful_install_triggers_exactly_one_relaunch(tmp_path, staged_installer, monkeypatch):
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: True)
    monkeypatch.setattr("orch.updater.helper.subprocess.run", lambda *a, **k: _FakeCompletedProcess(0))
    relaunch_calls = []
    monkeypatch.setattr("orch.updater.helper._relaunch", lambda install_dir: relaunch_calls.append(install_dir) or True)

    record = run_update(_args(tmp_path, staged_installer))

    assert len(relaunch_calls) == 1
    assert record.status == UpdateStatus.IDLE
    assert record.failure_reason is None


def test_ai_relaunch_failure_after_genuine_success_is_not_reported_as_failure(tmp_path, staged_installer, monkeypatch):
    """AI: a relaunch failure must never overwrite a genuinely successful
    install as FAILED -- the install itself succeeded; only the automatic
    restart could not happen."""
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: True)
    monkeypatch.setattr("orch.updater.helper.subprocess.run", lambda *a, **k: _FakeCompletedProcess(0))
    monkeypatch.setattr("orch.updater.helper._relaunch", lambda install_dir: False)  # relaunch fails

    record = run_update(_args(tmp_path, staged_installer))

    assert record.status == UpdateStatus.RESTART_PENDING  # NOT FAILED
    assert "could not be relaunched automatically" in record.failure_reason


def test_helper_refuses_when_shutdown_request_is_unreachable(tmp_path, staged_installer, monkeypatch):
    def fake_shutdown(**kwargs):
        raise urllib.error.URLError("connection refused")

    import orch.updater.helper as helper_module

    def raising_shutdown(**kwargs):
        from orch.updater.helper import HelperFailure

        raise HelperFailure("Could not reach the running Orch instance to request shutdown: test")

    monkeypatch.setattr(helper_module, "_request_graceful_shutdown", raising_shutdown)
    ran = []
    monkeypatch.setattr(helper_module, "subprocess", type("_S", (), {"run": staticmethod(lambda *a, **k: ran.append(True))}))

    record = run_update(_args(tmp_path, staged_installer))

    assert record.status == UpdateStatus.FAILED
    assert ran == []


def test_build_helper_argv_is_a_plain_list_never_a_shell_string(tmp_path, staged_installer):
    argv = build_helper_argv(
        tmp_path / "OrchUpdaterHelper.exe", installer_path=staged_installer, sha256="a" * 64, size=123,
        install_dir=tmp_path, host="127.0.0.1", port=8765, control_id="cid", log_path=tmp_path / "install.log",
    )
    assert isinstance(argv, list)
    assert all(isinstance(part, str) for part in argv)
    assert "--sha256" in argv and "a" * 64 in argv
    assert "--control-id" in argv and "cid" in argv


def test_helper_main_parses_argv_and_reports_failure_status(tmp_path, staged_installer, monkeypatch):
    from orch.updater.helper import main

    # `main()`'s CLI surface has no --state-path flag (HelperArgs.state_path
    # is a test-only seam) -- redirect ORCH_HOME so this never touches a
    # developer's real update-state.json.
    monkeypatch.setenv("ORCH_HOME", str(tmp_path / "orch-home"))
    monkeypatch.setattr("orch.updater.helper._request_graceful_shutdown", lambda **k: None)
    monkeypatch.setattr("orch.updater.helper._wait_for_process_exit", lambda **k: False)

    exit_code = main(
        [
            "--installer", str(staged_installer),
            "--sha256", sha256_hex(staged_installer.read_bytes()),
            "--size", str(staged_installer.stat().st_size),
            "--install-dir", str(tmp_path / "install"),
            "--host", "127.0.0.1",
            "--port", "8765",
            "--control-id", "cid",
            "--log", str(tmp_path / "install.log"),
        ]
    )
    assert exit_code == 1
