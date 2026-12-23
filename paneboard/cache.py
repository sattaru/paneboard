"""Shared thread-safe TTL and single-flight cache helper (Python stdlib only).

Provides ``TTLCache`` with:
  - Thread-safe TTL lookup and bounded eviction (oldest entries evicted first).
  - Single-flight coalescing so concurrent callers requesting the same missing/expired key
    share one computation instead of stampeding git or disk scans.
  - A plain ``entries`` dict mapping ``key -> (timestamp, value)`` for lightweight inspection
    and backward compatibility with callers that inspect or clear cache dicts.
"""
import threading
import time


class _InFlight:
    __slots__ = ("event", "value", "error", "has_error")

    def __init__(self):
        self.event = threading.Event()
        self.value = None
        self.error = None
        self.has_error = False


class TTLCache:
    """Thread-safe TTL cache with bounded size and single-flight request coalescing."""

    def __init__(self, ttl=30.0, max_entries=16, clock=None):
        self.ttl = None if ttl is None else float(ttl)
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self.lock = threading.Lock()
        self.entries = {}     # key -> (timestamp, value)
        self._inflight = {}   # key -> _InFlight

    def now(self):
        """Return current epoch timestamp (dynamically reads time.time() unless a custom clock was supplied)."""
        if self._clock is not None:
            return float(self._clock())
        return time.time()

    @staticmethod
    def _is_fresh(ts, now_ts, eff_ttl):
        if eff_ttl is None:
            return True
        return (now_ts - ts) < eff_ttl

    def _evict_if_needed_locked(self, incoming_key):
        if incoming_key in self.entries:
            return
        while len(self.entries) >= self.max_entries:
            oldest_key = min(self.entries.items(), key=lambda kv: kv[1][0])[0]
            self.entries.pop(oldest_key, None)

    def get(self, key, ttl=None):
        """Return ``(True, value)`` if ``key`` is cached and fresh, else ``(False, None)``."""
        eff_ttl = self.ttl if ttl is None else float(ttl)
        with self.lock:
            hit = self.entries.get(key)
            if hit is not None and self._is_fresh(hit[0], self.now(), eff_ttl):
                return True, hit[1]
        return False, None

    def peek(self, key, ttl=None):
        """Return cached value if fresh, else ``None``."""
        found, val = self.get(key, ttl=ttl)
        return val if found else None

    def set(self, key, value, ts=None):
        """Store ``(ts, value)`` in the cache under lock, evicting oldest entries if full."""
        stamp = self.now() if ts is None else float(ts)
        with self.lock:
            self._evict_if_needed_locked(key)
            self.entries[key] = (stamp, value)
        return value

    def invalidate(self, key):
        """Remove a single key from the cache if present."""
        with self.lock:
            self.entries.pop(key, None)

    def clear(self):
        """Remove all cached entries."""
        with self.lock:
            self.entries.clear()

    def get_or_compute(self, key, compute_fn, refresh=False, ttl=None, fallback_lookup=None):
        """Return a fresh cached value or compute it with single-flight coalescing.

        - If ``refresh=False`` and a fresh entry exists, returns it immediately.
        - If ``refresh=False`` and ``fallback_lookup`` is provided, calls
          ``fallback_lookup(self.entries, now_ts, eff_ttl)`` under lock; if it returns
          ``(True, value)``, stores and returns that value without invoking ``compute_fn``.
        - If ``refresh=False`` and another thread is already computing ``key``, waits for
          that single in-flight computation to finish and returns its result (or re-raises
          its exception).
        - If ``refresh=True``, bypasses existing cache and in-flight work, computes fresh,
          stores the new entry, and wakes any waiters joined to this flight.
        """
        eff_ttl = self.ttl if ttl is None else float(ttl)
        wait_flight = None
        leader_flight = None

        with self.lock:
            now_ts = self.now()
            if not refresh:
                hit = self.entries.get(key)
                if hit is not None and self._is_fresh(hit[0], now_ts, eff_ttl):
                    return hit[1]
                if fallback_lookup is not None:
                    fb_hit, fb_val = fallback_lookup(self.entries, now_ts, eff_ttl)
                    if fb_hit:
                        self._evict_if_needed_locked(key)
                        self.entries[key] = (now_ts, fb_val)
                        return fb_val
                existing = self._inflight.get(key)
                if existing is not None:
                    wait_flight = existing
            if wait_flight is None:
                leader_flight = _InFlight()
                self._inflight[key] = leader_flight

        if wait_flight is not None:
            wait_flight.event.wait()
            if wait_flight.has_error:
                raise wait_flight.error
            return wait_flight.value

        try:
            val = compute_fn()
        except BaseException as exc:
            with self.lock:
                leader_flight.error = exc
                leader_flight.has_error = True
                if self._inflight.get(key) is leader_flight:
                    del self._inflight[key]
            leader_flight.event.set()
            raise

        done_ts = self.now()
        with self.lock:
            self._evict_if_needed_locked(key)
            self.entries[key] = (done_ts, val)
            leader_flight.value = val
            if self._inflight.get(key) is leader_flight:
                del self._inflight[key]
        leader_flight.event.set()
        return val
