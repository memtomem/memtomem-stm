"""Tests for ProxyCache — SQLite response cache."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from memtomem_stm.proxy import cache as cache_module
from memtomem_stm.proxy.cache import (
    ProxyCache,
    _make_key,
    _privacy_policy_fingerprint,
    response_carries_transient_key,
)
from memtomem_stm.utils.digest import framed_digest
from memtomem_stm.utils.local_key import LocalKeyError, key_path_for, load_key
from memtomem_stm.proxy.compression import HybridCompressor, SelectiveCompressor
from memtomem_stm.proxy.progressive import PROGRESSIVE_FOOTER_TOKEN, ProgressiveChunker

# Markdown with enough sections that SELECTIVE/HYBRID emit a chunk TOC (which
# embeds a transient ``selection_key``) instead of falling back to truncation.
_TOC_TEXT = "# Doc\n\n" + "\n\n".join(
    f"## Section {i} heading text\n" + ("alpha beta gamma delta epsilon zeta " * 12)
    for i in range(12)
)

_PROGRESSIVE_TEXT = "paragraph sentence here. " * 200  # 5000 chars
_QUOTED_FOOTER = f"doc quoting{PROGRESSIVE_FOOTER_TOKEN}0-1/2]\na normal response line\n"


_TEST_KEY = bytes(range(32))


def _mk(*args, **kwargs):
    """``_make_key`` under a fixed key, for tests of the derivation itself."""
    return _make_key(*args, key=_TEST_KEY, **kwargs)


def _read_privacy_policy_stamp(db_path: Path) -> str | None:
    db = sqlite3.connect(str(db_path))
    try:
        row = db.execute(
            "SELECT value FROM proxy_cache_meta WHERE key = ?",
            (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc).lower():
            raise
        return None
    finally:
        db.close()
    return str(row[0]) if row is not None else None


class TestProxyCacheBasic:
    def test_source_size_and_block_metadata_survive_reopen(self, proxy_cache):
        metadata = {"annotations": {"audience": ["user"]}, "_meta": {"tag": "\ud800"}}
        proxy_cache.set(
            "s",
            "t",
            {},
            "short",
            ttl_seconds=60,
            source_response_chars=5000,
            text_block_metadata=metadata,
        )
        proxy_cache.close()
        proxy_cache.initialize()
        cached = proxy_cache.get("s", "t", {})
        assert cached.source_response_chars == 5000
        assert cached.text_block_metadata["annotations"] == {"audience": ["user"]}
        assert cached.text_block_metadata["_meta"] == {"tag": r"\ud800"}

    @pytest.mark.parametrize(
        "metadata",
        [
            {"_meta": {"password": "hunter2"}},
            {"annotations": {"audience": ["invalid-role"]}},
            {"text": "must not replace cached body"},
            {"type": "image"},
        ],
    )
    def test_unsafe_or_invalid_block_metadata_is_not_cached(self, proxy_cache, metadata):
        proxy_cache.set("s", "t", {}, "body", ttl_seconds=60, text_block_metadata=metadata)
        assert proxy_cache.get("s", "t", {}) is None

    @pytest.mark.parametrize(
        "patch",
        [
            {"source_response_chars": None},
            {"source_response_chars": -1},
            {"source_response_chars": True},
            {"source_response_chars": "5000"},
            {"text_block_metadata": []},
            {"text_block_metadata": {"annotations": {"audience": ["unknown"]}}},
        ],
    )
    def test_corrupt_size_or_metadata_is_evicted(self, proxy_cache, patch):
        proxy_cache.set("s", "t", {}, "body", ttl_seconds=60)
        envelope = json.loads(
            proxy_cache._db.execute("SELECT envelope_json FROM proxy_cache").fetchone()[0]
        )
        envelope.update(patch)
        proxy_cache._db.execute("UPDATE proxy_cache SET envelope_json=?", (json.dumps(envelope),))
        proxy_cache._db.commit()
        assert proxy_cache.get("s", "t", {}) is None
        assert proxy_cache.stats()["total_entries"] == 0

    def test_set_then_get(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "result", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "result"

    def test_cache_miss(self, proxy_cache: ProxyCache):
        assert proxy_cache.get("s", "t", {"a": 1}) is None

    def test_different_args_different_entries(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "r1", ttl_seconds=60.0)
        proxy_cache.set("s", "t", {"a": 2}, "r2", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "r1"
        assert proxy_cache.get("s", "t", {"a": 2}) == "r2"

    def test_update_existing_entry(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "old", ttl_seconds=60.0)
        proxy_cache.set("s", "t", {"a": 1}, "new", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "new"

    def test_envelope_round_trip(self, proxy_cache: ProxyCache):
        proxy_cache.set(
            "s",
            "t",
            {},
            "body",
            ttl_seconds=60.0,
            structured_content={"answer": 42},
            meta={"trace": "safe"},
        )
        cached = proxy_cache.get("s", "t", {})
        assert cached == "body"
        assert cached.structured_content == {"answer": 42}
        assert cached.meta == {"trace": "safe"}

    def test_non_json_envelope_is_not_stored(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {}, "body", ttl_seconds=60.0, meta={"bad": object()})
        assert proxy_cache.get("s", "t", {}) is None

    def test_sensitive_envelope_is_not_stored(self, proxy_cache: ProxyCache):
        proxy_cache.set(
            "s",
            "t",
            {},
            "body",
            ttl_seconds=60.0,
            meta={"api_key": "abc123-def"},
        )
        assert proxy_cache.get("s", "t", {}) is None

    @pytest.mark.parametrize(
        "bad_envelope",
        ["{not json", '{"schema_version": 99}', '{"schema_version": 1, "_meta": "not-a-dict"}'],
        ids=["unparseable", "unknown-schema", "non-dict-field"],
    )
    def test_malformed_envelope_row_is_evicted(self, proxy_cache: ProxyCache, bad_envelope):
        """An out-of-band envelope write must be evicted, not just missed.

        ``set()`` validates before writing, so a malformed ``envelope_json``
        can only come from an external SQL writer. Returning a plain miss
        would leave the row as dead weight — immortal for ``ttl_seconds
        NULL`` rows — still counting against ``max_entries``; mirror the
        sensitive-row read-side eviction instead.
        """
        proxy_cache.set("s", "t", {}, "body", ttl_seconds=60.0, structured_content={"a": 1})
        proxy_cache._db.execute("UPDATE proxy_cache SET envelope_json = ?", (bad_envelope,))
        proxy_cache._db.commit()

        assert proxy_cache.get("s", "t", {}) is None
        assert proxy_cache.stats()["total_entries"] == 0


class TestProxyCacheDegradation:
    def test_get_degrades_to_miss_on_sqlite_error(self, tmp_path, caplog):
        """A lookup fault (disk I/O error, page corruption mid-session, a
        writer holding the file past the busy timeout) must degrade to a
        plain MISS instead of raising out of the request path — the cache
        is optional and must never fail an otherwise-healthy proxied call."""
        cache = ProxyCache(tmp_path / "c.db", max_entries=10)
        cache.initialize()
        cache.set("s", "t", {"a": 1}, "result", ttl_seconds=60.0)
        assert cache.get("s", "t", {"a": 1}) == "result"  # sanity

        real_db = cache._db

        class _BoomDB:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("disk I/O error")

        cache._db = _BoomDB()
        try:
            with caplog.at_level("WARNING", logger="memtomem_stm.proxy.cache"):
                assert cache.get("s", "t", {"a": 1}) is None
            assert any("Cache lookup failed" in r.getMessage() for r in caplog.records)
        finally:
            cache._db = real_db
            cache.close()


class TestProxyCacheTTL:
    def test_expired_entry_returns_none(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "result", ttl_seconds=0.001)
        time.sleep(0.01)
        assert proxy_cache.get("s", "t", {"a": 1}) is None

    def test_no_ttl_never_expires(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "result", ttl_seconds=None)
        assert proxy_cache.get("s", "t", {"a": 1}) == "result"

    def test_zero_ttl_does_not_store(self, proxy_cache: ProxyCache):
        # A ttl of 0 would make every row born-expired; the store short-circuits
        # so it does not burn write+trim I/O for a guaranteed miss.
        proxy_cache.set("s", "t", {"a": 1}, "result", ttl_seconds=0)
        assert proxy_cache.get("s", "t", {"a": 1}) is None
        assert proxy_cache.stats()["total_entries"] == 0

    def test_negative_ttl_does_not_store(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "result", ttl_seconds=-5.0)
        assert proxy_cache.get("s", "t", {"a": 1}) is None
        assert proxy_cache.stats()["total_entries"] == 0

    def test_zero_ttl_invalidates_existing_live_row(self, proxy_cache: ProxyCache):
        # A later ttl<=0 store must not leave a previously-cached LIVE row serving
        # stale content — it invalidates the key, matching the old behavior of
        # overwriting it with a born-expired row.
        proxy_cache.set("s", "t", {"a": 1}, "old", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "old"
        proxy_cache.set("s", "t", {"a": 1}, "new", ttl_seconds=0)
        assert proxy_cache.get("s", "t", {"a": 1}) is None
        assert proxy_cache.stats()["total_entries"] == 0


class TestProxyCacheClear:
    def test_clear_all(self, proxy_cache: ProxyCache):
        proxy_cache.set("s1", "t1", {}, "r1", ttl_seconds=60.0)
        proxy_cache.set("s2", "t2", {}, "r2", ttl_seconds=60.0)
        removed = proxy_cache.clear()
        assert removed == 2
        assert proxy_cache.get("s1", "t1", {}) is None

    def test_clear_by_server(self, proxy_cache: ProxyCache):
        proxy_cache.set("s1", "t1", {}, "r1", ttl_seconds=60.0)
        proxy_cache.set("s2", "t2", {}, "r2", ttl_seconds=60.0)
        removed = proxy_cache.clear(server="s1")
        assert removed == 1
        assert proxy_cache.get("s2", "t2", {}) == "r2"

    def test_clear_by_server_and_tool(self, proxy_cache: ProxyCache):
        proxy_cache.set("s1", "t1", {}, "r1", ttl_seconds=60.0)
        proxy_cache.set("s1", "t2", {}, "r2", ttl_seconds=60.0)
        removed = proxy_cache.clear(server="s1", tool="t1")
        assert removed == 1
        assert proxy_cache.get("s1", "t2", {}) == "r2"

    def test_clear_by_tool_only(self, proxy_cache: ProxyCache):
        proxy_cache.set("s1", "t1", {}, "r1", ttl_seconds=60.0)
        proxy_cache.set("s2", "t1", {}, "r2", ttl_seconds=60.0)
        proxy_cache.set("s1", "t2", {}, "r3", ttl_seconds=60.0)
        removed = proxy_cache.clear(tool="t1")
        assert removed == 2
        assert proxy_cache.get("s1", "t1", {}) is None
        assert proxy_cache.get("s2", "t1", {}) is None
        assert proxy_cache.get("s1", "t2", {}) == "r3"


class TestProxyCacheEviction:
    def test_trim_evicts_oldest(self, tmp_path):
        cache = ProxyCache(tmp_path / "cache.db", max_entries=3)
        cache.initialize()
        try:
            for i in range(5):
                cache.set("s", "t", {"i": i}, f"r{i}", ttl_seconds=60.0)
            stats = cache.stats()
            assert stats["total_entries"] <= 3
        finally:
            cache.close()

    def test_eviction_counter_tracks_trim(self, tmp_path):
        cache = ProxyCache(tmp_path / "cache.db", max_entries=3)
        cache.initialize()
        try:
            for i in range(5):
                cache.set("s", "t", {"i": i}, f"r{i}", ttl_seconds=60.0)
            # 5 inserts past a cap of 3 → 2 rows evicted, surfaced in stats.
            assert cache.stats()["evictions"] == 2
        finally:
            cache.close()


class TestProxyCacheStats:
    def test_stats_counts(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "r", ttl_seconds=60.0)
        stats = proxy_cache.stats()
        assert stats["total_entries"] == 1
        assert stats["expired_entries"] == 0
        assert stats["evictions"] == 0


class TestTransientKeyDetector:
    """``response_carries_transient_key`` must flag any response embedding a
    transient pending-store key (progressive first-chunk, SELECTIVE/HYBRID TOC)
    and leave key-free responses (plain text, truncate fallbacks) alone."""

    def test_plain_text_is_not_transient(self):
        assert not response_carries_transient_key("just a normal tool response")

    def test_progressive_footer_is_transient(self):
        text = ProgressiveChunker(chunk_size=500).first_chunk(
            _PROGRESSIVE_TEXT, "0123456789abcdef", ttl_seconds=1800
        )
        assert response_carries_transient_key(text)

    def test_mid_read_more_chunk_is_transient(self):
        # A non-final ``stm_proxy_read_more`` result names the key as well; one
        # proxied from another STM upstream must not be cached either.
        text = ProgressiveChunker(chunk_size=500).read_chunk(
            _PROGRESSIVE_TEXT, 1000, None, "0123456789abcdef", ttl_seconds=1800
        )
        assert response_carries_transient_key(text)

    def test_quoted_footer_without_key_call_is_not_transient(self):
        # Upstream content quoting the footer token names no key (#1046).
        assert not response_carries_transient_key(_QUOTED_FOOTER)
        # Neither is the final chunk of a delivery, which carries no key call.
        last = ProgressiveChunker(chunk_size=500).read_chunk(
            _PROGRESSIVE_TEXT, 4800, None, "0123456789abcdef"
        )
        assert PROGRESSIVE_FOOTER_TOKEN in last
        assert not response_carries_transient_key(last)

    def test_selective_toc_is_transient(self):
        out = SelectiveCompressor().compress(_TOC_TEXT, max_chars=600)
        assert '"selection_key"' in out  # precondition: a key was minted
        assert response_carries_transient_key(out)

    def test_hybrid_fitted_toc_is_transient(self):
        # max_chars=550 drives HybridCompressor into _fit_toc_tail, which
        # abbreviates the call hint to ``select_chunks key=`` (dropping
        # ``stm_proxy_select_chunks(key=``) while keeping ``"selection_key"`` —
        # the regression that forced keying on the field, not the hint.
        out = HybridCompressor().compress(_TOC_TEXT, max_chars=550)
        assert '"selection_key"' in out
        assert "stm_proxy_select_chunks(key=" not in out
        assert response_carries_transient_key(out)

    def test_single_chunk_selective_is_transient_and_retrievable(self):
        # SELECTIVE remains lossless even for one unstructured chunk.
        out = SelectiveCompressor().compress("x" * 5000, max_chars=200)
        assert '"selection_key"' in out
        assert response_carries_transient_key(out)

    def test_selection_key_field_without_toc_shape_is_not_transient(self):
        # A legit upstream JSON merely containing a ``selection_key`` field (but
        # not the SELECTIVE/HYBRID TOC shape) must NOT be misclassified — the
        # detector requires the ``selection_key`` + ``ttl_seconds_remaining`` pair.
        assert not response_carries_transient_key('{"selection_key": "abc", "data": 1}')

    def test_uppercase_markers_are_not_transient(self):
        # Detection is case-sensitive (matches the SQL ``instr`` purge, not LIKE).
        assert not response_carries_transient_key(
            '{"SELECTION_KEY": "x", "TTL_SECONDS_REMAINING": 1}'
        )


class TestLegacyTransientPurge:
    """``initialize`` purges pre-existing rows whose result embeds a transient
    key (they pre-date the store-side guard) while keeping normal rows."""

    def test_initialize_purges_legacy_transient_rows(self, tmp_path):
        db = tmp_path / "legacy.db"
        seed = ProxyCache(db, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "plain", {}, "ordinary cached response", ttl_seconds=None)
            seed.set(
                "s",
                "prog",
                {},
                ProgressiveChunker(chunk_size=500).first_chunk(
                    _PROGRESSIVE_TEXT, "0123456789abcdef", ttl_seconds=1800
                ),
                ttl_seconds=None,
            )
            seed.set("s", "quote", {}, _QUOTED_FOOTER, ttl_seconds=None)
            seed.set(
                "s",
                "sel",
                {},
                SelectiveCompressor().compress(_TOC_TEXT, max_chars=600),
                ttl_seconds=None,
            )
            seed.set(
                "s",
                "hyb",
                {},
                HybridCompressor().compress(_TOC_TEXT, max_chars=550),
                ttl_seconds=None,
            )
        finally:
            seed.close()

        # Re-open the SAME db: the startup purge runs in initialize().
        reopened = ProxyCache(db, max_entries=100)
        reopened.initialize()
        try:
            assert reopened.get("s", "plain", {}) == "ordinary cached response"
            assert reopened.get("s", "prog", {}) is None
            assert reopened.get("s", "sel", {}) is None
            assert reopened.get("s", "hyb", {}) is None
            # Content that only quotes the footer is not a transient row (#1046).
            assert reopened.get("s", "quote", {}) == _QUOTED_FOOTER
            remaining = {row[0] for row in reopened._db.execute("SELECT tool FROM proxy_cache")}
        finally:
            reopened.close()
        assert remaining == {"plain", "quote"}  # physically deleted, not just refused

    def test_footer_quoting_row_survives_restart(self, tmp_path):
        """The store gate caches content that quotes a progressive footer
        (#1046), so the startup purge, which runs on every ``initialize``, must
        not delete that row again."""
        db = tmp_path / "quoting.db"
        first = ProxyCache(db, max_entries=100)
        first.initialize()
        try:
            first.set("s", "quote", {}, _QUOTED_FOOTER, ttl_seconds=None)
        finally:
            first.close()
        reopened = ProxyCache(db, max_entries=100)
        reopened.initialize()
        try:
            assert reopened.get("s", "quote", {}) == _QUOTED_FOOTER
        finally:
            reopened.close()

    def test_initialize_keeps_non_toc_rows(self, tmp_path):
        # Precision + case-sensitivity guard: a legit response carrying a
        # ``selection_key`` field but NOT the TOC shape, and a case-variant, must
        # survive — the purge mirrors the case-sensitive, pair-requiring detector
        # (no over-broad LIKE / ASCII case-folding).
        db = tmp_path / "precision.db"
        seed = ProxyCache(db, max_entries=100)
        seed.initialize()
        field_row = '{"selection_key": "x", "data": 1}'
        upper_row = '{"SELECTION_KEY": "x", "TTL_SECONDS_REMAINING": 1}'
        try:
            seed.set("s", "field", {}, field_row, ttl_seconds=None)
            seed.set("s", "upper", {}, upper_row, ttl_seconds=None)
        finally:
            seed.close()
        reopened = ProxyCache(db, max_entries=100)
        reopened.initialize()
        try:
            assert reopened.get("s", "field", {}) == field_row
            assert reopened.get("s", "upper", {}) == upper_row
        finally:
            reopened.close()

    def test_epoch_upgrade_sweeps_unqueued_transient_rows_once(self, tmp_path, monkeypatch):
        """A database last opened by an Epoch 3 build may hold a transient row
        whose key that build dequeued (its ``set()`` and its privacy repair both
        drain without a transient check). The first open here purges it across
        the whole table; the next open purges from the queue alone (#1222)."""
        db = tmp_path / "epoch3_transient.db"
        transient_body = ProgressiveChunker(chunk_size=500).first_chunk(
            _PROGRESSIVE_TEXT, "0123456789abcdef", ttl_seconds=1800
        )
        with monkeypatch.context() as old_build:
            old_build.setattr(cache_module, "_PRIVACY_POLICY_EPOCH", 3)
            seed = ProxyCache(db, max_entries=100)
            seed.initialize()
            try:
                seed.set("s", "plain", {}, "ordinary cached response", ttl_seconds=None)
                seed.set("s", "prog", {}, transient_body, ttl_seconds=None)
                # What an Epoch 3 build leaves behind: the key dequeued.
                seed._db.execute("DELETE FROM proxy_cache_privacy_unverified")
                seed._db.commit()
            finally:
                seed.close()

        # Spy on the purge itself: SQLite's statement trace repeats the outer
        # DELETE each time a trigger fires, so counting trace lines overcounts.
        full_purges: list[bool] = []
        real_purge = cache_module._purge_transient_rows

        def _spy_purge(conn: sqlite3.Connection, *, queued_only: bool) -> None:
            if not queued_only:
                full_purges.append(True)
            real_purge(conn, queued_only=queued_only)

        monkeypatch.setattr(cache_module, "_purge_transient_rows", _spy_purge)
        reopened = ProxyCache(db, max_entries=100)
        reopened.initialize()
        try:
            # Read the table before any get(), which could evict on its own.
            remaining = {row[0] for row in reopened._db.execute("SELECT tool FROM proxy_cache")}
        finally:
            reopened.close()
        assert remaining == {"plain"}
        assert len(full_purges) == 1
        assert _read_privacy_policy_stamp(db) == _privacy_policy_fingerprint()

        full_purges.clear()
        again = ProxyCache(db, max_entries=100)
        again.initialize()
        again.close()
        assert full_purges == []

    def test_matching_stamp_purges_transient_row_inserted_by_legacy_writer(self, tmp_path):
        """An out-of-band SQL insert under a warm stamp is queued by the SQLite
        trigger and purged by the queue-scoped fast path (#1222)."""
        db = tmp_path / "warm_transient_insert.db"
        seed = ProxyCache(db, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "plain", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        transient_body = SelectiveCompressor().compress(_TOC_TEXT, max_chars=600)
        raw = sqlite3.connect(str(db))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds, envelope_safe) "
                "VALUES (?, 's', 'sel', ?, ?, NULL, 1)",
                (seed.key_for("s", "sel", {}), transient_body, time.time()),
            )
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db, max_entries=100)
        reopened.initialize()
        try:
            # Read the table before any get(): get() evicts this row by itself
            # (it has no envelope_json), which would hide a missing purge.
            remaining = {row[0] for row in reopened._db.execute("SELECT tool FROM proxy_cache")}
            unverified = reopened._db.execute(
                "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
            ).fetchone()[0]
            assert reopened.get("s", "plain", {}) == "ordinary cached response"
        finally:
            reopened.close()
        assert remaining == {"plain"}
        assert unverified == 0

    def test_transient_row_racing_unlocked_privacy_sweep_is_purged(self, tmp_path, monkeypatch):
        """A transient row inserted while the unlocked privacy sweep runs stays
        queued under the repair token and is deleted in the post-sweep pass (#1222)."""
        db_path = tmp_path / "transient_writer_race.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        scan_started = threading.Event()
        release_scan = threading.Event()
        writer_committed = threading.Event()
        errors: list[BaseException] = []
        real_scan = cache_module.privacy.contains_sensitive_content
        transient_body = ProgressiveChunker(chunk_size=500).first_chunk(
            _PROGRESSIVE_TEXT, "0123456789abcdef", ttl_seconds=1800
        )

        def _blocking_scan(text: str, *args: object) -> bool:
            if text == "ordinary cached response":
                scan_started.set()
                assert release_scan.wait(timeout=5.0)
            return real_scan(text, *args)

        def _initialize() -> None:
            cache = ProxyCache(db_path, max_entries=100)
            try:
                cache.initialize()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                cache.close()

        def _legacy_transient_write() -> None:
            writer = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                writer.execute(
                    "INSERT INTO proxy_cache "
                    "(cache_key, server, tool, result, created_at, ttl_seconds, envelope_safe) "
                    "VALUES ('racing-transient-key', 's', 'prog', ?, ?, NULL, 1)",
                    (transient_body, time.time()),
                )
                writer.commit()
                writer_committed.set()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                writer.close()

        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _blocking_scan)
        initializer = threading.Thread(target=_initialize)
        initializer.start()
        assert scan_started.wait(timeout=5.0)

        legacy_writer = threading.Thread(target=_legacy_transient_write)
        legacy_writer.start()
        assert writer_committed.wait(timeout=5.0)

        release_scan.set()
        initializer.join(timeout=5.0)
        legacy_writer.join(timeout=5.0)
        assert not initializer.is_alive()
        assert not legacy_writer.is_alive()
        assert errors == []

        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT tool FROM proxy_cache").fetchall() == [("clean",)]
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
        finally:
            check.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()


