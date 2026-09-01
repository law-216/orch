from pathlib import Path

import yaml


def test_paid_fallback_disabled_by_default():
    config_path = Path(__file__).resolve().parent.parent / "config" / "global.yaml"
    with config_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    billing = config["billing"]
    assert billing["subscription_only"] is True
    assert billing["allow_paid_fallback"] is False
    assert billing["on_usage_limit"] == "wait_and_resume"
