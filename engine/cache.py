"""Bounded thread-safe LRU + TTL response cache for Connoisseur AI V2."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Any


class LRUTTLCache:
    """Bounded LRU cache with per-entry TTL expiration.

    Keyed by ``(tenant_id, mode, model_tier, sha256(normalized_prompt + canonical_filters))``
    to guarantee zero cross-tenant cache bleed.
    """

    def __init__(self, max_entries: int = 512, ttl_seconds: float = 900.0) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1.")
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0.")
        self.max_entries = int(max_entries)
        self.ttl_seconds = float(ttl_seconds)
        self._store: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.RLock()
        self._hits = 0
        self._misses = 0

    @staticmethod
    def make_key(
        tenant_id: str,
        mode: str,
        model_tier: str,
        normalized_prompt: str,
        canonical_filters: dict[str, Any] | None = None,
    ) -> str:
        """Build a tenant-fenced SHA-256 cache key."""
        clean_prompt = " ".join(normalized_prompt.strip().lower().split())
        filters_json = json.dumps(
            canonical_filters or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(f"{clean_prompt}|{filters_json}".encode("utf-8")).hexdigest()
        return f"{tenant_id}|{mode}|{model_tier}|{digest}"

    def _evict_expired_locked(self, now: float) -> None:
        expired_keys = [k for k, (exp, _) in self._store.items() if exp <= now]
        for k in expired_keys:
            self._store.pop(k, None)

    def get(self, key: str) -> tuple[bool, Any]:
        """Return ``(hit, value)``; expired entries are evicted lazily."""
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                self._misses += 1
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                self._store.pop(key, None)
                self._misses += 1
                return False, None
            self._store.move_to_end(key)
            self._hits += 1
            return True, value

    def set(self, key: str, value: Any, ttl_seconds: float | None = None) -> None:
        """Insert or update an entry and enforce ``max_entries`` LRU bound."""
        ttl = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        expires_at = time.monotonic() + ttl
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = (expires_at, value)
            if len(self._store) > self.max_entries:
                self._evict_expired_locked(time.monotonic())
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    @property
    def size(self) -> int:
        with self._lock:
            self._evict_expired_locked(time.monotonic())
            return len(self._store)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._evict_expired_locked(time.monotonic())
            return {
                "size": len(self._store),
                "max_entries": self.max_entries,
                "ttl_seconds": self.ttl_seconds,
                "hits": self._hits,
                "misses": self._misses,
            }