class TestPrivacyGate:
    """``set()`` refuses secret-looking results (SECURITY.md exclusion, #453)
    and ``initialize`` purges matching rows that pre-date the gate."""

    @pytest.mark.parametrize(
        "secret_text",
        [
            "api_key: abc123-def",
            "password=hunter2",
            "token sk-" + "a" * 24,
            "creds AKIA" + "B" * 16 + " end",
            "-----BEGIN RSA PRIVATE KEY-----",
        ],
    )
    def test_set_skips_secret_bearing_result(self, proxy_cache: ProxyCache, secret_text: str):
        proxy_cache.set("s", "t", {}, secret_text, ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {}) is None

    def test_set_stores_clean_result(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {}, "ordinary tool response", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {}) == "ordinary tool response"

    def test_email_bearing_result_is_not_cached(self, proxy_cache: ProxyCache):
        # The cache is a STORAGE consumer, so it scans the full
        # DEFAULT_PATTERNS (credentials + PII) per the #461 split: an email
        # is fine to show an external summarizer but not fine to persist.
        # The cost is one pipeline re-run per repeat call, never correctness.
        proxy_cache.set("s", "t", {}, "contact: dev@example.com", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {}) is None

    def test_initialize_stamps_current_privacy_policy(self, tmp_path):
        db_path = tmp_path / "privacy_stamp.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        cache.close()

        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_matching_stamp_skips_nonempty_body_query_and_scan(self, tmp_path, monkeypatch):
        """The #872/#1222 hot path must be real, not an empty-cache false pass."""
        db_path = tmp_path / "warm_privacy_stamp.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
            assert seed.stats()["total_entries"] == 1  # positive control
            plan = seed._db.execute(
                f"EXPLAIN QUERY PLAN {cache_module._SELECT_UNVERIFIED_PRIVACY_ROWS}"
            ).fetchall()
            assert not any("SCAN P" in str(row[3]).upper() for row in plan)
            transient_plan = seed._db.execute(
                f"EXPLAIN QUERY PLAN {cache_module._DELETE_UNVERIFIED_TRANSIENT_ROWS}",
                (
                    cache_module._PROGRESSIVE_MARKER,
                    cache_module._READ_MORE_KEY_MARKER,
                    cache_module._SELECTION_KEY_MARKER,
                    cache_module._TOC_SHAPE_MARKER,
                ),
            ).fetchall()
            assert not any("SCAN PROXY_CACHE" in str(row[3]).upper() for row in transient_plan)
        finally:
            seed.close()

        statements: list[str] = []
        scan_calls: list[str] = []
        real_connect = sqlite3.connect

        def _traced_connect(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            db = real_connect(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db

        def _scan_spy(text: str, *args: object) -> bool:
            scan_calls.append(text)
            return False

        monkeypatch.setattr(cache_module.sqlite3, "connect", _traced_connect)
        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _scan_spy)

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        reopened.close()

        normalized = [" ".join(statement.split()) for statement in statements]
        assert not any(
            statement.startswith("SELECT cache_key, result, envelope_json FROM proxy_cache")
            for statement in normalized
        )
        assert not any(
            statement.startswith("DELETE FROM proxy_cache WHERE (instr(result,")
            for statement in normalized
        )
        assert any(
            statement.startswith(
                "DELETE FROM proxy_cache WHERE cache_key IN "
                "( SELECT cache_key FROM proxy_cache_privacy_unverified )"
            )
            for statement in normalized
        )
        assert any(
            "SELECT cache_key FROM proxy_cache_privacy_unverified" in statement
            for statement in normalized
        )
        assert scan_calls == []

    @pytest.mark.parametrize("stamp_state", ["missing", "stale"])
    def test_missing_or_stale_stamp_rescans_result_and_envelope(self, tmp_path, stamp_state):
        db_path = tmp_path / f"privacy_{stamp_state}.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.executemany(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds, "
                "envelope_json, envelope_safe) VALUES (?, 's', ?, ?, ?, NULL, ?, 1)",
                [
                    (
                        seed.key_for("s", "result-secret", {}),
                        "result-secret",
                        "login password=hunter2",
                        time.time(),
                        None,
                    ),
                    (
                        seed.key_for("s", "envelope-secret", {}),
                        "envelope-secret",
                        "ordinary body",
                        time.time(),
                        '{"schema_version":1,"_meta":{"password":"hunter2"}}',
                    ),
                ],
            )
            if stamp_state == "missing":
                raw.execute(
                    "DELETE FROM proxy_cache_meta WHERE key = ?",
                    (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
                )
            else:
                raw.execute(
                    "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                    (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
                )
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            remaining = {
                row[0] for row in reopened._db.execute("SELECT tool FROM proxy_cache").fetchall()
            }
            assert remaining == {"clean"}
        finally:
            reopened.close()

        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_added_pattern_changes_fingerprint_and_forces_rescan(self, tmp_path, monkeypatch):
        db_path = tmp_path / "changed_privacy_policy.db"
        marker = "policy-only-marker-872"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "new-secret", {}, f"contains {marker}", ttl_seconds=None)
            assert seed.stats()["total_entries"] == 1
        finally:
            seed.close()

        old_fingerprint = _privacy_policy_fingerprint()
        monkeypatch.setattr(
            cache_module.privacy,
            "DEFAULT_PATTERNS",
            [*cache_module.privacy.DEFAULT_PATTERNS, re.escape(marker)],
        )
        assert _privacy_policy_fingerprint() != old_fingerprint

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            reopened.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_stamp_failure_rolls_back_deletions_and_retries(self, tmp_path, monkeypatch):
        db_path = tmp_path / "privacy_stamp_failure.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES (?, 's', 'secret', 'password=hunter2', ?, NULL)",
                (seed.key_for("s", "secret", {}), time.time()),
            )
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        real_connect = sqlite3.connect

        class _StampFailsConnection:
            def __init__(self, real: sqlite3.Connection) -> None:
                self._real = real

            def execute(self, sql: str, *args):  # noqa: ANN002, ANN202
                # ONLY the final publication of the real fingerprint, which
                # lands after the deletions and the dequeue. Failing every
                # metadata write would stop at the repair token published
                # before the sweep and never reach the state under test.
                if (
                    sql.lstrip().startswith("INSERT INTO proxy_cache_meta")
                    and args[0][1] == _privacy_policy_fingerprint()
                ):
                    raise sqlite3.OperationalError("disk I/O error")
                return self._real.execute(sql, *args)

            def __getattr__(self, name: str):  # noqa: ANN202
                return getattr(self._real, name)

        with monkeypatch.context() as patch:
            patch.setattr(
                cache_module.sqlite3,
                "connect",
                lambda *args, **kwargs: _StampFailsConnection(real_connect(*args, **kwargs)),
            )
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                ProxyCache(db_path, max_entries=100).initialize()

        # The deletion and the dequeue rolled back with the failed stamp, and
        # the slot still holds this attempt's repair token — a value no
        # writer's fingerprint matches, so the next opener repeats the repair.
        stamp = _read_privacy_policy_stamp(db_path)
        assert stamp is not None
        assert stamp.startswith(cache_module._PRIVACY_REPAIR_TOKEN_PREFIX)
        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 1
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 1
            )
        finally:
            check.close()

        recovered = ProxyCache(db_path, max_entries=100)
        recovered.initialize()
        try:
            assert recovered._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            recovered.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_superseded_repair_retries_until_this_policy_is_published(self, tmp_path, monkeypatch):
        """Losing the race may not be accepted as an outcome.

        A superseding initializer can be running a different policy, so its
        stamp says nothing about rows only THIS build calls sensitive. Ending
        the repair there would leave such a row persisted with nothing
        scheduled to remove it — the read guard would refuse to serve it, but
        SECURITY.md says it is never stored in the first place.
        """
        db_path = tmp_path / "superseded_repair.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES ('legacy-secret', 's', 'secret', 'password=hunter2', ?, NULL)",
                (time.time(),),
            )
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        real_scan = cache_module.privacy.contains_sensitive_content
        sweeps: list[str] = []

        def _steal_the_token_once(text: str, *args: object) -> bool:
            if text == "password=hunter2":
                sweeps.append(text)
                if len(sweeps) == 1:
                    # A peer finishes its own repair mid-sweep and publishes a
                    # fingerprint that is not ours.
                    peer = sqlite3.connect(str(db_path), timeout=5.0)
                    try:
                        peer.execute(
                            "UPDATE proxy_cache_meta SET value = 'other-policy' WHERE key = ?",
                            (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
                        )
                        peer.commit()
                    finally:
                        peer.close()
            return real_scan(text, *args)

        monkeypatch.setattr(
            cache_module.privacy, "contains_sensitive_content", _steal_the_token_once
        )

        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            assert cache._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            cache.close()
        assert len(sweeps) >= 2  # the first attempt was superseded and retried
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_last_repair_attempt_completes_under_the_reservation(self, tmp_path, monkeypatch):
        """The retry loop has to terminate even against a relentless peer.

        The final attempt sweeps inside the reservation it already holds: it
        blocks writers, which is what the unlocked shape exists to avoid, but
        nothing can supersede it.
        """
        # ``raising=False``: the constant does not exist in the pre-fix code, and
        # this test has to reach the race there rather than erroring on setup.
        monkeypatch.setattr(cache_module, "_PRIVACY_REPAIR_ATTEMPTS", 2, raising=False)
        db_path = tmp_path / "last_attempt_repair.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES ('legacy-secret', 's', 'secret', 'password=hunter2', ?, NULL)",
                (time.time(),),
            )
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        real_scan = cache_module.privacy.contains_sensitive_content
        steal_attempts: list[bool] = []

        def _steal_the_token_whenever_possible(text: str, *args: object) -> bool:
            if text == "password=hunter2":
                # A peer that publishes over every token it can reach. On the
                # last attempt the reservation is already held, so its write
                # cannot land and it gives up rather than waiting it out.
                peer = sqlite3.connect(str(db_path), timeout=0.05)
                try:
                    peer.execute(
                        "UPDATE proxy_cache_meta SET value = 'other-policy' WHERE key = ?",
                        (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
                    )
                    peer.commit()
                    steal_attempts.append(True)
                except sqlite3.OperationalError:
                    steal_attempts.append(False)
                finally:
                    peer.close()
            return real_scan(text, *args)

        monkeypatch.setattr(
            cache_module.privacy, "contains_sensitive_content", _steal_the_token_whenever_possible
        )

        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            assert cache._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
            assert (
                cache._db.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[
                    0
                ]
                == 0
            )
        finally:
            cache.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()
        # Positive control: the peer really did supersede the unlocked attempt
        # (first scan) and really was locked out of every scan the final
        # attempt made while holding the reservation.
        assert steal_attempts[0] is True
        assert steal_attempts[1:] and not any(steal_attempts[1:])

    def test_peer_policy_dequeue_is_purged_at_this_build_next_startup(self, tmp_path, monkeypatch):
        """Bound the damage a differently-policed peer can do.

        Two builds sharing a store share one stamp slot, so the last
        initializer to publish is the one whose ``set()`` may dequeue. A row
        the older build calls clean and this build calls sensitive can
        therefore end up stored and unqueued. What must not happen is this
        build later CERTIFYING it: the stamp it finds is the peer's, so its
        next startup runs the full sweep and purges the row — the same bound
        as the unconditional startup sweep this design replaced, with the
        read-side guard in ``get()`` covering the interval.
        """
        db_path = tmp_path / "peer_policy_dequeue.db"
        this_build = ProxyCache(db_path, max_entries=100)
        this_build.initialize()
        this_build.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

        real_scan = cache_module.privacy.contains_sensitive_content
        with monkeypatch.context() as older_build:
            older_build.setattr(cache_module, "_privacy_policy_fingerprint", lambda: "older-policy")
            older_build.setattr(
                cache_module.privacy,
                "contains_sensitive_content",
                lambda text, *args: False if "password=hunter2" in text else real_scan(text, *args),
            )
            peer = ProxyCache(db_path, max_entries=100)
            peer.initialize()
            try:
                peer.set("s", "t", {}, "password=hunter2", ttl_seconds=None)
            finally:
                peer.close()

        check = sqlite3.connect(str(db_path))
        try:
            # Positive control for the premise: the peer's stamp matched its
            # own policy, so it really did dequeue its own write.
            assert check.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 1
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
        finally:
            check.close()
        assert _read_privacy_policy_stamp(db_path) == "older-policy"

        restarted = ProxyCache(db_path, max_entries=100)
        restarted.initialize()
        try:
            assert restarted._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            restarted.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_triggers_swapped_during_the_sweep_force_a_reservation_held_repair(
        self, tmp_path, monkeypatch
    ):
        """Trigger identity has to be checked where the stamp is published.

        A build with different trigger text can install it AFTER any earlier
        validation. If the repair then published this build's fingerprint, a
        later same-build opener would take the queue-only fast path over a row
        the foreign trigger never queued and nothing ever scanned — a false
        certification, not merely a delayed purge.
        """
        db_path = tmp_path / "trigger_swap_during_sweep.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
            seed.set("s", "target", {}, "harmless body", ttl_seconds=None)
        finally:
            seed.close()
        target_key = seed.key_for("s", "target", {})

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        real_scan = cache_module.privacy.contains_sensitive_content
        swapped: list[str] = []

        def _swap_triggers_mid_sweep(text: str, *args: object) -> bool:
            if text == "ordinary cached response" and not swapped:
                swapped.append(text)
                peer = sqlite3.connect(str(db_path), timeout=5.0)
                try:
                    # Another build installs its own narrower trigger, then a
                    # writer makes an update that trigger does not queue.
                    peer.execute("DROP TRIGGER proxy_cache_privacy_track_body_update")
                    peer.execute(
                        "CREATE TRIGGER proxy_cache_privacy_track_body_update "
                        "AFTER UPDATE OF cache_key ON proxy_cache BEGIN SELECT 1; END"
                    )
                    peer.execute(
                        "UPDATE proxy_cache SET result = 'password=hunter2' WHERE cache_key = ?",
                        (target_key,),
                    )
                    peer.commit()
                    assert (
                        peer.execute(
                            "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
                        ).fetchone()[0]
                        == 0
                    )  # positive control: the write really went untracked
                finally:
                    peer.close()
            return real_scan(text, *args)

        monkeypatch.setattr(
            cache_module.privacy, "contains_sensitive_content", _swap_triggers_mid_sweep
        )

        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            assert (
                cache._db.execute(
                    "SELECT COUNT(*) FROM proxy_cache WHERE cache_key = ?", (target_key,)
                ).fetchone()[0]
                == 0
            )
        finally:
            cache.close()
        assert swapped  # the race really ran
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

        check = sqlite3.connect(str(db_path))
        try:
            assert cache_module._installed_triggers_are_current(check)
        finally:
            check.close()

    def test_stale_delete_trigger_does_not_abort_initialization(self, tmp_path):
        """No DML on proxy_cache before the triggers are this build's.

        The startup purges run against whatever triggers the database is
        carrying. A stale one that raises would abort initialization — and the
        repair that would have removed it never runs, so every open fails the
        same way.
        """
        db_path = tmp_path / "stale_delete_trigger.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "expired", {}, "ordinary cached response", ttl_seconds=60.0)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("DROP TRIGGER proxy_cache_privacy_track_delete")
            raw.execute(
                "CREATE TRIGGER proxy_cache_privacy_track_delete AFTER DELETE ON proxy_cache "
                "BEGIN SELECT RAISE(ABORT, 'stale trigger'); END"
            )
            # Make the seeded row due for the startup expiry purge.
            raw.execute("UPDATE proxy_cache SET created_at = ?", (time.time() - 600.0,))
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
            assert cache_module._installed_triggers_are_current(reopened._db)
        finally:
            reopened.close()

    def test_obsolete_extra_trigger_is_removed(self, tmp_path):
        """Currentness counts every owned trigger, so removal must too.

        A build that shipped a fourth trigger leaves one behind that no static
        drop list names. It would keep running, and the currentness check would
        stay false forever — forcing the reservation-held full sweep on every
        open, the exact cost the stamp exists to avoid.
        """
        db_path = tmp_path / "obsolete_extra_trigger.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        cache.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "CREATE TRIGGER proxy_cache_privacy_track_legacy_extra "
                "AFTER INSERT ON proxy_cache BEGIN SELECT 1; END"
            )
            raw.commit()
            assert not cache_module._installed_triggers_are_current(raw)  # positive control
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert cache_module._installed_triggers_are_current(reopened._db)
            assert (
                reopened._db.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
                    "AND name = 'proxy_cache_privacy_track_legacy_extra'"
                ).fetchone()[0]
                == 0
            )
        finally:
            reopened.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_near_match_trigger_of_another_component_survives(self, tmp_path):
        """Ownership is a literal prefix, not a LIKE pattern.

        Every underscore in the prefix is a single-character wildcard to LIKE,
        so a pattern match would also select — and this store would DROP — a
        trigger another component named with hyphens in the same database.
        """
        db_path = tmp_path / "near_match_trigger.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        cache.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("CREATE TABLE IF NOT EXISTS other_component (id INTEGER PRIMARY KEY)")
            raw.execute(
                'CREATE TRIGGER "proxy-cache-privacy-track-external" '
                "AFTER INSERT ON other_component BEGIN SELECT 1; END"
            )
            # An owned trigger to remove in the same open, so the drop path
            # really runs rather than short-circuiting on "already current".
            raw.execute(
                "CREATE TRIGGER proxy_cache_privacy_track_legacy_extra "
                "AFTER INSERT ON proxy_cache BEGIN SELECT 1; END"
            )
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            surviving = {
                name
                for (name,) in reopened._db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                )
            }
            assert "proxy-cache-privacy-track-external" in surviving
            assert "proxy_cache_privacy_track_legacy_extra" not in surviving
            assert cache_module._installed_triggers_are_current(reopened._db)
        finally:
            reopened.close()

    def test_expired_rows_are_deleted_before_any_body_is_scanned(self, tmp_path, monkeypatch):
        """The stamp exists to avoid scanning bodies; don't scan doomed ones.

        Expired and transient-key rows are deleted by pure SQL. Sweeping first
        would run every privacy pattern over the very bodies that SQL is about
        to delete, and would hold the write reservation longer doing it.
        """
        db_path = tmp_path / "purge_before_scan.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "expired", {}, "doomed expired body", ttl_seconds=60.0)
            seed.set("s", "live", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE proxy_cache SET created_at = ? WHERE tool = 'expired'",
                (time.time() - 600.0,),
            )
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        scanned: list[str] = []
        real_scan = cache_module.privacy.contains_sensitive_content

        def _recording_scan(text: str, *args: object) -> bool:
            scanned.append(text)
            return real_scan(text, *args)

        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _recording_scan)

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 1
        finally:
            reopened.close()
        assert "doomed expired body" not in scanned
        assert "ordinary cached response" in scanned  # positive control

    def test_odd_cased_owned_triggers_are_recognized_and_replaced(self, tmp_path):
        """SQLite identifiers are case-insensitive; ownership must be too.

        A trigger stored as PROXY_CACHE_PRIVACY_TRACK_DELETE is one of this
        store's and fires as one. Missing it means calling the store current
        while running it — and a CREATE of the canonical name then collides
        with the case variant instead of replacing it.
        """
        db_path = tmp_path / "odd_cased_triggers.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            cache.set("s", "t", {}, "ordinary cached response", ttl_seconds=60.0)
        finally:
            cache.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("DROP TRIGGER proxy_cache_privacy_track_delete")
            raw.execute("DROP TRIGGER proxy_cache_privacy_track_insert")
            raw.execute(
                "CREATE TRIGGER PROXY_CACHE_PRIVACY_TRACK_DELETE AFTER DELETE ON proxy_cache "
                "BEGIN SELECT RAISE(ABORT, 'stale upper-cased trigger'); END"
            )
            raw.execute(
                "CREATE TRIGGER Proxy_Cache_Privacy_Track_Insert AFTER INSERT ON proxy_cache "
                "BEGIN SELECT 1; END"
            )
            raw.execute("UPDATE proxy_cache SET created_at = ?", (time.time() - 600.0,))
            raw.commit()
            # Positive control: a case-sensitive ownership test calls this
            # database current, which is exactly the bug.
            assert not cache_module._installed_triggers_are_current(raw)
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert cache_module._installed_triggers_are_current(reopened._db)
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
            names = {
                name
                for (name,) in reopened._db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                )
            }
            assert names == {
                "proxy_cache_privacy_track_insert",
                "proxy_cache_privacy_track_body_update",
                "proxy_cache_privacy_track_delete",
            }
        finally:
            reopened.close()

    def test_matching_stamp_purges_secret_inserted_by_legacy_writer(self, tmp_path):
        db_path = tmp_path / "legacy_secrets.db"
        bootstrap = sqlite3.connect(str(db_path))
        try:
            bootstrap.execute(cache_module._CREATE_TABLE)
            bootstrap.execute(f"PRAGMA user_version = {cache_module._KEY_SCHEMA_VERSION}")
            bootstrap.commit()
        finally:
            bootstrap.close()

        # Open and prime the legacy connection before the new initializer
        # installs its triggers, matching a still-running pre-gate process.
        legacy_writer = sqlite3.connect(str(db_path))
        try:
            assert legacy_writer.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0

            seed = ProxyCache(db_path, max_entries=100)
            seed.initialize()
            try:
                seed.set("s", "plain", {}, "ordinary cached response", ttl_seconds=None)
            finally:
                seed.close()

            # This writer knows neither the policy stamp nor the unverified-key
            # queue, but the database trigger still observes its insert.
            legacy_writer.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "legacy-opaque-key",
                    "s",
                    "sec",
                    "login password=hunter2",
                    time.time(),
                    None,
                ),
            )
            legacy_writer.commit()
        finally:
            legacy_writer.close()

        # Re-open the SAME db: the startup purge runs in initialize().
        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            remaining = {
                row[0] for row in reopened._db.execute("SELECT tool FROM proxy_cache").fetchall()
            }
            assert remaining == {"plain"}  # proved before ``get`` can evict
            assert reopened.get("s", "sec", {}) is None
            assert reopened.get("s", "plain", {}) == "ordinary cached response"
            assert (
                reopened._db.execute(
                    "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
                ).fetchone()[0]
                == 0
            )
        finally:
            reopened.close()

    def test_matching_stamp_purges_verified_row_overwritten_by_legacy_writer(self, tmp_path):
        db_path = tmp_path / "legacy_update.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "t", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute("UPDATE proxy_cache SET result = 'login password=hunter2' WHERE tool = 't'")
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            reopened.close()

    def test_matching_stamp_checks_clean_legacy_row_only_once(self, tmp_path, monkeypatch):
        db_path = tmp_path / "clean_legacy_insert.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES ('legacy-key', 's', 't', 'ordinary legacy response', ?, NULL)",
                (time.time(),),
            )
            raw.commit()
        finally:
            raw.close()

        scan_calls: list[str] = []
        real_scan = cache_module.privacy.contains_sensitive_content

        def _scan_spy(text: str, *args: object) -> bool:
            scan_calls.append(text)
            return real_scan(text, *args)

        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _scan_spy)

        first = ProxyCache(db_path, max_entries=100)
        first.initialize()
        first.close()
        assert scan_calls == ["ordinary legacy response"]

        scan_calls.clear()
        second = ProxyCache(db_path, max_entries=100)
        second.initialize()
        second.close()
        assert scan_calls == []

    def test_current_writer_dequeues_its_verified_row(self, tmp_path):
        db_path = tmp_path / "current_writer.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            cache.set("s", "t", {}, "ordinary cached response", ttl_seconds=None)
            assert (
                cache._db.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[
                    0
                ]
                == 0
            )
        finally:
            cache.close()

    def test_older_writer_leaves_row_queued_under_newer_policy_stamp(self, tmp_path, monkeypatch):
        db_path = tmp_path / "rolling_policy_upgrade.db"
        future_policy_fingerprint = "future-policy-fingerprint"
        future_secret = "future-policy-sensitive-marker"
        older_writer = ProxyCache(db_path, max_entries=100)
        older_writer.initialize()
        try:
            older_writer._db.execute(
                "UPDATE proxy_cache_meta SET value = ? WHERE key = ?",
                (future_policy_fingerprint, cache_module._PRIVACY_POLICY_FINGERPRINT_KEY),
            )
            older_writer._db.commit()

            # The old policy accepts this body, but its trigger-created queue
            # entry must survive because a newer process owns the published
            # stamp and may classify the body differently.
            older_writer.set("s", "t", {}, future_secret, ttl_seconds=None)
            assert (
                older_writer._db.execute(
                    "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
                ).fetchone()[0]
                == 1
            )
        finally:
            older_writer.close()

        monkeypatch.setattr(
            cache_module, "_privacy_policy_fingerprint", lambda: future_policy_fingerprint
        )
        monkeypatch.setattr(
            cache_module.privacy,
            "contains_sensitive_content",
            lambda text, *args: future_secret in text,
        )

        newer_process = ProxyCache(db_path, max_entries=100)
        newer_process.initialize()
        try:
            assert newer_process._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
            assert (
                newer_process._db.execute(
                    "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
                ).fetchone()[0]
                == 0
            )
        finally:
            newer_process.close()

    def test_stale_policy_sweep_does_not_block_a_concurrent_writer(self, tmp_path, monkeypatch):
        """The full sweep must not hold the write reservation (#872).

        Scanning every body is the one piece of work proportional to cache
        volume. Holding ``BEGIN IMMEDIATE`` across it makes a peer opener fail
        on ``busy_timeout`` — and ``server.py`` answers that by running with
        ``proxy_cache = None`` for the rest of the process's life. The trigger
        queue, not the lock, is what keeps a racing write from being vouched
        for by the stamp this repair publishes.
        """
        db_path = tmp_path / "privacy_scan_writer_race.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        scan_started = threading.Event()
        release_scan = threading.Event()
        writer_committed = threading.Event()
        errors: list[BaseException] = []
        real_scan = cache_module.privacy.contains_sensitive_content

        def _blocking_scan(text: str, *args: object) -> bool:
            if text == "ordinary cached response":
                scan_started.set()
                assert release_scan.wait(timeout=5.0)
            return real_scan(text, *args)

        def _initialize() -> None:
            cache = ProxyCache(db_path, max_entries=100)
            try:
                cache.initialize()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                cache.close()

        def _legacy_write() -> None:
            writer = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                writer.execute(
                    "INSERT INTO proxy_cache "
                    "(cache_key, server, tool, result, created_at, ttl_seconds) "
                    "VALUES ('racing-legacy-key', 's', 'secret', "
                    "'password=hunter2', ?, NULL)",
                    (time.time(),),
                )
                writer.commit()
                writer_committed.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                writer.close()

        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _blocking_scan)
        initializer = threading.Thread(target=_initialize)
        initializer.start()
        assert scan_started.wait(timeout=5.0)

        legacy_writer = threading.Thread(target=_legacy_write)
        legacy_writer.start()
        # The whole point: this commit lands WHILE the sweep is parked.
        assert writer_committed.wait(timeout=5.0)

        release_scan.set()
        initializer.join(timeout=5.0)
        legacy_writer.join(timeout=5.0)
        assert not initializer.is_alive()
        assert not legacy_writer.is_alive()
        assert errors == []
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

        check = sqlite3.connect(str(db_path))
        try:
            # The racing secret arrived after the sweep read the table, so the
            # sweep never judged it — the queue did, under the reservation, in
            # the same transaction that published the stamp.
            assert check.execute("SELECT tool FROM proxy_cache").fetchall() == [("clean",)]
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
        finally:
            check.close()

    def test_body_rewritten_during_sweep_is_rejudged_from_the_queue(self, tmp_path, monkeypatch):
        """A verdict from the unlocked sweep must not outlive the body it read.

        With the sweep outside the reservation, a row it judged sensitive can
        be rewritten before the reservation is taken. The queue entry that
        rewrite leaves behind decides the row instead; deleting on the sweep's
        stale verdict would evict a row whose stored body is clean.
        """
        db_path = tmp_path / "privacy_scan_rewrite.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "INSERT INTO proxy_cache "
                "(cache_key, server, tool, result, created_at, ttl_seconds) "
                "VALUES ('rewritten-key', 's', 'secret', 'password=hunter2', ?, NULL)",
                (time.time(),),
            )
            raw.execute(
                "UPDATE proxy_cache_meta SET value = 'stale' WHERE key = ?",
                (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
            )
            raw.commit()
        finally:
            raw.close()

        scan_started = threading.Event()
        release_scan = threading.Event()
        errors: list[BaseException] = []
        real_scan = cache_module.privacy.contains_sensitive_content

        def _blocking_scan(text: str, *args: object) -> bool:
            if text == "password=hunter2":
                scan_started.set()
                assert release_scan.wait(timeout=5.0)
            return real_scan(text, *args)

        def _initialize() -> None:
            cache = ProxyCache(db_path, max_entries=100)
            try:
                cache.initialize()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                cache.close()

        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _blocking_scan)
        initializer = threading.Thread(target=_initialize)
        initializer.start()
        assert scan_started.wait(timeout=5.0)

        rewriter = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            rewriter.execute(
                "UPDATE proxy_cache SET result = 'harmless replacement' "
                "WHERE cache_key = 'rewritten-key'"
            )
            rewriter.commit()
        finally:
            rewriter.close()

        release_scan.set()
        initializer.join(timeout=5.0)
        assert not initializer.is_alive()
        assert errors == []

        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute(
                "SELECT result FROM proxy_cache WHERE cache_key = 'rewritten-key'"
            ).fetchone() == ("harmless replacement",)
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
        finally:
            check.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_reopen_replaces_stale_trigger_bodies(self, tmp_path):
        """Trigger semantics must be upgradable on an existing database.

        ``CREATE TRIGGER IF NOT EXISTS`` is a no-op wherever the trigger
        already exists, so a change to what the queue tracks would never reach
        an installed database — and the policy stamp would then assert a
        policy the stored triggers do not implement. Bumping the epoch cannot
        fix that: it forces one rescan, not new trigger text.
        """
        db_path = tmp_path / "trigger_upgrade.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        cache.close()

        raw = sqlite3.connect(str(db_path))
        try:
            # Stand in for a previous release's trigger: same name, narrower
            # body (tracks nothing).
            raw.execute("DROP TRIGGER proxy_cache_privacy_track_body_update")
            raw.execute(
                "CREATE TRIGGER proxy_cache_privacy_track_body_update "
                "AFTER UPDATE OF result ON proxy_cache BEGIN SELECT 1; END"
            )
            raw.commit()
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            reopened.set("s", "t", {}, "ordinary cached response", ttl_seconds=None)
            key = reopened.key_for("s", "t", {})
            assert (
                reopened._db.execute(
                    "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
                ).fetchone()[0]
                == 0
            )
            raw = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                raw.execute(
                    "UPDATE proxy_cache SET result = 'rewritten out of band' WHERE cache_key = ?",
                    (key,),
                )
                raw.commit()
            finally:
                raw.close()
            # Only the recreated trigger queues this out-of-band body update.
            assert reopened._db.execute(
                "SELECT cache_key FROM proxy_cache_privacy_unverified"
            ).fetchall() == [(key,)]
        finally:
            reopened.close()

    def test_older_policy_writer_racing_the_sweep_is_not_vouched_for(self, tmp_path, monkeypatch):
        """A repair token must stand while the sweep runs unlocked.

        During a rolling upgrade a live older-policy process keeps calling
        ``set()``. If the OLD stamp were still published while the sweep runs,
        that writer's dequeue would match it and remove its own key from the
        queue — so a body the old policy considers clean and the new policy
        flags would be neither swept (it arrived after the snapshot) nor
        queued, and this initializer would publish the new stamp over it.
        """
        db_path = tmp_path / "older_policy_writer_race.db"
        seed = ProxyCache(db_path, max_entries=100)
        seed.initialize()
        try:
            seed.set("s", "clean", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            seed.close()

        old_fingerprint = "old-policy-fingerprint"
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE proxy_cache_meta SET value = ? WHERE key = ?",
                (old_fingerprint, cache_module._PRIVACY_POLICY_FINGERPRINT_KEY),
            )
            raw.commit()
        finally:
            raw.close()

        writer_thread_name = "older-policy-writer"
        real_fingerprint = _privacy_policy_fingerprint()
        real_scan = cache_module.privacy.contains_sensitive_content
        scan_started = threading.Event()
        release_scan = threading.Event()
        writer_done = threading.Event()
        errors: list[BaseException] = []

        def _thread_local_fingerprint() -> str:
            # The writer is a separate PROCESS in production; here it is the
            # one thread whose build predates the new pattern.
            if threading.current_thread().name == writer_thread_name:
                return old_fingerprint
            return real_fingerprint

        def _thread_local_scan(text: str, *args: object) -> bool:
            if threading.current_thread().name == writer_thread_name:
                return False  # the older policy has no pattern for this body
            if text == "ordinary cached response":
                scan_started.set()
                assert release_scan.wait(timeout=5.0)
            return real_scan(text, *args)

        monkeypatch.setattr(cache_module, "_privacy_policy_fingerprint", _thread_local_fingerprint)
        monkeypatch.setattr(cache_module.privacy, "contains_sensitive_content", _thread_local_scan)

        def _initialize() -> None:
            cache = ProxyCache(db_path, max_entries=100)
            try:
                cache.initialize()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                cache.close()

        def _older_policy_write() -> None:
            # A process that initialized before this one: only its ``set()``
            # path is under test, so it opens the store directly.
            writer = ProxyCache(db_path, max_entries=100)
            writer._db = sqlite3.connect(str(db_path), check_same_thread=False, timeout=5.0)
            writer._key = load_key(key_path_for(db_path))
            try:
                writer.set("s", "racy", {}, "password=hunter2", ttl_seconds=None)
                writer_done.set()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)
            finally:
                writer.close()

        initializer = threading.Thread(target=_initialize)
        initializer.start()
        assert scan_started.wait(timeout=5.0)

        writer = threading.Thread(target=_older_policy_write, name=writer_thread_name)
        writer.start()
        assert writer_done.wait(timeout=5.0)

        release_scan.set()
        initializer.join(timeout=5.0)
        writer.join(timeout=5.0)
        assert not initializer.is_alive()
        assert not writer.is_alive()
        assert errors == []

        check = sqlite3.connect(str(db_path))
        try:
            assert check.execute("SELECT tool FROM proxy_cache").fetchall() == [("clean",)]
            assert (
                check.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
        finally:
            check.close()
        assert _read_privacy_policy_stamp(db_path) == real_fingerprint

    def test_replaced_triggers_invalidate_the_policy_stamp(self, tmp_path):
        """Restoring the triggers is not enough — the stamp must be dropped.

        A write the previous trigger failed to queue is invisible to the fast
        path, so a reopen that merely recreates the trigger would find a
        matching stamp, skip the sweep, and leave that row vouched for.
        """
        db_path = tmp_path / "stale_trigger_missed_write.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            cache.set("s", "t", {}, "ordinary cached response", ttl_seconds=None)
        finally:
            cache.close()
        key = cache.key_for("s", "t", {})

        raw = sqlite3.connect(str(db_path))
        try:
            # A previous release's trigger, narrow enough to miss this update.
            raw.execute("DROP TRIGGER proxy_cache_privacy_track_body_update")
            raw.execute(
                "CREATE TRIGGER proxy_cache_privacy_track_body_update "
                "AFTER UPDATE OF result ON proxy_cache BEGIN SELECT 1; END"
            )
            raw.execute(
                "UPDATE proxy_cache SET result = 'password=hunter2' WHERE cache_key = ?",
                (key,),
            )
            raw.commit()
            # Positive control: the write really did go untracked.
            assert (
                raw.execute("SELECT COUNT(*) FROM proxy_cache_privacy_unverified").fetchone()[0]
                == 0
            )
            assert (
                raw.execute(
                    "SELECT value FROM proxy_cache_meta WHERE key = ?",
                    (cache_module._PRIVACY_POLICY_FINGERPRINT_KEY,),
                ).fetchone()[0]
                == _privacy_policy_fingerprint()
            )
        finally:
            raw.close()

        reopened = ProxyCache(db_path, max_entries=100)
        reopened.initialize()
        try:
            assert reopened._db.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0] == 0
        finally:
            reopened.close()
        assert _read_privacy_policy_stamp(db_path) == _privacy_policy_fingerprint()

    def test_get_refuses_and_evicts_sensitive_row_written_after_startup(self, tmp_path):
        # An older still-running pre-gate process (or an external SQL writer)
        # can insert AFTER this process's startup purge ran — the read-side
        # guard must refuse to serve the row and evict it.
        db_path = tmp_path / "live_writer.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            raw = sqlite3.connect(str(db_path))
            try:
                raw.execute(
                    "INSERT INTO proxy_cache "
                    "(cache_key, server, tool, result, created_at, ttl_seconds) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        cache.key_for("s", "sec", {}),
                        "s",
                        "sec",
                        "login password=hunter2",
                        time.time(),
                        None,
                    ),
                )
                raw.commit()
            finally:
                raw.close()

            assert cache.get("s", "sec", {}) is None

            # Evicted, not just hidden: the row is gone from the table.
            check = sqlite3.connect(str(db_path))
            try:
                count = check.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0]
            finally:
                check.close()
            assert count == 0
        finally:
            cache.close()

    def test_get_evicts_expired_sensitive_row(self, tmp_path):
        # The sensitivity check must run BEFORE the expiry check: an
        # already-expired sensitive row would otherwise return a miss while
        # the secret keeps resting on disk until the next startup purge.
        db_path = tmp_path / "expired_secret.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            raw = sqlite3.connect(str(db_path))
            try:
                raw.execute(
                    "INSERT INTO proxy_cache "
                    "(cache_key, server, tool, result, created_at, ttl_seconds) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        cache.key_for("s", "sec", {}),
                        "s",
                        "sec",
                        "login password=hunter2",
                        time.time() - 100.0,
                        1.0,
                    ),
                )
                raw.commit()
            finally:
                raw.close()

            assert cache.get("s", "sec", {}) is None

            check = sqlite3.connect(str(db_path))
            try:
                count = check.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0]
            finally:
                check.close()
            assert count == 0
        finally:
            cache.close()

    def test_get_serves_miss_when_eviction_is_blocked(self, tmp_path):
        # A concurrent writer holding the SQLite write lock makes the
        # privacy-eviction DELETE raise OperationalError; get() must degrade
        # to a plain miss (never propagate), keep the row for a later sweep,
        # and evict it once the writer releases the lock.
        db_path = tmp_path / "blocked_eviction.db"
        cache = ProxyCache(db_path, max_entries=100)
        cache.initialize()
        try:
            assert cache._db is not None
            # Shrink the busy timeout so the blocked DELETE fails fast
            # instead of stalling the test for the 3 s default.
            cache._db.execute("PRAGMA busy_timeout=50")

            raw = sqlite3.connect(str(db_path))
            try:
                raw.execute(
                    "INSERT INTO proxy_cache "
                    "(cache_key, server, tool, result, created_at, ttl_seconds) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        cache.key_for("s", "sec", {}),
                        "s",
                        "sec",
                        "login password=hunter2",
                        time.time(),
                        None,
                    ),
                )
                raw.commit()

                raw.execute("BEGIN IMMEDIATE")  # hold the write lock
                assert cache.get("s", "sec", {}) is None  # miss, no raise
                count = raw.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0]
                assert count == 1  # eviction failed, row still present
                raw.rollback()  # release the lock
            finally:
                raw.close()

            assert cache.get("s", "sec", {}) is None  # retried eviction
            check = sqlite3.connect(str(db_path))
            try:
                count = check.execute("SELECT COUNT(*) FROM proxy_cache").fetchone()[0]
            finally:
                check.close()
            assert count == 0
        finally:
            cache.close()


