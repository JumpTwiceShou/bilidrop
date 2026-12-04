from __future__ import annotations

import threading
import time
from dataclasses import dataclass


TASK_API_GROUP = "task-api"


@dataclass(frozen=True, slots=True)
class RequestPermit:
    operation: str
    group: str
    sequence: int


class AccountRequestCoordinator:
    """Coordinate account-owned requests across GUI and runtime threads."""

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.Lock())
        self._active_groups: dict[str, RequestPermit] = {}
        self._cooldown_until: dict[str, float] = {}
        self._sequence = 0

    def try_begin(
        self,
        operation: str,
        *,
        group: str | None = None,
        now: float | None = None,
    ) -> RequestPermit | None:
        with self._condition:
            current = time.monotonic() if now is None else now
            return self._try_begin_locked(operation, group or operation, current)

    def _try_begin_locked(self, operation: str, group: str, now: float) -> RequestPermit | None:
        if group in self._active_groups or now < self._cooldown_until.get(group, 0.0):
            return None
        self._sequence += 1
        permit = RequestPermit(operation, group, self._sequence)
        self._active_groups[group] = permit
        self._cooldown_until.pop(group, None)
        return permit

    def finish(
        self,
        permit: RequestPermit,
        *,
        cooldown_seconds: float = 0.0,
        now: float | None = None,
    ) -> None:
        current = time.monotonic() if now is None else now
        with self._condition:
            if self._active_groups.get(permit.group) is not permit:
                return
            self._active_groups.pop(permit.group, None)
            if cooldown_seconds > 0:
                self._cooldown_until[permit.group] = max(
                    self._cooldown_until.get(permit.group, 0.0),
                    current + cooldown_seconds,
                )
            self._condition.notify_all()

    def cooldown_remaining(
        self,
        group: str,
        *,
        now: float | None = None,
    ) -> float:
        current = time.monotonic() if now is None else now
        with self._condition:
            return max(0.0, self._cooldown_until.get(group, 0.0) - current)

    def acquire(
        self,
        operation: str,
        *,
        group: str | None = None,
        timeout_seconds: float = 10.0,
    ) -> RequestPermit | None:
        group = group or operation
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            while True:
                now = time.monotonic()
                permit = self._try_begin_locked(operation, group, now)
                if permit is not None:
                    return permit
                remaining = deadline - now
                if remaining <= 0:
                    return None
                cooldown = self._cooldown_until.get(group, 0.0) - now
                self._condition.wait(min(remaining, cooldown) if cooldown > 0 else remaining)
                if time.monotonic() >= deadline:
                    return None

    def is_active(self, group: str) -> bool:
        with self._condition:
            return group in self._active_groups


def looks_rate_limited(error: BaseException | str) -> bool:
    detail = str(error).casefold()
    return any(
        marker in detail
        for marker in ("限频", "频繁", "rate limit", "too many requests")
    )
