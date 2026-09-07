from __future__ import annotations

import orch.launcher as launcher


def test_main_delegates_to_cli_ui(monkeypatch):
    calls: list[list[str]] = []

    def fake_cli_main(argv):
        calls.append(argv)
        return 0

    monkeypatch.setattr("orch.cli.main", fake_cli_main)

    exit_code = launcher.main()

    assert exit_code == 0
    assert calls == [["ui"]]


def test_main_surfaces_unexpected_exception_via_message_box_not_a_crash(monkeypatch):
    def fake_cli_main(argv):
        raise RuntimeError("boom")

    shown: list[str] = []
    monkeypatch.setattr("orch.cli.main", fake_cli_main)
    monkeypatch.setattr(launcher, "_show_error", lambda message: shown.append(message))

    exit_code = launcher.main()

    assert exit_code == 1
    assert shown and "boom" in shown[0]


def test_main_reraises_system_exit(monkeypatch):
    def fake_cli_main(argv):
        raise SystemExit(3)

    monkeypatch.setattr("orch.cli.main", fake_cli_main)

    try:
        launcher.main()
    except SystemExit as exc:
        assert exc.code == 3
    else:
        raise AssertionError("expected SystemExit to propagate")
