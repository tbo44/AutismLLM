"""Bounded, process-local timeout counters. Never accept request content."""

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import monotonic


CAUSES = ("provider", "queue", "knowledge_base")
WINDOW_SECONDS = 900
_lock = Lock()
# One aggregate per second, not one retained record per question.
_buckets = deque(maxlen=WINDOW_SECONDS + 1)
current_chat = ContextVar("timeout_tracking_chat", default=None)


def _record(cause):
    if cause not in CAUSES:
        raise ValueError("Unknown timeout cause")
    with _lock:
        second = int(monotonic())
        if not _buckets or _buckets[-1][0] != second:
            _buckets.append((second, Counter()))
        _buckets[-1][1][cause] += 1


def snapshot():
    """Read aggregates only; never acquire the worker or contact the provider."""
    with _lock:
        cutoff = int(monotonic()) - WINDOW_SECONDS
        while _buckets and _buckets[0][0] <= cutoff:
            _buckets.popleft()
        counts = dict.fromkeys(CAUSES, 0)
        for _, bucket in _buckets:
            for cause in CAUSES:
                counts[cause] += bucket[cause]
    return {"window_seconds": WINDOW_SECONDS, "counts": counts, "total": sum(counts.values()),
            "scope": "serving_process", "resets_on_restart": True}


class ChatTimeoutState:
    """Shared by the waiting route and worker; count an expired chat only once."""

    def __init__(self):
        self._lock = Lock()
        self._cause = "queue"
        self._recorded = False

    def phase(self, cause):
        if cause not in CAUSES:
            raise ValueError("Unknown timeout cause")
        with self._lock:
            self._cause = cause

    def record(self):
        with self._lock:
            if not self._recorded:
                _record(self._cause)
                self._recorded = True


@contextmanager
def provider_work():
    state = current_chat.get()
    if state is not None:
        state.phase("provider")
    try:
        yield
    finally:
        if state is not None:
            state.phase("knowledge_base")


def record_provider_timeout():
    state = current_chat.get()
    if state is None:
        _record("provider")
    else:
        state.record()
