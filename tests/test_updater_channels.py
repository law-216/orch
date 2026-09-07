"""Maps to this milestone's testing list M-O: beta/stable/dev channel
eligibility policy, project content cannot change the channel preference,
default channel is stable."""

from __future__ import annotations

from pathlib import Path

import pytest

from orch.updater.channels import DEFAULT_CHANNEL, UpdateChannel, is_manifest_eligible
from orch.updater.preferences import default_preferences, load_preferences


@pytest.mark.parametrize(
    "user_channel, manifest_channel, expected",
    [
        (UpdateChannel.STABLE, UpdateChannel.STABLE, True),
        (UpdateChannel.STABLE, UpdateChannel.BETA, False),
        (UpdateChannel.STABLE, UpdateChannel.DEV, False),
        (UpdateChannel.BETA, UpdateChannel.STABLE, True),
        (UpdateChannel.BETA, UpdateChannel.BETA, True),
        (UpdateChannel.BETA, UpdateChannel.DEV, False),
        (UpdateChannel.DEV, UpdateChannel.STABLE, True),
        (UpdateChannel.DEV, UpdateChannel.BETA, True),
        (UpdateChannel.DEV, UpdateChannel.DEV, True),
    ],
)
def test_m_channel_eligibility_matrix(user_channel, manifest_channel, expected):
    assert is_manifest_eligible(user_channel=user_channel, manifest_channel=manifest_channel) is expected


def test_o_default_channel_is_stable():
    assert DEFAULT_CHANNEL == UpdateChannel.STABLE
    assert default_preferences().channel == UpdateChannel.STABLE


def test_n_project_content_cannot_change_channel(tmp_path: Path):
    """Writing a preferences-shaped file under a PROJECT's `.orch/`
    directory must have zero effect on the resolved channel -- the
    updater only ever reads from the path explicitly passed to it (the
    trusted ORCH_HOME location), never from anything under a project
    root."""
    project_orch_dir = tmp_path / "my-project" / ".orch"
    project_orch_dir.mkdir(parents=True)
    fake_project_prefs = project_orch_dir / "update-preferences.json"
    fake_project_prefs.write_text('{"schema_version": 1, "channel": "dev"}', encoding="utf-8")

    # The real, trusted preferences path is a SEPARATE file the updater was
    # never told about the project's -- loading it (a fresh ORCH_HOME
    # location) is unaffected by the project file's existence/content.
    real_prefs_path = tmp_path / "orch-home" / "update-preferences.json"
    preferences = load_preferences(real_prefs_path)

    assert preferences.channel == UpdateChannel.STABLE
    # The project file itself is untouched -- this module never reads it.
    assert fake_project_prefs.read_text(encoding="utf-8") == '{"schema_version": 1, "channel": "dev"}'
