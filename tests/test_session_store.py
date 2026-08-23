"""Unit tests for SessionStore eviction (LRU + TTL) and the orchestrator's
refcounted per-session lock registry.

Both guard the same class of bug: a dict keyed by session_id that grew for the
lifetime of the engine process. See docs/operations.md ("Memory / OOM").

The SessionStore half imports only investigator.state, so it stays fast. The
lock-registry half needs the orchestrator (dspy + embedding models, ~12s), so
it skips rather than fails where that import is unavailable.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from investigator.state.session import SessionStore  # noqa: E402


class FakeClock:
    """Injectable monotonic stand-in so TTL tests don't sleep."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


# --- LRU cap ---------------------------------------------------------------

def test_lru_cap_bounds_the_store():
    store = SessionStore(max_sessions=3, ttl_seconds=10_000)
    for i in range(10):
        store.set(f"s{i}", f"expert{i}")
    assert len(store) == 3, "store must not grow past its cap"
    # The three most recent survive; everything older is gone.
    assert store.get("s9") == "expert9"
    assert store.get("s7") == "expert7"
    assert store.get("s6") is None


def test_lru_evicts_least_recently_used_not_oldest_inserted():
    """A session that keeps being read must outlive newer, idle ones."""
    store = SessionStore(max_sessions=2, ttl_seconds=10_000)
    store.set("a", "A")
    store.set("b", "B")
    store.get("a")            # 'a' is now the most recently used
    store.set("c", "C")       # evicts the LRU victim, which is 'b'
    assert store.get("a") == "A"
    assert store.get("c") == "C"
    assert store.get("b") is None


def test_set_refreshes_recency_for_existing_key():
    store = SessionStore(max_sessions=2, ttl_seconds=10_000)
    store.set("a", "A")
    store.set("b", "B")
    store.set("a", "A2")      # re-set must move 'a' to newest, not duplicate
    store.set("c", "C")
    assert len(store) == 2
    assert store.get("a") == "A2"
    assert store.get("b") is None


# --- TTL -------------------------------------------------------------------

def test_ttl_expires_idle_entries():
    # Two stores, because a get() refreshes the TTL (see the test below) and so
    # cannot be used to probe just short of the boundary and then past it.
    def store_aged(seconds: float) -> SessionStore:
        clock = FakeClock()
        s = SessionStore(max_sessions=100, ttl_seconds=60, time_source=clock)
        s.set("s", "expert")
        clock.advance(seconds)
        return s

    assert store_aged(59).get("s") == "expert", "must survive right up to the TTL"
    assert store_aged(61).get("s") is None, "must be gone once the TTL elapses"


def test_read_refreshes_ttl_so_active_sessions_survive():
    """A run that keeps touching its session must never be reclaimed under it."""
    clock = FakeClock()
    store = SessionStore(max_sessions=100, ttl_seconds=60, time_source=clock)
    store.set("s", "expert")
    for _ in range(10):
        clock.advance(30)
        assert store.get("s") == "expert"
    clock.advance(61)
    assert store.get("s") is None


def test_expired_entry_is_reaped_not_merely_hidden():
    clock = FakeClock()
    store = SessionStore(max_sessions=100, ttl_seconds=60, time_source=clock)
    store.set("s", "expert")
    clock.advance(61)
    assert store.get("s") is None
    assert len(store) == 0, "expired entry must be dropped, not left resident"


def test_contains_agrees_with_get_on_expiry():
    clock = FakeClock()
    store = SessionStore(max_sessions=100, ttl_seconds=60, time_source=clock)
    store.set("s", "expert")
    assert "s" in store
    clock.advance(61)
    assert "s" not in store


def test_sweep_drops_expired_entries_on_insert():
    """Expired entries must not squat under the cap and evict live ones."""
    clock = FakeClock()
    store = SessionStore(max_sessions=5, ttl_seconds=60, time_source=clock)
    for i in range(5):
        store.set(f"old{i}", i)
    clock.advance(61)
    store.set("fresh", "F")
    assert len(store) == 1
    assert store.get("fresh") == "F"


# --- behaviour preserved ---------------------------------------------------

