import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    """Sliding window, in memory. Fine for one server process."""

    def __init__(self, clock=time.monotonic):
        self.hits, self.clock, self.lock = defaultdict(deque), clock, threading.Lock()

    def allow(self, key: str, limit: int, window: float) -> bool:
        with self.lock:
            now, q = self.clock(), self.hits[key]
            while q and now - q[0] > window:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True
