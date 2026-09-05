"""Minimal in-process background-operation runner for long AI provider calls.

A FastAPI request handler must never block on a Claude analysis/
reconciliation call that can legitimately take up to the analyzer chain's
full configured timeout (see `orch.project_init.run_project_analysis_with_fallback`).
This module is deliberately the smallest possible thing that lets a route
submit one background call and return immediately: a thread pool plus an
in-memory `key -> Future` map. It is NOT a task queue -- no persistence, no
retry policy, no cross-process visibility, no Redis/Celery.

Callers (see `orch.project_init_session_service`) are responsible for:
  - persisting whatever durable result the background call produces (e.g.
    via `orch.init_session_state.save_init_session`) from WITHIN the
    submitted function itself, and
  - treating "the in-memory tracking for this key is gone" (e.g. after a
    process restart) as "safe to retry", never as "still running forever."

Because tracking is in-memory only, `is_active` always returns `False`
after a process restart, even if the underlying provider call might
theoretically still be in flight -- this is intentional; see the
crash-recovery handling in `orch.project_init_session_service`.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="orch-bg")
_LOCK = threading.Lock()
_ACTIVE: dict[str, Future] = {}
_TOKENS: dict[str, object] = {}


def start_background_op(key: str, fn: Callable[[], None]) -> None:
    """Submit `fn` to run in a background thread, tracked under `key`.

    Replaces any prior tracking for `key`. `fn` takes no arguments and
    returns nothing; it is expected to persist its own result as a side
    effect (e.g. saving an updated `InitSession`). Exceptions raised by
    `fn` are swallowed here -- `fn` itself must catch and record its own
    failures into whatever durable state it is responsible for, since
    nothing is waiting on this call to propagate an exception to.
    """
    token = object()

    def _run() -> None:
        try:
            fn()
        except Exception:
            pass
        finally:
            with _LOCK:
                if _TOKENS.get(key) is token:
                    _ACTIVE.pop(key, None)
                    _TOKENS.pop(key, None)

    with _LOCK:
        _TOKENS[key] = token
        _ACTIVE[key] = _EXECUTOR.submit(_run)


def is_active(key: str) -> bool:
    """Is a background operation for `key` currently tracked as running?

    Only meaningful within one process's lifetime -- see module docstring.
    """
    with _LOCK:
        future = _ACTIVE.get(key)
        return future is not None and not future.done()
