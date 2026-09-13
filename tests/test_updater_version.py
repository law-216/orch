"""Maps to this milestone's testing list I-L: older-version rejected,
same-version = no update, newer available, 0.1.10 > 0.1.9 ordering."""

from __future__ import annotations

import pytest

pytest.importorskip("packaging")

from orch.updater.version import InvalidVersionError, is_strictly_newer, parse_version  # noqa: E402


def test_i_older_version_is_not_newer():
    assert is_strictly_newer("0.1.0", than="0.2.0") is False


def test_j_same_version_is_not_newer():
    assert is_strictly_newer("0.1.0", than="0.1.0") is False


def test_k_newer_version_is_newer():
    assert is_strictly_newer("0.2.0", than="0.1.0") is True


def test_l_correct_numeric_ordering_not_lexicographic():
    assert is_strictly_newer("0.1.10", than="0.1.9") is True
    assert is_strictly_newer("0.1.9", than="0.1.10") is False


def test_prerelease_orders_below_final_release_for_same_target_version():
    assert is_strictly_newer("0.2.0", than="0.2.0b1") is True
    assert is_strictly_newer("0.2.0b1", than="0.2.0") is False


def test_dev_release_orders_below_prerelease_for_same_target_version():
    assert is_strictly_newer("0.2.0b1", than="0.2.0.dev1") is True


def test_invalid_version_string_raises_controlled_error():
    with pytest.raises(InvalidVersionError):
        parse_version("not-a-version-at-all!!")


def test_invalid_version_never_silently_treated_as_newer_or_older():
    with pytest.raises(InvalidVersionError):
        is_strictly_newer("garbage", than="0.1.0")
    with pytest.raises(InvalidVersionError):
        is_strictly_newer("0.2.0", than="garbage")


# ---------------------------------------------------------------------------
# The real 0.1.1 (manual bootstrap) -> 0.1.2 (first pipeline-delivered
# release) transition -- pinned with the actual literal version strings
# rather than only generic numbers, since this is the exact pair an
# installed 0.1.1 client and a real published 0.1.2 manifest will compare.
# ---------------------------------------------------------------------------


def test_0_1_2_is_strictly_newer_than_0_1_1():
    assert is_strictly_newer("0.1.2", than="0.1.1") is True


def test_0_1_1_is_never_newer_than_0_1_2():
    """An installed 0.1.2 must never be offered 0.1.1 as an 'update'."""
    assert is_strictly_newer("0.1.1", than="0.1.2") is False
