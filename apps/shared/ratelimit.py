"""Limiteur de débit en mémoire (fenêtre glissante). Un seul worker : pas besoin de Redis."""
from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    def __init__(self, limit: int, window_seconds: float):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> bool:
        """Enregistre un essai. Retourne False si la limite est dépassée."""
        now = time.monotonic() if now is None else now
        with self._lock:
            if len(self._hits) > 50_000:  # garde-fou mémoire
                self._hits = {k: q for k, q in self._hits.items() if q and now - q[-1] < self.window}
            queue = self._hits.setdefault(key, deque())
            while queue and now - queue[0] >= self.window:
                queue.popleft()
            if len(queue) >= self.limit:
                return False
            queue.append(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)