class TestMakeKey:
    def test_deterministic(self):
        k1 = _mk("s", "t", {"a": 1, "b": 2})
        k2 = _mk("s", "t", {"a": 1, "b": 2})
        assert k1 == k2

    def test_arg_order_independent(self):
        k1 = _mk("s", "t", {"a": 1, "b": 2})
        k2 = _mk("s", "t", {"b": 2, "a": 1})
        assert k1 == k2

    def test_different_args_different_keys(self):
        k1 = _mk("s", "t", {"a": 1})
        k2 = _mk("s", "t", {"a": 2})
        assert k1 != k2

    def test_context_query_changes_key(self):
        # The stored body is the COMPRESSED response and compression is
        # query-aware (BM25 budgets), so two calls that differ only in query
        # context must never share a row.
        base = _mk("s", "t", {"a": 1})
        q1 = _mk("s", "t", {"a": 1}, context_query="find auth code")
        q2 = _mk("s", "t", {"a": 1}, context_query="billing systems")
        assert len({base, q1, q2}) == 3

    def test_context_query_none_empty_and_null_string_distinct(self):
        # JSON-encoding the query keeps the "no query" sentinel distinct from
        # both the empty string and the literal string "null".
        absent = _mk("s", "t", {})
        empty = _mk("s", "t", {}, context_query="")
        null_str = _mk("s", "t", {}, context_query="null")
        assert len({absent, empty, null_str}) == 3

    def test_config_fingerprint_changes_key(self):
        fp_a = _mk("s", "t", {"a": 1}, config_fingerprint="aaa")
        fp_b = _mk("s", "t", {"a": 1}, config_fingerprint="bbb")
        default = _mk("s", "t", {"a": 1})
        assert len({fp_a, fp_b, default}) == 3

    def test_same_components_same_key(self):
        k1 = _mk("s", "t", {"a": 1}, context_query="q", config_fingerprint="fp")
        k2 = _mk("s", "t", {"a": 1}, context_query="q", config_fingerprint="fp")
        assert k1 == k2

    def test_identically_serialized_args_share_a_row_on_purpose(self):
        """The key is injective over the SERIALIZED tuple, not Python identity.

        Two argument trees that ``json.dumps`` renders identically map to one
        key by design, because that same rendering is what goes out to the
        upstream tool: it cannot tell these pairs apart and owes them the same
        response. Splitting them would split rows that must not be split, so
        this is pinned as intended behavior rather than left to read as a gap
        in the framing above.
        """
        pairs = [
            ({"x": (1, 2)}, {"x": [1, 2]}),  # both serialize to [1, 2]
            ({"x": {1: "a"}}, {"x": {"1": "a"}}),  # int keys coerce to strings
        ]
        for left, right in pairs:
            assert json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
            assert _mk("s", "t", left) == _mk("s", "t", right)

    def test_component_boundaries_are_framed(self):
        # An unframed join lets a NUL inside one component shift the boundary:
        # ("a\0b", "c") and ("a", "b\0c") joined with "\0" are the same string,
        # so one call's cached row answered the other's (#784 case 1). Nothing
        # on the path rejects a NUL in an upstream server or tool name.
        assert _mk("a\0b", "c", {}) != _mk("a", "b\0c", {})

    def test_nul_cannot_shift_across_distant_boundaries(self):
        # The framing property must hold across EVERY boundary, not just the
        # adjacent server/tool pair. ``json.dumps`` never emits a raw NUL of
        # its own, so before framing, tool and config_fingerprint could trade
        # content straight across the args serialization sitting between them:
        # both of these joined to ``4\0s\0t\0{}\0{}\0f\0null``.
        k1 = _mk("s", "t\0{}", {}, config_fingerprint="f")
        k2 = _mk("s", "t", {}, config_fingerprint="{}\0f")
        assert k1 != k2

    def test_astral_scalar_does_not_alias_a_lone_surrogate_pair(self):
        # ``ensure_ascii=True`` renders U+10000 as the twelve-character
        # text ``\ud800\udc00`` — byte-identical to what it renders for
        # a caller string holding those two lone code units, so the astral
        # argument collided with the crafted pair (#784 case 2).
        # ``chr()`` because a JSON boundary merges the pair on decode; the two
        # code units have to be built in-process, which is also how they reach
        # this function in production.
        pair = chr(0xD800) + chr(0xDC00)
        scalar = chr(0x10000)
        assert pair != scalar
        assert _mk("s", "t", {"x": pair}) != _mk("s", "t", {"x": scalar})
        assert _mk("s", "t", {}, context_query=pair) != _mk("s", "t", {}, context_query=scalar)