def test_basic_get_set_contains_clear_still_work():
    store = SessionStore(max_sessions=10, ttl_seconds=10_000)
    assert store.get("missing") is None
    assert "missing" not in store
    store.set("s", "expert")
    assert store.get("s") == "expert"
    assert "s" in store
    store.clear()
    assert store.get("s") is None
    assert len(store) == 0


def test_env_defaults_are_sane_without_configuration(monkeypatch):
    monkeypatch.delenv("INVESTIGATOR_SESSION_MAX", raising=False)
    monkeypatch.delenv("INVESTIGATOR_SESSION_TTL", raising=False)
    store = SessionStore()
    assert store._max > 0 and store._ttl > 0


def test_junk_env_values_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("INVESTIGATOR_SESSION_MAX", "not-a-number")
    monkeypatch.setenv("INVESTIGATOR_SESSION_TTL", "-5")
    store = SessionStore()
    assert store._max > 0, "junk must not disable the cap"
    assert store._ttl > 0, "a non-positive TTL must not expire everything instantly"


def test_concurrent_set_is_thread_safe_and_respects_cap():
    store = SessionStore(max_sessions=8, ttl_seconds=10_000)

    def hammer(base: int) -> None:
        for i in range(200):
            store.set(f"s{base}-{i}", i)

    threads = [threading.Thread(target=hammer, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(store) <= 8


# --- orchestrator per-session lock refcounting -----------------------------

# The orchestrator import is heavy (dspy + embedding models, ~12s and a large
# RSS), so — following tests/test_stage1_ner.py — skip rather than fail where it
# is unavailable. state_repo=None is fine: these methods touch only the lock
# dicts and their guard.
pytest = __import__("pytest")

try:
    from investigator.pipeline.orchestrator import InvestigationPipeline

    def _LockRegistry():
        return InvestigationPipeline(state_repo=None)

    _ORCHESTRATOR_IMPORT_ERROR = None
except Exception as exc:                    # noqa: BLE001 - reported as a skip
    _LockRegistry = None
    _ORCHESTRATOR_IMPORT_ERROR = exc

pytestmark_orchestrator = pytest.mark.skipif(
    _LockRegistry is None,
    reason=f"orchestrator import unavailable: {_ORCHESTRATOR_IMPORT_ERROR}",
)


@pytestmark_orchestrator
def test_lock_entry_is_released_when_last_user_leaves():
    reg = _LockRegistry()
    reg._acquire_session_lock("s")
    assert len(reg._session_locks) == 1
    reg._release_session_lock("s")
    assert reg._session_locks == {}, "registry must not retain finished sessions"
    assert reg._session_users == {}


@pytestmark_orchestrator
def test_lock_survives_while_a_second_user_still_holds_it():
    """The regression that makes naive cleanup unsafe: dropping the entry while
    another thread still references it would mint a second lock for the same
    session, and two runs would interleave."""
    reg = _LockRegistry()
    first = reg._acquire_session_lock("s")
    second = reg._acquire_session_lock("s")
    assert first is second, "same session must share one lock"
    reg._release_session_lock("s")
    assert "s" in reg._session_locks, "entry must outlive the first releaser"
    assert reg._acquire_session_lock("s") is first, "must not mint a rival lock"
    reg._release_session_lock("s")
    reg._release_session_lock("s")
    assert reg._session_locks == {}


@pytestmark_orchestrator
def test_registry_does_not_grow_across_many_sessions():
    reg = _LockRegistry()
    for i in range(5000):
        reg._acquire_session_lock(f"s{i}")
        reg._release_session_lock(f"s{i}")
    assert reg._session_locks == {}, "this is the leak: it must stay empty"
    assert reg._session_users == {}


@pytestmark_orchestrator
def test_unbalanced_release_does_not_corrupt_state():
    reg = _LockRegistry()
    reg._release_session_lock("never-acquired")
    assert reg._session_locks == {}
    assert reg._session_users == {}


@pytestmark_orchestrator
def test_concurrent_acquire_release_leaves_registry_empty():
    reg = _LockRegistry()

    def worker(sid: str) -> None:
        for _ in range(100):
            lock = reg._acquire_session_lock(sid)
            try:
                with lock:
                    pass
            finally:
                reg._release_session_lock(sid)

    threads = [threading.Thread(target=worker, args=(f"s{n % 4}",)) for n in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert reg._session_locks == {}
    assert reg._session_users == {}
