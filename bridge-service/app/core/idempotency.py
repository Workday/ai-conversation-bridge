"""In-process webhook delivery dedup (GitHub issue #60)."""

import threading
import time
from collections import OrderedDict


class IdempotencyStore:
    """Bounded TTL set. claim() is True for a new key, False for a duplicate.

    ponytail: process-local only — extra Cloud Run instances miss each other.
    Upgrade: shared Redis SET NX + TTL when max-instances > 1.
    """

    def __init__(self, ttl_seconds: float = 6 * 3600, max_entries: int = 4096):
        """Store keys until ttl_seconds elapses, evicting oldest beyond max_entries."""
        self._ttl = ttl_seconds
        self._max = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, float] = OrderedDict()
        self._replies: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()

    def claim(self, key: str) -> bool:
        """Return True if this key is new (caller should process), False if duplicate."""
        now = time.monotonic()
        with self._lock:
            self._purge(now)
            expires = self._entries.get(key)
            if expires is not None and expires > now:
                return False
            self._entries[key] = now + self._ttl
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
            return True

    def release(self, key: str) -> None:
        """Drop a claimed key so a failed delivery can be retried."""
        with self._lock:
            self._entries.pop(key, None)

    def save_reply(self, key: str, target: str, text: str) -> None:
        """Keep a prepared reply so a retry can send it without a second orchestrator run.

        The reply is kept for one destination: the same key with another target never finds it.
        The TTL limits how long it can be reused. Memory is freed on the next store call after
        that, not by a timer, so an idle process can hold an undelivered reply for longer.
        """
        with self._lock:
            # Read inside the lock, so replies are stored in expiry order and _purge() can stop early.
            now = time.monotonic()
            self._purge(now)
            self._replies[key, target] = (now + self._ttl, text)
            self._replies.move_to_end((key, target))
            while len(self._replies) > self._max:
                self._replies.popitem(last=False)

    def saved_reply(self, key: str, target: str) -> str | None:
        """Return the reply an earlier attempt prepared for this target, or None. release() keeps it."""
        with self._lock:
            self._purge(time.monotonic())
            saved = self._replies.get((key, target))
            return saved[1] if saved else None

    def drop_reply(self, key: str, target: str) -> None:
        """Forget a prepared reply once it has been delivered."""
        with self._lock:
            self._replies.pop((key, target), None)

    def _purge(self, now: float) -> None:
        """Drop expired keys and replies from the oldest end of each map."""
        while self._entries:
            key, expires = next(iter(self._entries.items()))
            if expires > now:
                break
            del self._entries[key]
        while self._replies:
            key, (expires, _) = next(iter(self._replies.items()))
            if expires > now:
                break
            del self._replies[key]