class TestKeyComponentsRoundtrip:
    def test_same_args_different_query_are_separate_entries(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "for-q1", ttl_seconds=60.0, context_query="q1")
        proxy_cache.set("s", "t", {"a": 1}, "for-q2", ttl_seconds=60.0, context_query="q2")
        assert proxy_cache.get("s", "t", {"a": 1}, context_query="q1") == "for-q1"
        assert proxy_cache.get("s", "t", {"a": 1}, context_query="q2") == "for-q2"
        assert proxy_cache.get("s", "t", {"a": 1}) is None  # no-query key untouched

    def test_nul_shifted_names_are_separate_rows(self, proxy_cache: ProxyCache):
        # The live shape of the framing collision (#784): before the framed
        # derivation the second write landed on the first's row and the first
        # caller read back the second's body.
        proxy_cache.set("a\0b", "c", {}, "first", ttl_seconds=60.0)
        proxy_cache.set("a", "b\0c", {}, "second", ttl_seconds=60.0)
        assert proxy_cache.get("a\0b", "c", {}) == "first"
        assert proxy_cache.get("a", "b\0c", {}) == "second"

    def test_fingerprint_mismatch_is_a_miss(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "old-config", ttl_seconds=60.0, config_fingerprint="v1")
        assert proxy_cache.get("s", "t", {"a": 1}, config_fingerprint="v2") is None
        assert proxy_cache.get("s", "t", {"a": 1}, config_fingerprint="v1") == "old-config"

    def test_invalidate_targets_matching_components_only(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "for-q1", ttl_seconds=60.0, context_query="q1")
        proxy_cache.set("s", "t", {"a": 1}, "for-q2", ttl_seconds=60.0, context_query="q2")
        proxy_cache.invalidate("s", "t", {"a": 1}, context_query="q1")
        assert proxy_cache.get("s", "t", {"a": 1}, context_query="q1") is None
        assert proxy_cache.get("s", "t", {"a": 1}, context_query="q2") == "for-q2"

    def test_ttl_zero_self_heal_deletes_matching_component_row(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "live", ttl_seconds=60.0, context_query="q1")
        # ttl<=0 is do-not-store but must delete the existing row for the SAME
        # key components.
        proxy_cache.set("s", "t", {"a": 1}, "ignored", ttl_seconds=0.0, context_query="q1")
        assert proxy_cache.get("s", "t", {"a": 1}, context_query="q1") is None


