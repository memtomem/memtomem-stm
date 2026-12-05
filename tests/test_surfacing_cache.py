"""Tests for SurfacingCache — in-memory TTL cache for LTM search results."""

from __future__ import annotations

import hashlib
import time

from memtomem_stm.surfacing.cache import SurfacingCache


class TestSurfacingCacheBasic:
    def test_set_then_get(self):
        cache = SurfacingCache(ttl=60.0)
        cache.set("query1", ["result1", "result2"])
        assert cache.get("query1") == ["result1", "result2"]

    def test_cache_miss(self):
        cache = SurfacingCache(ttl=60.0)
        assert cache.get("nonexistent") is None

    def test_empty_list_cached(self):
        """Empty list should be cached (represents 'no results found')."""
        cache = SurfacingCache(ttl=60.0)
        cache.set("query", [])
        result = cache.get("query")
        assert result is not None
        assert result == []


class TestSurfacingCacheTTL:
    def test_expired_entry_returns_none(self):
        cache = SurfacingCache(ttl=0.01)
        cache.set("query", ["result"])
        time.sleep(0.02)
        assert cache.get("query") is None

    def test_infinite_ttl_never_expires_but_default_capacity_still_evicts(self, monkeypatch):
        """``cache_ttl_seconds=inf`` (valid, #1602) — the engine builds this cache
        with ``ttl`` only, so the default 200-entry FIFO is what bounds it. An
        empty result is retained the same way."""
        import memtomem_stm.surfacing.cache as cache_mod

        cache = SurfacingCache(ttl=float("inf"))
        cache.set("first", [])
        start = cache_mod.time.monotonic()
        monkeypatch.setattr(cache_mod.time, "monotonic", lambda: start + 1e9)
        assert cache.get("first") == []

        for i in range(199):
            cache.set(f"other_{i}", [i])
        assert cache.get("first") == []
        cache.set("other_199", [199])
        assert cache.get("first") is None


class TestSurfacingCacheEviction:
    def test_max_entries_eviction(self):
        cache = SurfacingCache(ttl=60.0, max_entries=3)
        for i in range(5):
            cache.set(f"query_{i}", [f"result_{i}"])
        # Should have evicted oldest entries
        assert len(cache._cache) <= 3

    def test_fifo_eviction_drops_first_inserted(self):
        """Overflow drops the first-inserted entry, not an arbitrary one."""
        cache = SurfacingCache(ttl=60.0, max_entries=3)
        cache.set("q1", ["r1"])
        cache.set("q2", ["r2"])
        cache.set("q3", ["r3"])
        cache.set("q4", ["r4"])  # evicts q1
        assert cache.get("q1") is None
        assert cache.get("q2") == ["r2"]
        assert cache.get("q3") == ["r3"]
        assert cache.get("q4") == ["r4"]

    def test_reinsert_refreshes_order(self):
        """Setting an existing key moves it to the tail (youngest position)."""
        cache = SurfacingCache(ttl=60.0, max_entries=3)
        cache.set("q1", ["r1"])
        cache.set("q2", ["r2"])
        cache.set("q3", ["r3"])
        cache.set("q1", ["r1_new"])  # re-insert moves q1 to tail
        cache.set("q4", ["r4"])  # evicts q2 (now the oldest), not q1
        assert cache.get("q1") == ["r1_new"]
        assert cache.get("q2") is None
        assert cache.get("q3") == ["r3"]
        assert cache.get("q4") == ["r4"]

    def test_expired_entries_evicted_lazily_on_get(self):
        """Expired entries are removed on get() rather than scanned on set()."""
        cache = SurfacingCache(ttl=0.01, max_entries=3)
        cache.set("old1", ["r1"])
        time.sleep(0.02)
        # Lazy expiry: get() returns None and deletes the entry in place
        assert cache.get("old1") is None
        assert "old1" not in {k for k in cache._cache}


class TestSurfacingCacheClear:
    def test_clear_removes_all_and_returns_count(self):
        cache = SurfacingCache(ttl=60.0)
        cache.set("q1", ["r1"])
        cache.set("q2", ["r2"])
        assert cache.clear() == 2  # reports how many entries were dropped
        assert cache.get("q1") is None
        assert cache.get("q2") is None
        assert cache.clear() == 0  # empty cache clears nothing


class TestSurfacingCacheHashDeterminism:
    def test_same_query_same_hash(self):
        assert SurfacingCache._hash("hello") == SurfacingCache._hash("hello")

    def test_different_query_different_hash(self):
        assert SurfacingCache._hash("hello") != SurfacingCache._hash("world")

    def test_hash_passes_usedforsecurity_false(self):
        # FIPS-safety pin: CI cannot run under a FIPS-enforced OpenSSL build (where
        # bare md5() raises and silently disables surfacing), so assert the md5
        # CALL itself carries usedforsecurity=False. A source/comment grep would be
        # too weak — the kwarg could be dropped while a mentioning comment stays.
        import hashlib
        from unittest.mock import patch

        with patch("memtomem_stm.surfacing.cache.hashlib.md5", wraps=hashlib.md5) as md5_spy:
            SurfacingCache._hash("hello")
        md5_spy.assert_called_once_with(b"hello", usedforsecurity=False)

    def test_hash_matches_canonical_md5_vector(self):
        # Behavior preservation: the digest value is unchanged on non-FIPS builds,
        # so existing cache keys keep mapping to the same entries.
        assert SurfacingCache._hash("hello") == "5d41402abc4b2a76b9719d911017c592"

    def test_lone_surrogate_hashes_with_surrogatepass_without_aliasing_literal(self):
        raw = "query\ud800"
        literal = r"query\ud800"
        assert SurfacingCache._hash(raw) != SurfacingCache._hash(literal)
        assert (
            SurfacingCache._hash(raw)
            == hashlib.md5(
                raw.encode("utf-8", errors="surrogatepass"), usedforsecurity=False
            ).hexdigest()
        )

        cache = SurfacingCache(ttl=60.0)
        cache.set(raw, ["raw"])
        cache.set(literal, ["literal"])
        assert cache.get(raw) == ["raw"]
        assert cache.get(literal) == ["literal"]
