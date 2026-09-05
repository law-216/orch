from __future__ import annotations

import threading
import time
import uuid

from orch.background_ops import is_active, start_background_op


def _unique_key() -> str:
    return uuid.uuid4().hex


def _wait_until(predicate, *, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_is_active_false_before_submission():
    assert is_active(_unique_key()) is False


def test_is_active_true_while_running_then_false_after_completion():
    key = _unique_key()
    release = threading.Event()
    started = threading.Event()

    def work() -> None:
        started.set()
        release.wait(timeout=2.0)

    start_background_op(key, work)
    assert started.wait(timeout=2.0)
    assert is_active(key) is True

    release.set()
    assert _wait_until(lambda: is_active(key) is False)


def test_fn_result_is_visible_via_side_effect():
    key = _unique_key()
    result: list[str] = []

    start_background_op(key, lambda: result.append("done"))

    assert _wait_until(lambda: result == ["done"])
    assert is_active(key) is False


def test_exception_in_fn_does_not_propagate_and_clears_tracking():
    key = _unique_key()

    def failing() -> None:
        raise RuntimeError("boom")

    start_background_op(key, failing)

    assert _wait_until(lambda: is_active(key) is False)


def test_resubmitting_same_key_tracks_the_new_operation():
    key = _unique_key()
    first_release = threading.Event()
    first_started = threading.Event()

    def first() -> None:
        first_started.set()
        first_release.wait(timeout=2.0)

    start_background_op(key, first)
    assert first_started.wait(timeout=2.0)
    assert is_active(key) is True

    second_done = threading.Event()
    start_background_op(key, second_done.set)

    assert _wait_until(second_done.is_set)
    first_release.set()
