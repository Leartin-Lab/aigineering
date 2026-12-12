"""Optional relay delivery over local SQLite operations."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from threading import Lock
from time import monotonic

from aigineering.local_collaboration import LocalCollaborationService
from aigineering.redis_collaboration import RedisCollaborationUnavailable


_notice = ContextVar("relay_notice", default=None)


@contextmanager
def observe_relay():
    """Share a request-local notice with synchronous HTTP and CLI handlers."""
    notice = {}
    token = _notice.set(notice)
    try:
        yield notice
    finally:
        _notice.reset(token)


def pending_notice(revision, /, **identifiers):
    notice = _notice.get()
    if notice is not None:
        if identifiers:
            notice.clear()  # Never combine IDs from different submissions.
        notice.update(
            event="relay_pending", reason="redis_unavailable", revision=revision
        )
        notice.update(identifiers)


def _unreachable(error):
    if error.reason != "redis_unavailable":
        return False
    cause = error.__cause__
    if isinstance(cause, (ConnectionError, TimeoutError)):
        return True
    if isinstance(cause, RuntimeError) and isinstance(cause.__cause__, ImportError):
        return cause.__cause__.name == "redis"
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    # Authentication and authorization failures subclass RedisConnectionError.
    return type(cause) in (RedisConnectionError, RedisTimeoutError)


class _RetryWindow:
    """Throttle repeated connection attempts. Holds no domain or task state."""

    def __init__(self):
        self.deadline = 0.0
        self.lock = Lock()

    def attempt(self, operation):
        with self.lock:
            if monotonic() < self.deadline:
                return False
        try:
            return operation()
        except RedisCollaborationUnavailable as exc:
            if not _unreachable(exc):
                raise
            with self.lock:
                self.deadline = monotonic() + 2.0
            return False


@lru_cache(maxsize=8)
def retry_window(endpoint):
    return _RetryWindow()


class AutoCollaborationService(LocalCollaborationService):
    """Keep local reads and wakeups available while the optional relay is down."""

    def __init__(self, store, window, connect):
        super().__init__(store)
        self._window = window
        self._connect = connect

    def sync(self):
        result = self._window.attempt(lambda: self._connect().sync())
        if result is False:
            pending_notice(self._store.get_runtime_revision())
        return result
