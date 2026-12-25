"""Single-owner background lease keeper for one claimed WorkerPackage."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event, Lock, Thread

from aigineering.app.results import AppResult, Outcome


def default_renewal_interval(lease_seconds: int) -> float:
    """Return a bounded background renewal interval for *lease_seconds*."""
    return max(0.05, min(10.0, lease_seconds / 3.0))


class ClaimLeaseKeeper:
    """Run at most one background renewal thread for a single ClaimHandle."""

    def __init__(
        self,
        *,
        renew_fn: Callable[[], AppResult],
        lease_seconds: int,
        interval: float | None = None,
        stop_timeout: float | None = None,
        on_lease_lost: Callable[[AppResult], None] | None = None,
        on_lease_renewed: Callable[[AppResult], None] | None = None,
    ) -> None:
        if interval is not None and (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or interval <= 0
        ):
            raise ValueError("renewal_interval must be a positive number")
        if stop_timeout is not None and (
            isinstance(stop_timeout, bool)
            or not isinstance(stop_timeout, (int, float))
            or stop_timeout <= 0
        ):
            raise ValueError("stop_timeout must be a positive number")
        self._renew_fn = renew_fn
        self._interval = (
            float(interval)
            if interval is not None
            else default_renewal_interval(lease_seconds)
        )
        self._stop_timeout = (
            float(stop_timeout)
            if stop_timeout is not None
            else max(1.0, self._interval * 2.0)
        )
        self._on_lease_lost = on_lease_lost
        self._on_lease_renewed = on_lease_renewed
        self._lock = Lock()
        self._stop = Event()
        self._lost = Event()
        self._thread: Thread | None = None
        self._closed = False
        self._lost_result: AppResult | None = None

    @property
    def interval(self) -> float:
        return self._interval

    @property
    def stop_timeout(self) -> float:
        return self._stop_timeout

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    @property
    def lost_event(self) -> Event:
        return self._lost

    @property
    def lost_result(self) -> AppResult | None:
        with self._lock:
            return self._lost_result

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def start(
        self, *, on_lease_lost: Callable[[AppResult], None] | None = None
    ) -> bool:
        """Start the sole renewal thread once. Returns False if not started."""
        with self._lock:
            if self._closed or self._lost.is_set() or self._thread is not None:
                return False
            if on_lease_lost is not None:
                self._on_lease_lost = on_lease_lost
            thread = Thread(
                target=self._run,
                name="aig-claim-lease-keeper",
                daemon=True,
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self, timeout: float | None = None) -> bool:
        """Signal stop and wait up to *timeout*. False means thread may still run."""
        with self._lock:
            self._closed = True
            self._stop.set()
            thread = self._thread
        if thread is None:
            return True
        from threading import current_thread

        if current_thread() is thread:
            return False
        wait_timeout = self._stop_timeout if timeout is None else float(timeout)
        thread.join(timeout=wait_timeout)
        return not thread.is_alive()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                result = self._renew_fn()
            except Exception:
                result = AppResult(
                    Outcome.UNKNOWN_ERROR,
                    error_code="result_unknown",
                    message="Claim renewal result is unknown",
                )
            if result.outcome in (Outcome.COMMITTED, Outcome.PENDING_RELAY):
                if self._on_lease_renewed is not None:
                    try:
                        self._on_lease_renewed(result)
                    except Exception:
                        pass
                continue
            with self._lock:
                if self._lost_result is None:
                    self._lost_result = result
                self._lost.set()
                callback = self._on_lease_lost
            if callback is not None:
                try:
                    callback(result)
                except Exception:
                    pass
            return
