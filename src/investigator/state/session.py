"""In-memory store for per-session DSPy Expert objects.

Replaces the module-level ``experts = {}`` dict that lived at the top of
investigator_server.py.

Eviction (the former "Phase 3 candidate"): the store is bounded by both an
**LRU cap** and a **TTL**, so a long-running engine no longer grows without
limit. An Expert holds pipeline state, so an unbounded dict was a real leak on
a server that never restarts -- see ``docs/operations.md`` ("Memory / OOM"),
whose advice to "restart the engine periodically" was a workaround for exactly
this.

Sweeping is **lazy** (on ``set``), not a background thread: the store is only
touched from request threads, so a daemon sweeper would add a thread and a
shutdown path to manage while buying nothing -- entries can only accumulate on
insert, which is precisely when we sweep.
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from typing import Any


def _env_int(name: str, default: int) -> int:
    """Read a positive int from the environment, falling back on junk/<=0."""
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if value > 0 else default


# Defaults sized for a single-user engine: a few concurrent investigations, and
# an hour of idle before a session is considered abandoned. Both are generous —
# the point is a ceiling, not aggressive reclamation.
DEFAULT_MAX_SESSIONS = 64
DEFAULT_TTL_SECONDS = 3600


class SessionStore:
    """Maps a session/investigation id to a single Expert instance.

    M2 concurrency: guarded by a lock so concurrent Flask requests (each on its
    own event loop/thread under Flask[async]) can't race the shared dict on the
    get-then-set path.

    Bounded by ``max_sessions`` (LRU) and ``ttl_seconds`` (idle expiry). Both
    default from the environment (``INVESTIGATOR_SESSION_MAX`` /
    ``INVESTIGATOR_SESSION_TTL``) so a deployment can tune them without a code
    change -- under gunicorn, env vars are the only configuration surface.
    """

    def __init__(
        self,
        max_sessions: int | None = None,
        ttl_seconds: int | None = None,
        *,
        time_source: Any = time.monotonic,
    ) -> None:
        # monotonic, not wall-clock: a clock step (NTP, DST) must not expire
        # live sessions or make expired ones immortal. Injectable for tests.
        self._now = time_source
        self._max = max_sessions if max_sessions is not None else _env_int(
            "INVESTIGATOR_SESSION_MAX", DEFAULT_MAX_SESSIONS
        )
        self._ttl = ttl_seconds if ttl_seconds is not None else _env_int(
            "INVESTIGATOR_SESSION_TTL", DEFAULT_TTL_SECONDS
        )
        # Ordered newest-last, so the LRU victim is always the first item.
        self._experts: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._lock = threading.Lock()

    # -- internals (callers hold self._lock) --------------------------------

    def _expired(self, stamp: float) -> bool:
        return (self._now() - stamp) >= self._ttl

    def _sweep(self) -> None:
        """Drop TTL-expired entries, then LRU-trim down to the cap."""
        for sid in [s for s, (_, stamp) in self._experts.items() if self._expired(stamp)]:
            del self._experts[sid]
        while len(self._experts) > self._max:
            self._experts.popitem(last=False)   # oldest touch first

    # -- public API ---------------------------------------------------------

    def get(self, session_id: str) -> Any | None:
        with self._lock:
            entry = self._experts.get(session_id)
            if entry is None:
                return None
            expert, stamp = entry
            if self._expired(stamp):
                del self._experts[session_id]
                return None
            # A read is a use: refresh recency + TTL so an active session is
            # never reclaimed out from under a run that is still touching it.
            self._experts[session_id] = (expert, self._now())
            self._experts.move_to_end(session_id)
            return expert

    def set(self, session_id: str, expert: Any) -> None:
        with self._lock:
            self._experts[session_id] = (expert, self._now())
            self._experts.move_to_end(session_id)
            self._sweep()

    def __contains__(self, session_id: str) -> bool:
        # Delegates to get() so an expired entry reads as absent (and is
        # reaped) rather than lingering as a phantom membership.
        return self.get(session_id) is not None

    def __len__(self) -> int:
        with self._lock:
            return len(self._experts)

    def clear(self) -> None:
        with self._lock:
            self._experts.clear()