class TestKeySchemaVersionPurge:
    def test_pre_versioning_rows_are_purged_once(self, tmp_path):
        """Rows written before the key-schema bump are opaque hashes no current
        lookup can produce — dead weight that never expires for ``ttl NULL``
        rows. ``initialize()`` purges them exactly once via ``user_version``."""
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        # Simulate a legacy database: rows present but user_version still 0.
        cache.set("s", "t", {"a": 1}, "v1-row", ttl_seconds=None)
        cache._db.execute("PRAGMA user_version = 0")
        cache._db.commit()
        cache.close()

        reopened = ProxyCache(db_path, max_entries=10)
        reopened.initialize()
        try:
            assert reopened.stats()["total_entries"] == 0  # legacy rows wiped
            (version,) = reopened._db.execute("PRAGMA user_version").fetchone()
            assert version == 16
        finally:
            reopened.close()

    # v6 rows may hold a structured SELECTIVE/HYBRID success over its
    # serialized budget, served on a hit before any fit check (#1359); v7 rows
    # are keyed by a plain SHA-256 of the call (#1416); v8 rows may be missing
    # text an older cleaner removed between two text blocks (#1531, #1540); v9
    # predates merging blocks that share their annotations (#1120); v10 may
    # hold the SDK's full-body text copy in ``structuredContent`` (#1756); v11
    # may hold an upstream's reply to STM's ``_trace_id`` argument (#1813); v12
    # may hold ``""`` for a string ``extract_fields`` left out (#1855); v13 may
    # hold cut text where the strategy's output was complete JSON (#1868); v14 may
    # hold a flat object without the keys after its long string (#1846); v15 may
    # hold the same for an object with nested values (#1879).
    @pytest.mark.parametrize("old_version", [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15])
    def test_prior_rows_are_purged_by_current_version_without_touching_other_tables(
        self, tmp_path, old_version
    ):
        """Old rows lack identity/size/metadata/budget guarantees; other stores survive."""
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        cache.set("s", "t", {"a": 1}, "old-row", ttl_seconds=None)
        cache._db.execute("CREATE TABLE unrelated_metrics (value TEXT)")
        cache._db.execute("INSERT INTO unrelated_metrics VALUES ('keep')")
        cache._db.execute(f"PRAGMA user_version = {old_version}")
        cache._db.commit()
        cache.close()

        reopened = ProxyCache(db_path, max_entries=10)
        reopened.initialize()
        try:
            assert reopened.stats()["total_entries"] == 0
            (version,) = reopened._db.execute("PRAGMA user_version").fetchone()
            assert version == 16
            assert (
                reopened._db.execute("SELECT value FROM unrelated_metrics").fetchone()[0] == "keep"
            )
        finally:
            reopened.close()

    def test_current_version_rows_survive_reopen(self, tmp_path):
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()  # stamps user_version = _KEY_SCHEMA_VERSION
        cache.set("s", "t", {"a": 1}, "row", ttl_seconds=None)
        cache.close()

        reopened = ProxyCache(db_path, max_entries=10)
        reopened.initialize()
        try:
            assert reopened.get("s", "t", {"a": 1}) == "row"
        finally:
            reopened.close()

    def test_v2_table_reopen_wipes_and_adds_envelope_columns(self, tmp_path):
        """A v2-era database (old six-column table, user_version=2) is dropped
        and recreated on open: rows are gone and the recreated table carries
        the ``envelope_safe`` column."""
        db_path = tmp_path / "c.db"
        db = sqlite3.connect(str(db_path))
        db.execute(
            """
            CREATE TABLE proxy_cache (
                cache_key   TEXT    PRIMARY KEY,
                server      TEXT    NOT NULL,
                tool        TEXT    NOT NULL,
                result      TEXT    NOT NULL,
                created_at  REAL    NOT NULL,
                ttl_seconds REAL
            )
            """
        )
        db.execute(
            "INSERT INTO proxy_cache VALUES ('k', 's', 't', 'v2-row', ?, NULL)",
            (time.time(),),
        )
        db.execute("PRAGMA user_version = 2")
        db.commit()
        db.close()

        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        try:
            assert cache.stats()["total_entries"] == 0
            columns = {
                row[1] for row in cache._db.execute("PRAGMA table_info(proxy_cache)").fetchall()
            }
            assert "envelope_safe" in columns
            assert "envelope_json" in columns
            (version,) = cache._db.execute("PRAGMA user_version").fetchone()
            assert version == 16
        finally:
            cache.close()


