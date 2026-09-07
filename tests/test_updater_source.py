"""Maps to this milestone's testing list P-R: manifest-supplied path can
never escape the staging directory (covered end-to-end in
test_updater_staging.py, since path safety is staging's job, not
source's), HttpsUpdateSource requires https://, and a test source is a
distinct class the production factory never constructs."""

from __future__ import annotations

import pytest

from orch.api.deps import get_update_source
from orch.updater.source import HttpsUpdateSource


def test_q_https_source_accepts_https_url():
    source = HttpsUpdateSource("https://updates.example.test")
    assert source.base_url == "https://updates.example.test"


def test_q_https_source_rejects_http_url():
    with pytest.raises(ValueError):
        HttpsUpdateSource("http://updates.example.test")


def test_q_https_source_rejects_file_url():
    with pytest.raises(ValueError):
        HttpsUpdateSource("file:///etc/passwd")


def test_q_download_artifact_refuses_non_https_url(tmp_path):
    from orch.updater.source import UpdateSourceError

    source = HttpsUpdateSource("https://updates.example.test")
    with pytest.raises(UpdateSourceError):
        source.download_artifact("http://evil.example.test/x.exe", dest=tmp_path / "x", expected_size=10)


def test_r_production_factory_always_returns_an_https_source():
    """`get_update_source` -- the ONE factory production code paths use --
    always returns a real `HttpsUpdateSource`, never a test/local source.
    Tests reach a different source only by overriding this dependency
    explicitly (see `orch.api.app.create_app`'s `update_source` param) --
    never through any production configuration knob.
    """
    source = get_update_source()
    assert isinstance(source, HttpsUpdateSource)
    assert source.base_url.startswith("https://")
