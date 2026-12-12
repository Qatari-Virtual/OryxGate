"""In-memory sliding-window counter for failed sign-ins (single process)."""

import time
from collections import deque

WINDOW_SECONDS = 900
_MAX_KEYS = 10_000


class FailureLimiter:
    def __init__(self) -> None:
        self._failures: dict[str, deque[float]] = {}

    def retry_after(self, key: str, limit: int) -> int:
        """Return seconds to wait when the key has reached its limit, else 0."""
        entries = self._failures.get(key)
        if entries is None:
            return 0
        now = time.monotonic()
        while entries and now - entries[0] >= WINDOW_SECONDS:
            entries.popleft()
        if not entries:
            del self._failures[key]
            return 0
        if len(entries) < limit:
            return 0
        return int(WINDOW_SECONDS - (now - entries[0])) + 1

    def record(self, key: str) -> None:
        if key not in self._failures and len(self._failures) >= _MAX_KEYS:
            self._failures.pop(next(iter(self._failures)))
        self._failures.setdefault(key, deque(maxlen=100)).append(time.monotonic())

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)