class TestEnvelopeSafeMarker:
    """v3 rows carry ``envelope_safe=1``; unmarked rows are never served."""

    def _insert_unmarked_row(self, cache: ProxyCache, key: str, result: str) -> None:
        # Simulate an out-of-band writer (older binary / external SQL) that
        # names the pre-v3 columns only, leaving envelope_safe at DEFAULT 0.
        cache._db.execute(
            "INSERT INTO proxy_cache (cache_key, server, tool, result, created_at, ttl_seconds) "
            "VALUES (?, 's', 't', ?, ?, NULL)",
            (key, result, time.time()),
        )
        cache._db.commit()

    def test_set_get_round_trip_serves_marked_rows(self, proxy_cache: ProxyCache):
        proxy_cache.set("s", "t", {"a": 1}, "marked", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "marked"
        (flag,) = proxy_cache._db.execute("SELECT envelope_safe FROM proxy_cache").fetchone()
        assert flag == 1

    def test_unmarked_row_is_a_miss(self, proxy_cache: ProxyCache):
        key = proxy_cache.key_for("s", "t", {"a": 1})
        self._insert_unmarked_row(proxy_cache, key, "unmarked")
        assert proxy_cache.get("s", "t", {"a": 1}) is None

    def test_set_over_unmarked_row_re_marks_it(self, proxy_cache: ProxyCache):
        """The UPSERT's conflict branch must re-mark the row: without
        ``envelope_safe = excluded.envelope_safe`` an unmarked row upserted by
        ``set()`` would keep the 0 marker and miss forever."""
        key = proxy_cache.key_for("s", "t", {"a": 1})
        self._insert_unmarked_row(proxy_cache, key, "unmarked")
        proxy_cache.set("s", "t", {"a": 1}, "re-marked", ttl_seconds=60.0)
        assert proxy_cache.get("s", "t", {"a": 1}) == "re-marked"


# One from each end of the high and low surrogate blocks, matching the corpus
# in ``test_json_out.py`` so a range off by one at either boundary fails.
SURROGATES = ["\ud800", "\udbff", "\udc00", "\udfff"]


class TestSurrogateRoundTrip:
    """A stored lone surrogate must not come back as the code unit (#781).

    The writers escape, but a plain ``json.loads`` on the way out decodes the
    six characters ``\\ud800`` straight back into the unencodable code unit —
    which then raises at the next encode downstream rather than here. The
    pending store has scrubbed on read since #761; these are its siblings.
    """

    @pytest.mark.parametrize("surrogate", SURROGATES)
    def test_envelope_survives_the_round_trip(self, proxy_cache: ProxyCache, surrogate: str):
        proxy_cache.set(
            "s",
            "t",
            {"a": 1},
            "result",
            ttl_seconds=60.0,
            structured_content={"note": f"decision{surrogate}"},
            meta={"origin": f"trace{surrogate}"},
        )
        cached = proxy_cache.get("s", "t", {"a": 1})
        assert cached is not None and cached.structured_content is not None
        assert cached.meta is not None
        note = cached.structured_content["note"]
        origin = cached.meta["origin"]
        assert surrogate not in note and surrogate not in origin
        note.encode("utf-8")  # the call that used to raise
        origin.encode("utf-8")

    @pytest.mark.parametrize("surrogate", SURROGATES)
    def test_result_text_is_storable(self, proxy_cache: ProxyCache, surrogate: str):
        """``sqlite3`` encodes text parameters, so a raw one raised at execute.

        The caller catches ``Exception`` and leaves the response alone, so the
        cost was a silently uncached response and a warning per call — not a
        lost one. The body is content rather than an identity, so escaping it
        is right here where it would be wrong for the two names beside it.
        """
        proxy_cache.set("s", "t", {"a": 1}, f"answer{surrogate}", ttl_seconds=60.0)
        stored = proxy_cache.get("s", "t", {"a": 1})
        assert stored is not None
        assert surrogate not in stored
        stored.encode("utf-8")

    @pytest.mark.parametrize("surrogate", SURROGATES)
    def test_unencodable_identifier_is_not_cached(self, proxy_cache: ProxyCache, surrogate: str):
        """An identifier that cannot be a text parameter skips the store.

        Escaping it would be the wrong repair twice over: the row would no
        longer be reachable by its real name, and it would alias the distinct
        identifier spelled with those six literal characters. Not caching is
        the honest outcome, and the caller treats it as "response unaffected".
        """
        proxy_cache.set(f"srv{surrogate}", f"tool{surrogate}", {"a": 1}, "r", ttl_seconds=60.0)
        assert proxy_cache.get(f"srv{surrogate}", f"tool{surrogate}", {"a": 1}) is None
        assert proxy_cache.clear(server=f"srv{surrogate}") == 0

    @pytest.mark.parametrize("surrogate", SURROGATES)
    def test_key_does_not_alias_the_literal_escape(self, proxy_cache: ProxyCache, surrogate: str):
        """The digest must stay injective across the escaping helper's collision.

        ``escape_lone_surrogates`` maps the code unit and the six literal
        characters onto the same text by design, so deriving the key through
        it let one identifier's row answer for the other.
        """
        literal = f"srv\\u{ord(surrogate):04x}"
        assert _mk(f"srv{surrogate}", "t", {}) != _mk(literal, "t", {})

        proxy_cache.set(literal, "t", {}, "literal-body", ttl_seconds=60.0)
        assert proxy_cache.get(literal, "t", {}) == "literal-body"
        assert proxy_cache.get(f"srv{surrogate}", "t", {}) is None

    def test_key_derivation_matches_the_pinned_v7_shape(self):
        """The framed derivation, spelled out literally.

        Fails if the raw shape drifts without a ``_KEY_SCHEMA_VERSION`` bump —
        the way an existing entry becomes silently unreachable.
        """
        # The version is spelled out rather than read from the constant on
        # purpose: reading it would let a ``_KEY_SCHEMA_VERSION`` bump move
        # both sides together and pass, when a bump is exactly the event that
        # orphans every stored entry and must be acknowledged deliberately.
        # (v4 → v5 was such a bump: the framing fix #784 changed every key,
        # and the startup purge dropped the orphaned rows. v6 → v7 (#1359)
        # drops rows that may hold a structured result over its budget, and
        # v8 → v9 (#1540) rows a pre-#1531 cleaner wrote; v9 → v10 (#1120)
        # rows written before annotated blocks could be merged and stored;
        # v10 → v11 (#1756) rows holding the SDK's full-body text copy;
        # v11 → v12 (#1813) rows replying to STM's ``_trace_id`` argument;
        # v12 → v13 (#1855) rows where ``""`` can stand for a string that
        # ``extract_fields`` left out; v13 → v14 (#1868) rows holding cut text
        # that replaced a complete JSON result; v14 → v15 (#1846) rows where
        # ``truncate`` cut a flat object after its long string; v15 → v16
        # (#1879) the same for an object with nested values.)
        # Components chosen so BYTE length differs from character length in
        # three ways at once: a 3-byte CJK character, a 2-byte accented one,
        # and a lone surrogate that only ``surrogatepass`` can encode (3
        # bytes). A regression from ``len(data)`` to ``len(component)`` would
        # frame every one of them short and fail here — with ASCII-only
        # fixtures the two lengths coincide and the pin proves nothing.
        server, tool = "\uc11c\ubc84", "t\u00e9"
        args = {"k": "\u4e2d"}
        fingerprint = "fp\ud800"
        parts = [
            "16",
            server,
            tool,
            json.dumps(args, sort_keys=True, ensure_ascii=False),
            fingerprint,
            "null",
        ]
        raw = b"".join(
            f"{len(part.encode('utf-8', errors='surrogatepass'))}:".encode()
            + part.encode("utf-8", errors="surrogatepass")
            for part in parts
        )
        assert any(
            len(part.encode("utf-8", errors="surrogatepass")) != len(part) for part in parts
        ), "fixtures must make byte length differ from character length"
        # Keyed (#1416): HMAC-SHA256 under a subkey of the store key for the
        # row-key domain, over the same framed bytes.
        key = bytes(range(32))
        subkey = hmac.new(key, b"stm-cache-key-v1", hashlib.sha256).digest()
        assert (
            _make_key(server, tool, args, config_fingerprint=fingerprint, key=key)
            == hmac.new(subkey, raw, hashlib.sha256).hexdigest()
        )


def _unkeyed_v7_key(server: str, tool: str, args: dict, context_query: str | None = None) -> str:
    """The row key the previous release stored: a plain framed SHA-256."""
    return framed_digest(
        (
            "7",
            server,
            tool,
            json.dumps(args, sort_keys=True, ensure_ascii=False),
            "",
            json.dumps(context_query, ensure_ascii=False),
        )
    )


def _stored_keys(cache: ProxyCache) -> set[str]:
    assert cache._db is not None
    return {row[0] for row in cache._db.execute("SELECT cache_key FROM proxy_cache")}


class TestKeyedRowKeys:
    """Row keys are an HMAC under ``<db>.key``, which lives outside the DB (#1416)."""

    ARGS = {"query": "acme merger codename", "limit": 5}
    QUERY = "what did legal say about acme"

    def test_copied_db_cannot_confirm_a_guessed_call(self, tmp_path: Path) -> None:
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        try:
            cache.set(
                "s", "search", self.ARGS, "No matches", ttl_seconds=None, context_query=self.QUERY
            )
            stored = _stored_keys(cache)
            assert stored == {cache.key_for("s", "search", self.ARGS, context_query=self.QUERY)}
        finally:
            cache.close()
        # Someone with only the DB file and a correct guess of the inputs
        # recomputes every unkeyed derivation and matches nothing.
        guesses = {
            _unkeyed_v7_key("s", "search", self.ARGS, self.QUERY),
            *(
                framed_digest(
                    (
                        version,
                        "s",
                        "search",
                        json.dumps(self.ARGS, sort_keys=True, ensure_ascii=False),
                        "",
                        json.dumps(self.QUERY, ensure_ascii=False),
                    )
                )
                for version in ("8", "9", "10", "11", "12", "13", "14", "15", "16")
            ),
        }
        assert stored.isdisjoint(guesses)
        # The key really is outside the database file.
        key = load_key(key_path_for(db_path))
        assert key is not None
        for name in ("c.db", "c.db-wal"):
            path = tmp_path / name
            if path.exists():
                data = path.read_bytes()
                assert key not in data
                assert key.hex().encode() not in data

    def test_plaintext_columns_and_echoing_bodies_are_out_of_scope(self, tmp_path: Path) -> None:
        """Boundary of the guarantee: only the key column stops being an oracle.

        Server and tool names are stored as columns, and a body that echoes its
        arguments reveals them regardless of how the row is keyed.
        """
        cache = ProxyCache(tmp_path / "c.db", max_entries=10)
        cache.initialize()
        try:
            cache.set(
                "s",
                "search",
                self.ARGS,
                json.dumps({"query": self.ARGS["query"]}),
                ttl_seconds=None,
            )
            assert cache._db is not None
            server, tool, result = cache._db.execute(
                "SELECT server, tool, result FROM proxy_cache"
            ).fetchone()
            assert (server, tool) == ("s", "search")
            assert self.ARGS["query"] in result
        finally:
            cache.close()

    def test_two_stores_key_the_same_call_differently(self, tmp_path: Path) -> None:
        a = ProxyCache(tmp_path / "a.db", max_entries=10)
        b = ProxyCache(tmp_path / "b.db", max_entries=10)
        a.initialize()
        b.initialize()
        try:
            assert a.key_for("s", "t", self.ARGS) != b.key_for("s", "t", self.ARGS)
        finally:
            a.close()
            b.close()

    def test_rows_survive_a_reopen_with_the_same_key(self, tmp_path: Path) -> None:
        db_path = tmp_path / "c.db"
        first = ProxyCache(db_path, max_entries=10)
        first.initialize()
        first.set("s", "t", self.ARGS, "row", ttl_seconds=None)
        # A second opener while the first is still live finds the stamp it
        # wrote and keeps its rows.
        second = ProxyCache(db_path, max_entries=10)
        second.initialize()
        try:
            assert second.get("s", "t", self.ARGS) == "row"
            first.set("s", "t2", self.ARGS, "row2", ttl_seconds=None)
        finally:
            first.close()
            second.close()
        third = ProxyCache(db_path, max_entries=10)
        third.initialize()
        try:
            assert third.get("s", "t", self.ARGS) == "row"
            assert third.get("s", "t2", self.ARGS) == "row2"
        finally:
            third.close()

    @pytest.mark.parametrize("action", ["deleted", "replaced"])
    def test_rows_under_another_key_are_purged(self, tmp_path: Path, action: str) -> None:
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        cache.set("s", "t", self.ARGS, "row", ttl_seconds=None)
        cache.close()
        key_file = key_path_for(db_path)
        if action == "deleted":
            key_file.unlink()
        else:
            key_file.write_bytes(b"cd" * 32 + b"\n")

        reopened = ProxyCache(db_path, max_entries=10)
        reopened.initialize()
        try:
            assert reopened.stats()["total_entries"] == 0
            assert reopened.get("s", "t", self.ARGS) is None
            assert reopened._db is not None
            queued = reopened._db.execute(
                "SELECT COUNT(*) FROM proxy_cache_privacy_unverified"
            ).fetchone()[0]
            assert queued == 0
        finally:
            reopened.close()

    def test_unusable_key_file_fails_initialize_before_opening_the_db(self, tmp_path: Path) -> None:
        db_path = tmp_path / "c.db"
        key_path_for(db_path).write_text("not a key\n")
        cache = ProxyCache(db_path, max_entries=10)
        with pytest.raises(LocalKeyError):
            cache.initialize()
        assert cache._db is None
        assert not db_path.exists()
        assert cache.get("s", "t", {}) is None  # uninitialized cache is a miss


class TestKeyedPurgeMechanics:
    """How the #1416 purge treats the file, the triggers and a racing opener."""

    def test_a_stale_delete_trigger_does_not_block_the_purge(self, tmp_path: Path) -> None:
        db_path = tmp_path / "c.db"
        cache = ProxyCache(db_path, max_entries=10)
        cache.initialize()
        cache.set("s", "t", {}, "row", ttl_seconds=None)
        assert cache._db is not None
        # Trigger text some other build left behind, which fails when it fires.
        cache._db.execute("DROP TRIGGER proxy_cache_privacy_track_delete")
        cache._db.execute(
            "CREATE TRIGGER proxy_cache_privacy_track_delete AFTER DELETE ON proxy_cache "
            "BEGIN SELECT RAISE(ABORT, 'stale trigger'); END"
        )
        cache._db.commit()
        cache.close()
        key_path_for(db_path).unlink()

        reopened = ProxyCache(db_path, max_entries=10)
        reopened.initialize()
        try:
            assert reopened.stats()["total_entries"] == 0
            assert reopened._db is not None
            triggers = {
                name: sql
                for name, sql in reopened._db.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
                )
            }
            assert len(triggers) == 3
            assert all("RAISE" not in sql for sql in triggers.values())
            # The current triggers work: a write is queued and a delete clears it.
            reopened.set("s", "t", {}, "row", ttl_seconds=None)
            reopened.invalidate("s", "t", {})
        finally:
            reopened.close()

    def test_the_purge_decision_holds_the_write_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stamp is read and acted on under one write reservation.

        Read outside it, a second opener could see "no stamp" before the first
        publishes one and then purge a row the first has written since. Checked
        directly: while an opener is paused right after reading the stamp, no
        other connection can start a write.
        """
        db_path = tmp_path / "c.db"
        paused = threading.Event()
        resume = threading.Event()
        racer_name = "paused-opener"
        real_connect = sqlite3.connect

        class _PausingConnection(sqlite3.Connection):
            def execute(self, sql, *args):  # type: ignore[override]
                cursor = super().execute(sql, *args)
                if (
                    threading.current_thread().name == racer_name
                    and "FROM proxy_cache_meta WHERE key" in sql
                    and args
                    and args[0] == (cache_module._ROW_KEY_ID_META_KEY,)
                ):
                    paused.set()
                    assert resume.wait(timeout=10.0)
                return cursor

        def _connect(*args, **kwargs):
            if threading.current_thread().name == racer_name:
                kwargs["factory"] = _PausingConnection
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(cache_module.sqlite3, "connect", _connect)
        errors: list[BaseException] = []
        racer_cache = ProxyCache(db_path, max_entries=10)

        def _racer() -> None:
            try:
                racer_cache.initialize()
            except BaseException as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        racer = threading.Thread(target=_racer, name=racer_name)
        racer.start()
        try:
            assert paused.wait(timeout=10.0)
            probe = real_connect(str(db_path), timeout=0, isolation_level=None)
            try:
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    probe.execute("BEGIN IMMEDIATE")
            finally:
                probe.close()
        finally:
            resume.set()
            racer.join(timeout=10.0)
            racer_cache.close()
        assert errors == []


def test_key_for_on_an_unopened_cache_is_stable_and_does_not_raise(tmp_path: Path) -> None:
    """The manager derives its stampede-lock key from ``key_for`` after a miss;
    an unopened cache misses, so ``key_for`` must not raise there either."""
    cache = ProxyCache(tmp_path / "never_opened.db", max_entries=10)
    assert cache.get("s", "t", {"a": 1}) is None
    first = cache.key_for("s", "t", {"a": 1})
    assert first == cache.key_for("s", "t", {"a": 1})
    assert first != cache.key_for("s", "t", {"a": 2})
    assert not (tmp_path / "never_opened.db").exists()
    assert not key_path_for(tmp_path / "never_opened.db").exists()
